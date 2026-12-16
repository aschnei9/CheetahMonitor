"""Electrode disconnect and cable-break detection.

Two failure modes, both named by the experimenter for the EEG/EMG lead:

  1. The trace spends most of its time pinned at the ADC rail.
  2. The trace becomes dominated by mains hum - the signature of a lead that
     has snapped, leaving the amplifier input floating and acting as an
     aerial.

Neither can be tested on a single short window, and that is the whole
difficulty. Measured over 192 minutes of a *healthy* session on CSC43:

    rail_frac    1-minute windows   median 0.000  p90 0.585  p99 0.944
    rail_frac    5-minute rolling   median 0.137  p90 0.199   MAX 0.315
    railing episodes                252; median 5 s, p90 20 s, longest 55 s
    mains_frac   1-minute windows   median 0.003  p90 0.074  p99 0.246
    mains_frac   single 5-min samples reached 0.848 with nothing wrong

So any instantaneous threshold low enough to catch a fault fires constantly
on good data. What separates healthy excursions from a fault is *duration*:
the healthy ones are seconds to tens of seconds and they end, a disconnect
does not. Two things follow, and they are the entire design:

  * Each check spreads a fan of short probes across the last `span_minutes`
    of the file and judges the fan, so the statistic is a five-minute
    occupancy rather than one window's luck. Probes are spaced several times
    further apart than the longest healthy railing episode, so no single
    episode can dominate the fan.
  * The verdict must repeat over `confirmations` consecutive checks before it
    alerts, which puts ten minutes of continuous fault behind every page.

The mains test carries one extra condition. "Dominated by hum" is not enough
on its own: when the animal is still, the real signal is small and ordinary
residual hum can be a large share of a small variance. A snapped lead means
the physiology is *gone*, so the test also requires the non-mains part of the
signal to have collapsed against the channel's own baseline. Both numbers go
into the alert text, so a false alarm can be read back rather than guessed at.
"""
import math
import os

from . import ncs, signalstats

RECORD_PERIOD_US = 16000


def _median(xs):
    s = sorted(xs)
    if not s:
        return 0.0
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


def _mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def scan(path, cfg, dcfg):
    """Fan of short probes across the tail of a channel.

    Returns a summary of the last `span_minutes`, or None if the file is too
    short to cover that span yet.
    """
    recs_per_s = 1e6 / RECORD_PERIOD_US
    span = int(dcfg.get("span_minutes", 5.0) * 60 * recs_per_s)
    probe = max(1, int(dcfg.get("probe_seconds", 0.5) * recs_per_s))
    step = max(probe, int(dcfg.get("spacing_seconds", 4.0) * recs_per_s))

    total = ncs.record_count(os.path.getsize(path)) - 1
    if total < span:
        return None

    hdr = ncs.read_header(path)
    fs = ncs.sample_rate(hdr)
    abv = ncs.adbitvolts(hdr)
    line = cfg.get("line_freq", 60.0)

    rails, mains, sds, resid = [], [], [], []
    pos = total - span
    while pos + probe <= total:
        _ts, samples = ncs.read_window(path, pos, probe)
        pos += step
        st = signalstats.describe(samples, fs, abv, line)
        if st is None:
            continue
        rails.append(st["rail_frac"])
        mains.append(st["mains_frac"])
        sds.append(st["sd_uv"])
        # What is left once the mains lines are taken out: the part of the
        # trace that could be physiology. Variance is additive across
        # frequency, so this is just the complement under the square root.
        resid.append(st["sd_uv"] * math.sqrt(max(0.0, 1.0 - st["mains_frac"])))

    if len(rails) < dcfg.get("min_probes", 8):
        return None
    return {
        "probes": len(rails),
        "span_minutes": span / recs_per_s / 60.0,
        "rail_mean": _mean(rails),
        "rail_max": max(rails),
        "mains_med": _median(mains),
        "mains_max": max(mains),
        "sd_med": _median(sds),
        "residual_med": _median(resid),
    }


def check(channel, path, cfg, baseline, state):
    """Judge one channel. Returns (summary, problems, note).

    `state` is this session's disconnect state and is mutated to carry the
    consecutive-check counters.
    """
    dcfg = cfg.get("disconnect") or {}
    problems = {}
    s = scan(path, cfg, dcfg)
    if not s:
        return None, problems, "%s: not enough recorded yet for the %gmin span" % (
            channel, dcfg.get("span_minutes", 5.0))

    pend = state.setdefault("pending", {}).setdefault(channel, {})
    need = int(dcfg.get("confirmations", 2))
    faults = {}

    rcfg = dcfg.get("rail") or {}
    if rcfg.get("enabled", True):
        limit = rcfg.get("sustained_frac", 0.60)
        if s["rail_mean"] >= limit:
            faults["rail"] = (
                "%s at the rail %.0f%% of the last %.0f min (limit %.0f%%) - "
                "electrode disconnected or shorted"
                % (channel, s["rail_mean"] * 100, s["span_minutes"], limit * 100))

    mcfg = dcfg.get("mains") or {}
    if mcfg.get("enabled", True):
        limit = mcfg.get("median_frac", 0.50)
        drop = mcfg.get("residual_drop", 0.25)
        base_sd = (baseline or {}).get("sd_uv") or 0.0
        collapsed = base_sd <= 0 or s["residual_med"] < base_sd * drop
        if s["mains_med"] >= limit and collapsed:
            faults["mains"] = (
                "%s dominated by %gHz: %.0f%% of variance is mains over the last "
                "%.0f min and the rest of the signal is down to %.0fuV "
                "(baseline %.0fuV) - cable likely broken"
                % (channel, cfg.get("line_freq", 60.0), s["mains_med"] * 100,
                   s["span_minutes"], s["residual_med"], base_sd))

    for kind in ("rail", "mains"):
        if kind in faults:
            seen = pend.get(kind, 0) + 1
            pend[kind] = seen
            if seen >= need:
                problems["disconnect_%s:%s" % (kind, channel)] = faults[kind]
        else:
            pend.pop(kind, None)

    note = ("%s disconnect: railed %.0f%% mean, mains %.0f%% median, residual "
            "%.0fuV over %.0fmin (%d probes)"
            % (channel, s["rail_mean"] * 100, s["mains_med"] * 100,
               s["residual_med"], s["span_minutes"], s["probes"]))
    waiting = ["%s %d/%d" % (k, v, need) for k, v in sorted(pend.items()) if v < need]
    if waiting:
        note += " - waiting to confirm: " + ", ".join(waiting)
    return s, problems, note
