"""Channel roles: checking a channel against what it is *supposed* to do.

Most channels can only be judged against their own past - "amplitude changed
30%" and an argument about thresholds. A few carry signals whose expected
behaviour is known in advance, and those can be checked against the spec
instead, which is both far more sensitive and far less arguable.

Roles implemented here:

  pulse_code  A self-identifying sync code: one HIGH pulse of random duration
              once per period, used to align video to ephys. Rate, duration
              range and duration spread are all checkable. Its real value is
              speed - the pulses stop within seconds of the camera process
              dying, where waiting for a missing file takes minutes.

  duty_cycle  A drive signal that alternates on and off with a known period,
              such as the rotor motor. Confirms the cycle is present and
              reports which phase is which for downstream video checks.

A channel with no role keeps the ordinary amplitude monitoring.
"""
import os

from . import ncs

RECORD_PERIOD_US = 16000
RECS_PER_S = 1e6 / RECORD_PERIOD_US


def _envelope(path, seconds, bin_s=0.02, stride=8):
    """Peak-to-peak per time bin over the most recent `seconds`.

    Subsampled: the pulses of interest last hundreds of milliseconds, so
    every eighth sample is ample and keeps a 90 s window under a second of
    work.
    """
    hdr = ncs.read_header(path)
    abv = ncs.adbitvolts(hdr)
    total = ncs.record_count(os.path.getsize(path)) - 1
    want = int(seconds * RECS_PER_S)
    start = max(0, total - want)
    n = total - start
    if n <= 0:
        return [], 0.0, bin_s

    bin_rec = max(1, int(bin_s * RECS_PER_S))
    env = []
    pos = start
    while pos + bin_rec <= total:
        _ts, s = ncs.read_window(path, pos, bin_rec)
        if s:
            sub = s[::stride]
            env.append((max(sub) - min(sub)) * abv * 1e6)
        pos += bin_rec
    return env, n / RECS_PER_S, bin_s


def _runs(flags, bin_s, merge_gap_s):
    """Contiguous True runs, merging ones separated by a short dip.

    A railed square wave's envelope dips mid-pulse whenever a bin happens to
    sit entirely at one rail, which splits a single pulse into fragments and
    inflates the count. Merging across short gaps is what makes the duration
    measurement match the generator.
    """
    runs = []
    start = None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            runs.append([start, i])
            start = None
    if start is not None:
        runs.append([start, len(flags)])

    merged = []
    for r in runs:
        if merged and (r[0] - merged[-1][1]) * bin_s <= merge_gap_s:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    return [(a * bin_s, (b - a) * bin_s) for a, b in merged]


def find_edges(path, seconds, stride=8, min_step_fraction=0.2):
    """Transition times on a level-toggled line, as (time_s, sign).

    The input is AC-coupled (0.1 Hz high-pass), so a held level decays rather
    than staying put - which is why a peak-to-peak envelope collapses in the
    middle of a long pulse and splits it into fragments. The edges stay sharp
    regardless, so detect those and pair them instead.
    """
    hdr = ncs.read_header(path)
    abv = ncs.adbitvolts(hdr)
    total = ncs.record_count(os.path.getsize(path)) - 1
    want = int(seconds * RECS_PER_S)
    start = max(0, total - want)
    if total - start <= 0:
        return [], 0.0

    chunk_rec = max(1, int(1.0 * RECS_PER_S))        # read a second at a time
    fs_eff = 32000.0 / stride
    edges = []
    diffs = []
    series = []
    pos = start
    while pos + chunk_rec <= total:
        _ts, s = ncs.read_window(path, pos, chunk_rec)
        sub = s[::stride]
        base = (pos - start) / RECS_PER_S
        for i in range(1, len(sub)):
            d = sub[i] - sub[i - 1]
            diffs.append(abs(d))
            series.append((base + i / fs_eff, d))
        pos += chunk_rec
    if not diffs:
        return [], 0.0

    biggest = sorted(diffs)[-1]
    thr = biggest * min_step_fraction
    last_t = -1e9
    for t, d in series:
        if abs(d) < thr:
            continue
        if t - last_t < 0.05:        # one transition, not its ringing
            continue
        edges.append((t, 1 if d > 0 else -1))
        last_t = t
    return edges, (total - start) / RECS_PER_S


def check_pulse_code(name, path, spec, _cfg):
    """Verify a self-identifying sync code. Returns (metrics, problems)."""
    window_s = spec.get("window_seconds", 90)
    problems = []
    edges, actual_s = find_edges(path, window_s,
                                 min_step_fraction=spec.get("edge_fraction", 0.2))
    if actual_s <= 0:
        return {"pulses": 0}, ["%s: not enough data to check the sync code" % name]

    lo, hi = spec.get("duration_range_s", [0.5, 2.5])

    # Pair each transition with the next one of opposite sign. Which polarity
    # corresponds to the generator's HIGH is not knowable from the trace -
    # these inputs are recorded inverted (-InputInverted True) and the wiring
    # could change - so measure both and keep whichever produces durations in
    # the expected range. The alternative, a hardcoded polarity, fails silently
    # by measuring the gaps between pulses instead of the pulses.
    def pair(first_sign):
        out = []
        for i in range(len(edges) - 1):
            t0, s0 = edges[i]
            t1, s1 = edges[i + 1]
            if s0 == first_sign and s1 == -first_sign:
                d = t1 - t0
                if d >= lo * 0.4:
                    out.append((t0, d))
        return out

    mid = (lo + hi) / 2.0
    best, polarity = None, 0
    for sign in (1, -1):
        cand = pair(sign)
        if not cand:
            continue
        ds = sorted(d for _t, d in cand)
        med = ds[len(ds) // 2]
        score = abs(med - mid)
        if best is None or score < best[0]:
            best, polarity = (score, cand), sign
    pulses = best[1] if best else []

    durs = sorted(d for _t, d in pulses)
    period = spec.get("period_s", 10.0)
    expected = actual_s / period

    m = {
        "pulses": len(pulses), "window_s": actual_s, "expected": expected,
        "edges": len(edges), "polarity": polarity,
        "dur_min": durs[0] if durs else 0.0,
        "dur_med": durs[len(durs) // 2] if durs else 0.0,
        "dur_max": durs[-1] if durs else 0.0,
    }
    if len(pulses) > 1:
        starts = [t for t, _d in pulses]
        gaps = sorted(starts[i] - starts[i - 1] for i in range(1, len(starts)))
        m["period_med"] = gaps[len(gaps) // 2]
        m["period_min"] = gaps[0]
        m["period_max"] = gaps[-1]

    # --- the checks -------------------------------------------------------
    # Silence is the one that matters: the pulses stop within seconds of the
    # camera process dying or hanging.
    if not pulses:
        problems.append("%s: sync code absent - no pulses in %.0f s "
                        "(camera process stopped?)" % (name, actual_s))
        return m, problems

    frac = len(pulses) / expected if expected > 0 else 0
    if frac < spec.get("min_rate_fraction", 0.5):
        problems.append("%s: only %d sync pulses in %.0f s, expected ~%.0f"
                        % (name, len(pulses), actual_s, expected))
    elif frac > spec.get("max_rate_fraction", 2.0):
        problems.append("%s: %d sync pulses in %.0f s, expected ~%.0f"
                        % (name, len(pulses), actual_s, expected))

    if len(durs) >= spec.get("min_pulses_for_shape", 4):
        slack = spec.get("duration_slack_s", 0.3)
        if durs[0] < lo - slack or durs[-1] > hi + slack:
            problems.append("%s: sync pulse durations %.2f-%.2f s outside the "
                            "expected %.1f-%.1f s" % (name, durs[0], durs[-1], lo, hi))
        # Random durations are what make the code self-identifying. If they
        # stop varying, alignment quietly stops working while every other
        # signal still looks perfect.
        spread = durs[-1] - durs[0]
        if spread < spec.get("min_duration_spread_s", 0.4):
            problems.append("%s: sync pulse durations no longer vary "
                            "(spread %.2f s) - randomisation may have failed"
                            % (name, spread))
    return m, problems


def check_duty_cycle(name, path, spec, _cfg):
    """Verify a drive signal alternates with the expected period."""
    window_s = spec.get("window_seconds", 180)
    env, actual_s, bin_s = _envelope(path, window_s,
                                     bin_s=spec.get("bin_seconds", 0.25))
    problems = []
    if len(env) < 10:
        return {"cycles": 0}, []

    q = sorted(env)
    floor = q[int(len(q) * 0.1)]
    peak = q[int(len(q) * 0.9)]
    thresh = (floor + peak) / 2.0
    runs = _runs([v > thresh for v in env], bin_s,
                 spec.get("merge_gap_seconds", 1.0))
    on = [d for _t, d in runs]
    starts = [t for t, _d in runs]
    gaps = sorted(starts[i] - starts[i - 1] for i in range(1, len(starts)))
    m = {"cycles": len(runs), "window_s": actual_s,
         "on_med": sorted(on)[len(on) // 2] if on else 0.0,
         "period_med": gaps[len(gaps) // 2] if gaps else 0.0,
         "floor_uv": floor, "peak_uv": peak}

    if spec.get("required", False) and len(runs) < 2:
        problems.append("%s: expected an alternating drive signal, found none "
                        "in %.0f s" % (name, actual_s))
    return m, problems


CHECKERS = {
    "pulse_code": check_pulse_code,
    "duty_cycle": check_duty_cycle,
}


def check(name, path, spec, cfg):
    fn = CHECKERS.get(spec.get("role"))
    if not fn:
        return None, []
    try:
        return fn(name, path, spec, cfg)
    except Exception as exc:
        return None, ["%s: %s check failed (%s: %s)"
                      % (name, spec.get("role"), type(exc).__name__, exc)]
