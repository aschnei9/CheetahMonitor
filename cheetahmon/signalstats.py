"""Per-channel signal descriptors used to spot disconnects (stdlib only)."""
import math
from fractions import Fraction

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


def _whole_cycles(samples, sample_rate, freq, min_cycles=3):
    """Longest prefix spanning an exact whole number of cycles of `freq`.

    The DFT bin a Goertzel evaluates is at k*sample_rate/n. Only when
    n*freq/sample_rate is an integer does that bin sit exactly on `freq`;
    otherwise the sinusoid straddles two bins and a single-bin reading
    understates it. At 32 kHz and 60 Hz one cycle is 1600/3 samples, so any
    multiple of three cycles - 1600 samples - is exact. Returns the input
    unchanged when it is too short to truncate usefully.
    """
    if not samples or sample_rate <= 0 or freq <= 0:
        return samples
    period = Fraction(sample_rate).limit_denominator(10 ** 6) / Fraction(freq).limit_denominator(10 ** 6)
    step = period.denominator            # cycles per exact-sample block
    cycles = int(len(samples) / period)
    cycles -= cycles % step
    if cycles < min_cycles:
        return samples
    n_use = int(cycles * period)
    return samples[:n_use] if 0 < n_use <= len(samples) else samples


def describe(samples, sample_rate, adbitvolts, line_freq=60.0, harmonics=3):
    """Summarise a window of raw int16 samples.

    sd_uv        AC amplitude (SD) in microvolts - the primary health metric
    mean_uv      DC offset in microvolts
    rail_frac    fraction of samples pinned at the ADC rail
    line_ratio   60 Hz amplitude / SD; rises sharply on a floating electrode
    mains_frac   share of the window's variance at 60/120/180 Hz. Unlike
                 line_ratio this is bounded in [0, 1] and counts harmonics,
                 so "the trace is nothing but hum" reads as a number near 1
                 whatever the absolute amplitude. A snapped lead leaves the
                 input floating and acting as an aerial; this is what shows.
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

    # 60 Hz amplitude, mean-removed so DC cannot leak into the bin, and
    # measured over a whole number of mains cycles so the bin lands exactly
    # on the line frequency. Without that truncation the nearest bin can sit
    # up to half a bin away and scalloping loss throws away a third of the
    # power - a pure 60 Hz sine in a 15872-sample probe reads as 0.83 of the
    # variance rather than 1.00.
    seg = _whole_cycles([v - mean for v in samples], sample_rate, line_freq)
    seg_var = sum(v * v for v in seg) / len(seg) if seg else 0.0

    fund = _goertzel_power(seg, sample_rate, line_freq)
    line_amp = math.sqrt(2.0 * fund) * scale
    line_ratio = (line_amp / sd_uv) if sd_uv > 1e-9 else 0.0

    # Share of variance at the mains fundamental and its harmonics. A real
    # sinusoid of amplitude A gives Goertzel power A^2/4 here and contributes
    # A^2/2 to the variance, hence the factor of two. Harmonics of the
    # fundamental fall on exact bins of the same truncated window. Nyquist
    # bounds how many are measurable; past it the bin would alias onto
    # something else and inflate the fraction.
    mains_power = fund
    for k in range(2, max(1, harmonics) + 1):
        f = line_freq * k
        if f >= sample_rate / 2.0:
            break
        mains_power += _goertzel_power(seg, sample_rate, f)
    mains_frac = min(1.0, (2.0 * mains_power) / seg_var) if seg_var > 1e-12 else 0.0

    return {
        "n": n,
        "sd_uv": sd_uv,
        "mean_uv": mean * scale,
        "p2p_uv": (hi - lo) * scale,
        "rail_frac": rail / n,
        "line_amp_uv": line_amp,
        "line_ratio": line_ratio,
        "mains_frac": mains_frac,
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
