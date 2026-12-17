"""Is the rotor physically turning, or only being told to?

The rotor is a white bar sweeping the arena on a ~61 s cycle: 31 s driven,
30 s idle, alternating direction. Everything upstream can look perfectly
healthy while it is jammed - the controller goes on commanding, the drive
signal goes on switching, and CSC39 records a textbook square wave. Only the
video knows whether the bar moved.

So the test is a comparison, not a measurement: scene motion in an annulus
around the hub during the windows the rotor was COMMANDED to spin, against
the windows it was commanded to rest. A turning rotor makes the first much
larger than the second. A jammed one makes them the same.

Two things make this workable in a cage that is full of other movement:

* The annulus. The bar sweeps a band around the hub; the animal spends most
  of its time at the wall and on the floor. Restricting to that band does
  not exclude the animal, but it weights the measurement towards the rotor.
* The ratio. Whatever else is moving contaminates the driven and idle
  windows roughly equally, because the windows interleave on a one-minute
  cycle. Dividing cancels most of it. An absolute motion threshold could not:
  it would have to be low enough for a quiet cage and would then read a busy
  one as healthy no matter what the rotor did.

Occlusion is the expected condition rather than the exception - the animal,
bedding, dirt on the lens, the tether. A single obscured chunk is not
evidence, so a verdict has to repeat over consecutive chunks before it
alerts, and a chunk whose arena cannot be located at all is reported as
unjudgeable rather than quietly counted as healthy.

Measured across 22 chunks of two sessions where the rotor demonstrably spun:
ratio 2.68 to 12.37, median about 8.6. The stuck case has no recorded
example, so it is modelled by permuting the labels within a chunk - the same
motion values, unrelated to the command - which sits at median 1.03 with a
tail to 5.03. Hence a limit of 2.0 and two consecutive chunks.
"""
import csv
import datetime as dt
import math
import os
import time

from . import ncs, videocheck

RECORD_PERIOD_US = 16000
RECS_PER_S = 1e6 / RECORD_PERIOD_US


def _median(xs):
    s = sorted(xs)
    if not s:
        return 0.0
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0


# ------------------------------------------------------- commanded windows

def find_spin_log(camera_dir, subdir="rotor_logs"):
    """Newest controller log under the animal's video folder, or None."""
    d = os.path.join(camera_dir, subdir)
    try:
        names = [f for f in os.listdir(d) if f.lower().endswith(".csv")]
    except OSError:
        return None
    if not names:
        return None
    best = max(names, key=lambda f: os.path.getmtime(os.path.join(d, f)))
    return os.path.join(d, best)


def windows_from_log(path):
    """Commanded spin windows as (start_epoch, end_epoch), UTC seconds.

    The controller writes its own clock, NTP-synced, and the camera stamps
    frames from the same clock - so these need no conversion to line up with
    the video, and no assumption about the acquisition PC at all.
    """
    starts, out = [], []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            ev = (row.get("event") or "").strip()
            try:
                t = float(row["unix_time_s"])
            except (KeyError, TypeError, ValueError):
                continue
            if ev == "spin_start":
                starts.append(t)
            elif ev == "spin_end" and starts:
                out.append((starts.pop(0), t))
    return out


def windows_from_csc39(path, spec, t0, t1):
    """Fallback: commanded windows read from the recorded drive channel.

    Used when the controller's log is unavailable. The drive arrives
    AC-coupled, so only the edges survive - a DOWN step (negative rail)
    starts the driven phase and an UP step ends it, established against the
    controller's log (see roles.check_duty_cycle).

    Cheetah stamps epoch-microseconds expressed in LOCAL time while the
    camera's wall_time is true UTC, so the window bounds are shifted by this
    machine's UTC offset on the way out.
    """
    total = ncs.record_count(os.path.getsize(path)) - 1
    if total <= 0:
        return []
    first, _ = ncs.read_window(path, 0, 1)
    if not first:
        return []
    base_us = first[0]
    offset = -time.timezone if not time.daylight or not time.localtime().tm_isdst \
        else -time.altzone

    def to_utc(rec):
        return (base_us + rec * RECORD_PERIOD_US) / 1e6 - offset

    driven_sign = -1 if spec.get("driven_edge", "down") == "down" else 1
    limit = 32767 * spec.get("edge_frac", 0.85)
    step = max(1, int(spec.get("bin_seconds", 0.25) * RECS_PER_S))

    lo = max(0, int(((t0 + offset) * 1e6 - base_us) / RECORD_PERIOD_US) - step)
    hi = min(total, int(((t1 + offset) * 1e6 - base_us) / RECORD_PERIOD_US) + step)
    edges, last, pos = [], 0, max(0, lo)
    while pos < hi:
        _ts, smp = ncs.read_window(path, pos, 1)
        if smp:
            v = smp[0]
            sign = 1 if v > limit else (-1 if v < -limit else 0)
            if sign and sign != last:
                edges.append((pos, sign))
            if sign:
                last = sign
            elif abs(v) < limit * 0.6:
                last = 0
        pos += step
    out = []
    for i, (rec, sign) in enumerate(edges):
        if sign != driven_sign:
            continue
        end = edges[i + 1][0] if i + 1 < len(edges) else hi
        out.append((to_utc(rec), to_utc(end)))
    return out


def label(t, windows, guard):
    """True = driven, False = idle, None = too close to a transition."""
    for a, b in windows:
        if a - guard < t < a + guard or b - guard < t < b + guard:
            return None
        if a <= t <= b:
            return True
    return False


# ------------------------------------------------------------ video motion

def annulus(arena, w, h, inner, outer):
    cx, cy, rad = arena
    ring = []
    for i in range(w * h):
        d = math.hypot(i % w - cx, i // w - cy)
        if inner * rad <= d <= outer * rad:
            ring.append(i)
    return ring


def motion_series(ffmpeg, video, sync_path, cfg, rcfg):
    """[(wall_time, annulus motion)] for one chunk, or (None, reason)."""
    vcfg = cfg["camera"]["video"]
    w, h = rcfg.get("width", 320), rcfg.get("height", 180)
    n = rcfg.get("sample_frames", 300)
    total = rcfg.get("assumed_frames", vcfg.get("assumed_frames", 9060))

    frames = videocheck.sample_gray(ffmpeg, video, n, total, w, h,
                                    vcfg.get("decode_timeout_s", 300))
    if len(frames) < rcfg.get("min_frames", 60):
        return None, "only %d frames decoded" % len(frames)

    try:
        with open(sync_path, newline="", encoding="utf-8") as fh:
            wall = [float(r["wall_time"]) for r in csv.DictReader(fh)]
    except (OSError, KeyError, ValueError) as exc:
        return None, "sync file unreadable (%s)" % exc
    if not wall:
        return None, "sync file empty"

    arena = videocheck.find_arena(videocheck.temporal_sd(frames), w, h, cfg)
    if not arena:
        return None, "arena not locatable"
    ring = annulus(arena, w, h, rcfg.get("inner_frac", 0.25),
                   rcfg.get("outer_frac", 0.75))
    if len(ring) < rcfg.get("min_ring_px", 200):
        return None, "annulus too small (%d px)" % len(ring)

    step = max(1, total // max(1, n))
    out = []
    for k in range(1, len(frames)):
        fi = k * step
        if fi >= len(wall):
            break
        a, b = frames[k - 1], frames[k]
        m = sum(abs(a[i] - b[i]) for i in ring) / len(ring)
        # Stamp the midpoint: the difference describes the interval, not
        # either end of it.
        out.append(((wall[fi] + wall[max(0, fi - step)]) / 2.0, m))
    return out, None


# ---------------------------------------------------------------- verdict

def assess(series, windows, rcfg):
    """Compare driven against idle motion. Returns a metrics dict."""
    guard = rcfg.get("edge_guard_s", 1.5)
    drv, idl = [], []
    for t, m in series:
        lab = label(t, windows, guard)
        if lab is True:
            drv.append(m)
        elif lab is False:
            idl.append(m)
    need = rcfg.get("min_samples_per_phase", 20)
    if len(drv) < need or len(idl) < need:
        return {"ok": False, "why": "only %d driven / %d idle samples"
                                    % (len(drv), len(idl))}
    dm, im = _median(drv), _median(idl)
    floor = rcfg.get("idle_floor", 0.15)
    return {
        "ok": True,
        "driven": dm,
        "idle": im,
        "ratio": dm / max(im, floor),
        "n_driven": len(drv),
        "n_idle": len(idl),
        "windows": len(windows),
    }


def check(cfg, state, camera_dir, chunk, csc39_path, ffmpeg):
    """Judge one finished chunk. Returns (problems, lines)."""
    rcfg = (cfg.get("camera") or {}).get("rotor") or {}
    problems, lines = {}, []
    if not rcfg.get("enabled"):
        return problems, lines

    rstate = state.setdefault("rotor", {})
    stem = chunk["stem"]
    if rstate.get("last_stem") == stem:
        return problems, lines
    rstate["last_stem"] = stem

    video, sync = chunk.get("video"), chunk.get("sync")
    if not (video and sync):
        return problems, lines

    series, why = motion_series(ffmpeg, video, sync, cfg, rcfg)
    if series is None:
        lines.append("rotor: %s not judgeable (%s)" % (stem[-19:], why))
        rstate["pending"] = 0
        return problems, lines
    t0, t1 = series[0][0], series[-1][0]

    # The controller's log is preferred: it is the command itself, written on
    # the same NTP-synced clock as the video frames, so no conversion and no
    # assumption about this machine's clock enters the comparison. CSC39 is
    # the same command as the recording saw it, and stands in when the log is
    # missing.
    source = "controller log"
    log_path = find_spin_log(camera_dir, rcfg.get("log_subdir", "rotor_logs"))
    windows = []
    if log_path:
        try:
            windows = [w for w in windows_from_log(log_path)
                       if w[1] >= t0 and w[0] <= t1]
        except (OSError, ValueError) as exc:
            lines.append("rotor: spin log unreadable (%s)" % exc)
            windows = []
    if not windows and csc39_path and rcfg.get("fallback_to_csc39", True):
        source = "CSC39"
        spec = (cfg.get("channel_roles") or {}).get("CSC39") or {}
        try:
            windows = windows_from_csc39(csc39_path, spec, t0, t1)
        except (OSError, ValueError) as exc:
            lines.append("rotor: CSC39 fallback failed (%s)" % exc)
    if not windows:
        lines.append("rotor: no commanded spin windows covering %s" % stem[-19:])
        rstate["pending"] = 0
        return problems, lines

    m = assess(series, windows, rcfg)
    if not m["ok"]:
        lines.append("rotor: %s not judgeable (%s)" % (stem[-19:], m["why"]))
        rstate["pending"] = 0
        return problems, lines

    lines.append("rotor: %s driven %.2f vs idle %.2f = %.1fx "
                 "(%d windows from %s)"
                 % (stem[-19:], m["driven"], m["idle"], m["ratio"],
                    m["windows"], source))

    limit = rcfg.get("min_ratio", 2.5)
    need = int(rcfg.get("confirmations", 2))
    if m["ratio"] < limit:
        seen = rstate.get("pending", 0) + 1
        rstate["pending"] = seen
        if seen >= need:
            problems["rotor_stuck"] = (
                "rotor may be stuck: during commanded spin the scene moved "
                "%.1fx the idle level (healthy is 3-12x, limit %.1f), "
                "%d chunks running" % (m["ratio"], limit, seen))
        else:
            lines.append("rotor: low ratio seen %d/%d - waiting to confirm"
                         % (seen, need))
    else:
        rstate["pending"] = 0
    return problems, lines
