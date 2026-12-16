"""Electrode disconnect and cable-break detection.

Two failure modes, both named by the experimenter for the EEG lead:

  1. The trace spends most of its time pinned at the ADC rail.
  2. The trace becomes dominated by mains hum - the signature of a lead that
     has snapped, leaving the amplifier input floating and acting as an
     aerial.

Neither can be tested on a single short window, and that is the whole
difficulty. Healthy CSC43 rails in bursts: across ten labelled bucket
recordings there are 3,654 brief rail events, mostly 0.25-10 s, and a
one-minute window reaches 0.944 railed at the 99th percentile with nothing
wrong. Any instantaneous threshold low enough to catch a fault fires
constantly on good data.

What separates a healthy excursion from a fault is *duration*. So each check
spreads a fan of short probes across the last `span_minutes` and judges the
fan, which makes the statistic a five-minute occupancy rather than one
window's luck. Each test then has two bars: a reading far past anything
healthy alerts on the first fan, a reading merely past the limit waits for
the next check to agree.

Scored against those ten recordings - four with faults located by hand and
confirmed on video, six clean, ~26 hours - this gives 0 false alarms in 310
clean fans and catches 5 of 7 labelled events, at 0.3 to 11.9 minutes.

    worst clean single fan   rail 0.479   mains 0.305
    worst clean consecutive  rail 0.395   mains 0.300
    bars                     rail 0.50 / 0.65   mains 0.45 / 0.70

The `residual` - the non-mains part of the signal as a share of baseline -
is reported but NOT tested by default. It was originally a gate requiring it
below 25% of baseline, on the reasoning that a snapped lead means the
physiology is gone. Real floating inputs sit at 37-63% of baseline, and that
gate suppressed every genuine detection, including two confirmed episodes
reading 0.99 mains. It survives as a number in the alert text, because it is
what distinguishes a break (11-63% of baseline) from a bad ground (~100%).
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
    base_sd = (baseline or {}).get("sd_uv") or 0.0
    resid_pct = (s["residual_med"] / base_sd * 100) if base_sd > 0 else 0.0
    faults, instant = {}, set()

    rcfg = dcfg.get("rail") or {}
    if rcfg.get("enabled", True):
        limit = rcfg.get("sustained_frac", 0.60)
        now = rcfg.get("immediate_frac", 0.85)
        if s["rail_mean"] >= limit:
            faults["rail"] = (
                "%s at the rail %.0f%% of the last %.0f min (limit %.0f%%) - "
                "electrode disconnected or shorted"
                % (channel, s["rail_mean"] * 100, s["span_minutes"], limit * 100))
            if now and s["rail_mean"] >= now:
                instant.add("rail")

    mcfg = dcfg.get("mains") or {}
    if mcfg.get("enabled", True):
        limit = mcfg.get("median_frac", 0.50)
        now = mcfg.get("immediate_frac", 0.80)
        drop = mcfg.get("residual_drop") or 0.0
        # residual_drop gates only if configured above zero. It is off by
        # default: in four labelled cable faults the residual sat at 37-63%
        # of baseline, not the near-zero this once assumed, and gating on it
        # suppressed every real detection. The number is still reported,
        # because it is what separates a break from a bad ground by eye.
        gated = drop > 0 and base_sd > 0 and s["residual_med"] >= base_sd * drop
        if s["mains_med"] >= limit and not gated:
            faults["mains"] = (
                "%s dominated by %gHz: %.0f%% of variance is mains over the last "
                "%.0f min, non-mains signal %.0fuV (%.0f%% of baseline %.0fuV) - "
                "cable break or floating input"
                % (channel, cfg.get("line_freq", 60.0), s["mains_med"] * 100,
                   s["span_minutes"], s["residual_med"], resid_pct, base_sd))
            if now and s["mains_med"] >= now:
                instant.add("mains")

    # Two bars, because faults are not all the same size. A reading far above
    # anything healthy is evidence on its own and alerts on the first fan;
    # a reading merely past the limit waits for the next check to agree.
    # Measured over 310 healthy five-minute fans the worst values were rail
    # 0.418 and mains 0.305, against immediate bars of 0.85 and 0.80 - so the
    # fast path still sits twice as far out as anything healthy reached, and
    # it is what catches faults shorter than two check cycles.
    for kind in ("rail", "mains"):
        if kind in faults:
            seen = pend.get(kind, 0) + 1
            pend[kind] = seen
            if seen >= need or kind in instant:
                problems["disconnect_%s:%s" % (kind, channel)] = faults[kind]
        else:
            pend.pop(kind, None)

    note = ("%s disconnect: railed %.0f%% mean, mains %.0f%% median, residual "
            "%.0fuV (%.0f%% of base) over %.0fmin (%d probes)"
            % (channel, s["rail_mean"] * 100, s["mains_med"] * 100,
               s["residual_med"], resid_pct, s["span_minutes"], s["probes"]))
    waiting = ["%s %d/%d" % (k, v, need) for k, v in sorted(pend.items()) if v < need]
    if waiting:
        note += " - waiting to confirm: " + ", ".join(waiting)
    return s, problems, note
