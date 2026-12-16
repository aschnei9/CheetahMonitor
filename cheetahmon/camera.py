"""Camera chunk discovery and sync-timestamp QC (stdlib only).

The rig writes a pair of files every ~5 minutes:
    FR_bucket_<YYYY-MM-DD_HH-MM-SS>.h264
    FR_bucket_<YYYY-MM-DD_HH-MM-SS>_sync_timestamp.csv

CSV columns: frame_in_file, frame_global, sensor_boottime_us, wall_time
`wall_time` is a true UTC epoch (unlike Cheetah, which stamps local time as
an epoch) - keep the two straight when comparing the systems.

Measured normal on this rig: 9060 frames per chunk, 301.88 s, 30.012 fps,
median inter-frame 33324 us, zero dropped frames, frame_global contiguous
across chunk boundaries with a ~0.059 s rollover gap.
"""
import csv
import datetime as dt
import os
import re

CHUNK_RE = re.compile(r"^(?P<prefix>.+)_(?P<stamp>\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})$")


def parse_stamp(stamp):
    try:
        return dt.datetime.strptime(stamp, "%Y-%m-%d_%H-%M-%S")
    except ValueError:
        return None


def _newest_video_mtime(path):
    newest = None
    try:
        names = os.listdir(path)
    except OSError:
        return None
    for n in names:
        if not n.lower().endswith(".h264"):
            continue
        try:
            m = os.path.getmtime(os.path.join(path, n))
        except OSError:
            continue
        if newest is None or m > newest:
            newest = m
    return newest


def resolve_dir(root, subdir="auto", since_epoch=None):
    """Work out which per-animal folder is currently being recorded to.

    The share holds one folder per animal, plus assorted test folders, so the
    directory changes whenever the subject changes. Rather than rely on
    somebody remembering to edit the config, pick the folder whose video files
    were written most recently.

    `since_epoch` (the start of the current recording session) is used to
    prefer a folder with activity during this session, so a previous animal's
    folder cannot win merely by being the most recent thing on the share.

    Returns (path, note); note is None when the choice was unambiguous.
    """
    if subdir and subdir != "auto":
        return os.path.join(root, subdir), None

    # If root itself holds videos, it is already the leaf folder.
    if _newest_video_mtime(root) is not None:
        return root, None

    try:
        children = [os.path.join(root, d) for d in os.listdir(root)
                    if os.path.isdir(os.path.join(root, d))]
    except OSError:
        return root, None

    dated = []
    for c in children:
        m = _newest_video_mtime(c)
        if m is not None:
            dated.append((m, c))
    if not dated:
        return root, "no folder under %s contains video" % root
    dated.sort(reverse=True)

    if since_epoch:
        during = [(m, c) for m, c in dated if m >= since_epoch]
        if during:
            return during[0][1], None
        # Nothing written since the recording started is itself worth saying,
        # so name the folder we fell back to.
        return dated[0][1], ("no camera folder written to since this session "
                             "started; using %s" % os.path.basename(dated[0][1]))
    return dated[0][1], None


def find_chunks(root):
    """All (stem, video, csv) triples present, oldest first."""
    try:
        names = os.listdir(root)
    except OSError:
        return []
    vids, syncs = {}, {}
    for n in names:
        full = os.path.join(root, n)
        if n.lower().endswith(".h264"):
            vids[os.path.splitext(n)[0]] = full
        elif n.lower().endswith("_sync_timestamp.csv"):
            syncs[n[: -len("_sync_timestamp.csv")]] = full
    out = []
    for stem in sorted(set(vids) | set(syncs)):
        m = CHUNK_RE.match(stem)
        # The filename carries the chunk's START time, but the file is only
        # written out when the chunk FINISHES ~302 s later, so mtime is what
        # says "the camera was alive this recently". Judging liveness by the
        # name would let a normal gap look like 10 minutes of silence.
        mtime = None
        for p in (vids.get(stem), syncs.get(stem)):
            if p:
                try:
                    t = os.path.getmtime(p)
                except OSError:
                    continue
                mtime = t if mtime is None else max(mtime, t)
        out.append({
            "stem": stem,
            "video": vids.get(stem),
            "sync": syncs.get(stem),
            "started": parse_stamp(m.group("stamp")) if m else None,
            "mtime": mtime,
        })
    out.sort(key=lambda c: (c["started"] or dt.datetime.min))
    return out


def read_sync(path):
    """Load a sync CSV into columns, tolerating a truncated final line."""
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    fi, gf, bt, wt = [], [], [], []
    for r in rows:
        try:
            fi.append(int(r["frame_in_file"]))
            gf.append(int(r["frame_global"]))
            bt.append(int(r["sensor_boottime_us"]))
            wt.append(float(r["wall_time"]))
        except (KeyError, TypeError, ValueError):
            continue        # partial last row while the file is being written
    return fi, gf, bt, wt


def qc_sync(path, cfg, final=False):
    """Quality-check one sync CSV. Returns (metrics, [problem strings]).

    `final` marks the last chunk of a camera run - the one that was cut short
    when recording stopped. A short final chunk is how stopping looks, not a
    fault, so its length checks are skipped.
    """
    th = cfg["camera"]["thresholds"]
    problems = []
    fi, gf, bt, wt = read_sync(path)
    n = len(bt)
    if n < 2:
        return {"n": n}, ["sync file %s has %d usable rows" % (os.path.basename(path), n)]

    deltas = sorted(bt[i] - bt[i - 1] for i in range(1, n))
    med = deltas[len(deltas) // 2]
    dur = (bt[-1] - bt[0]) / 1e6
    fps = n / dur if dur > 0 else 0.0

    # Dropped frames show up as an inter-frame interval well over one period.
    dropped = sum(1 for d in deltas if d > med * th["max_interval_ratio"])
    # A frame arriving far too early is just as wrong as one arriving late.
    early = sum(1 for d in deltas if d < med * th["min_interval_ratio"])
    jitter = max(abs(deltas[0] - med), abs(deltas[-1] - med))

    # frame_in_file must be a clean 0..n-1 run, and frame_global must advance
    # by exactly one per row: either breaking means frames went missing.
    fi_ok = fi and fi[0] == 0 and fi[-1] == n - 1 and len(set(fi)) == n
    gf_gaps = sum(1 for i in range(1, len(gf)) if gf[i] - gf[i - 1] != 1)

    drift_ms = ((wt[-1] - wt[0]) - dur) * 1000.0

    m = {
        "n": n, "duration_s": dur, "fps": fps, "median_interval_us": med,
        "min_interval_us": deltas[0], "max_interval_us": deltas[-1],
        "dropped": dropped, "early": early, "jitter_us": jitter,
        "frame_global_first": gf[0] if gf else None,
        "frame_global_last": gf[-1] if gf else None,
        "frame_global_gaps": gf_gaps, "fi_ok": bool(fi_ok),
        "drift_ms": drift_ms, "wall_start": wt[0], "wall_end": wt[-1],
    }

    name = os.path.basename(path).replace("_sync_timestamp.csv", "")
    # Length checks do not apply to the chunk that was truncated by stopping.
    if not final:
        if n < th["min_frames"]:
            problems.append("%s only %d frames (expect >=%d)"
                            % (name, n, th["min_frames"]))
        if n > th["max_frames"]:
            problems.append("%s %d frames (expect <=%d)" % (name, n, th["max_frames"]))
        if not (th["min_duration_s"] <= dur <= th["max_duration_s"]):
            problems.append("%s duration %.1fs outside %g-%gs"
                            % (name, dur, th["min_duration_s"], th["max_duration_s"]))
    if abs(fps - th["expected_fps"]) > th["fps_tolerance"]:
        problems.append("%s %.2f fps (expect %.2f+-%.2f)"
                        % (name, fps, th["expected_fps"], th["fps_tolerance"]))
    if dropped > th["max_dropped_frames"]:
        problems.append("%s %d dropped frames (max gap %.0f ms)"
                        % (name, dropped, deltas[-1] / 1000.0))
    if early > th["max_dropped_frames"]:
        problems.append("%s %d abnormally short frame intervals" % (name, early))
    if gf_gaps:
        problems.append("%s frame_global breaks %d times" % (name, gf_gaps))
    if not fi_ok:
        problems.append("%s frame_in_file is not a clean 0..%d run" % (name, n - 1))
    if abs(drift_ms) > th["max_clock_drift_ms"]:
        problems.append("%s sensor/wall clock drift %.0f ms" % (name, drift_ms))
    return m, problems


def qc_continuity(prev_metrics, cur_metrics, cur_name, cfg):
    """Check one chunk follows the previous with no lost frames."""
    th = cfg["camera"]["thresholds"]
    problems = []
    if not prev_metrics or not cur_metrics:
        return problems
    a = prev_metrics.get("frame_global_last")
    b = cur_metrics.get("frame_global_first")
    if a is None or b is None:
        return problems
    gap = cur_metrics.get("wall_start", 0) - prev_metrics.get("wall_end", 0)

    # A long gap means the camera stopped and started again - overnight, or
    # between experiments. Its frame counter resets, so frame_global will
    # "go backwards" and the gap will be enormous. Neither is lost data, and
    # reporting them as faults is how a watchdog teaches people to ignore it.
    restart_s = th.get("restart_gap_s", 600)
    if gap > restart_s:
        return ["%s: camera restarted after a %.0f min gap (not an error)"
                % (cur_name, gap / 60.0)] if th.get("report_restart") else []

    missing = b - a - 1
    if missing > th["max_missing_between_chunks"]:
        problems.append("%s: %d frames lost at chunk boundary" % (cur_name, missing))
    elif missing < 0:
        problems.append("%s: frame_global went backwards at chunk boundary" % cur_name)
    if gap > th["max_rollover_gap_s"]:
        problems.append("%s: %.2fs gap between chunks" % (cur_name, gap))
    return problems
