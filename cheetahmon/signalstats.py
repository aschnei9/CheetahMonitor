"""Per-channel signal descriptors used to spot disconnects (stdlib only)."""
import math

RAIL_ADU = 32000        # |sample| at/above this counts as saturated (ADMaxValue 32767)


def _goertzel_power(samples, sample_rate, freq):
    """Single-bin Goertzel: power at `freq`, normalised per sample."""
    n = len(samples)
    if n == 0 or sample_rate <= 0:
        return 0.0
    k = int(0.5 + (n * freq) / sample_rate)
    w = (2.0 * math.pi * k) / n
    coeff = 2.0 * math.cos(w)
    s1 = s2 = 0.0
    for x in samples:
        s0 = x + coeff * s1 - s2
        s2, s1 = s1, s0
    power = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return power / (n * n)


def describe(samples, sample_rate, adbitvolts, line_freq=60.0):
    """Summarise a window of raw int16 samples.

    sd_uv        AC amplitude (SD) in microvolts - the primary health metric
    mean_uv      DC offset in microvolts
    rail_frac    fraction of samples pinned at the ADC rail
    line_ratio   60 Hz amplitude / SD; rises sharply on a floating electrode
    """
    n = len(samples)
    if n == 0:
        return None

    total = 0
    total_sq = 0
    rail = 0
    lo = hi = samples[0]
    for v in samples:
        total += v
        total_sq += v * v
        if v < lo:
            lo = v
        elif v > hi:
            hi = v
        if v >= RAIL_ADU or v <= -RAIL_ADU:
            rail += 1

    mean = total / n
    var = max(0.0, total_sq / n - mean * mean)
    sd = math.sqrt(var)

    scale = adbitvolts * 1e6          # ADU -> microvolts
    sd_uv = sd * scale

    # 60 Hz amplitude, mean-removed so DC cannot leak into the bin
    centred = [v - mean for v in samples]
    line_amp = math.sqrt(2.0 * _goertzel_power(centred, sample_rate, line_freq)) * scale
    line_ratio = (line_amp / sd_uv) if sd_uv > 1e-9 else 0.0

    return {
        "n": n,
        "sd_uv": sd_uv,
        "mean_uv": mean * scale,
        "p2p_uv": (hi - lo) * scale,
        "rail_frac": rail / n,
        "line_amp_uv": line_amp,
        "line_ratio": line_ratio,
    }


def timing_report(timestamps, expected_us):
    """Inter-record timing. Measured normal here: ~98% exactly 16000 us,
    jitter a few hundred us, ~3 ms drift over 5 min."""
    if not timestamps or len(timestamps) < 2:
        return {"n": 0, "max_gap_us": 0, "drift_ms": 0.0, "big_gaps": 0}
    max_gap = 0
    big = 0
    for i in range(1, len(timestamps)):
        d = timestamps[i] - timestamps[i - 1]
        if d > max_gap:
            max_gap = d
        if d > expected_us * 3:
            big += 1
    span = timestamps[-1] - timestamps[0]
    drift_ms = (span - (len(timestamps) - 1) * expected_us) / 1000.0
    return {"n": len(timestamps), "max_gap_us": max_gap, "drift_ms": drift_ms, "big_gaps": big}
