"""Core checks for the Cheetah recording watchdog.

Holds the ephys and camera logic. The command line lives in cli.py.
"""
import base64
import datetime as dt
import json
import os
import time

from . import (archive, camera, disconnect, ncs, notify, paths, plot, roles,
               rotor, signalstats, videocheck)

# Set by configure() before any check runs; the runtime files sit beside
# whichever config.json was chosen, so one checkout can serve several rigs.
STATE_PATH = None
SECRETS_PATH = None
LOG_PATH = None


def configure(runtime_dir):
    """Point state, secrets and log at this rig's runtime directory."""
    global STATE_PATH, SECRETS_PATH, LOG_PATH
    rp = paths.runtime_paths(runtime_dir)
    STATE_PATH, SECRETS_PATH, LOG_PATH = rp["state"], rp["secrets"], rp["log"]

RECORD_PERIOD_US = 16000          # 512 samples @ 32 kHz


# ---------------------------------------------------------------- utilities

def log(msg):
    line = "%s  %s" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def ts_to_local(ts_us):
    """Cheetah stamps epoch-microseconds already in local wall time."""
    return dt.datetime(1970, 1, 1) + dt.timedelta(microseconds=ts_us)


# ------------------------------------------------------------ session logic

def find_session(root, explicit=None):
    if explicit and explicit not in ("auto", "auto-newest"):
        path = explicit if os.path.isabs(explicit) else os.path.join(root, explicit)
        return path if os.path.isdir(path) else None
    best, best_m = None, -1
    try:
        entries = os.listdir(root)
    except OSError:
        return None
    for name in entries:
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        try:
            if not any(f.lower().endswith(".ncs") for f in os.listdir(path)):
                continue
            m = os.path.getmtime(path)
        except OSError:
            continue
        if m > best_m:
            best, best_m = path, m
    return best


def active_channels(session, wanted, exclude=()):
    """CSC files holding real data (bigger than a bare header)."""
    exclude = set(exclude or ())
    found = {}
    try:
        names = os.listdir(session)
    except OSError:
        return found
    for name in names:
        if not name.lower().endswith(".ncs"):
            continue
        path = os.path.join(session, name)
        try:
            if os.path.getsize(path) <= ncs.HEADER_BYTES:
                continue
        except OSError:
            continue
        stem = os.path.splitext(name)[0]
        if stem in exclude:
            continue
        if wanted in ("auto", None) or stem in wanted:
            found[stem] = path
    return found


def session_is_closed(session_path):
    """True when Cheetah closed this session's files properly.

    Cheetah stamps -TimeClosed with a real time on a clean stop and leaves a
    "File was not closed properly" sentinel while the file is open or after a
    crash. That single field is what separates "you ended the recording" from
    "the recording died", so it decides whether silence is expected.
    """
    if not session_path:
        return False
    try:
        names = sorted(n for n in os.listdir(session_path)
                       if n.lower().endswith(".ncs"))
    except OSError:
        return False
    fallback = None
    for n in names:
        p = os.path.join(session_path, n)
        try:
            if os.path.getsize(p) > ncs.HEADER_BYTES:
                return ncs.is_closed_cleanly(p)
        except OSError:
            continue
        if fallback is None:
            fallback = p
    # A session can end with every channel still header-only - recording
    # started and stopped before data accumulated. Its header still carries
    # -TimeClosed, so judge on that rather than reporting "not closed".
    return ncs.is_closed_cleanly(fallback) if fallback else False


SESSION_ALERT_LOG = "cheetahmon_alerts.log"


def log_to_session(cfg, text, session=None):
    """Append an alert to a log inside the recording's own folder.

    Alerts belong with the data they describe. monitor.log is per-machine and
    gets rotated, reset and left behind; a session's own folder travels to the
    archive, so whoever analyses the recording later can see what the watchdog
    saw at the time without having to find this machine.

    `session` must be the recording the alert is ABOUT. Looking it up here
    instead was wrong at exactly the moment it matters: find_session picks by
    modification time, so in the seconds after one recording closes and the
    next is created the two calls disagree, and a session's closing alerts
    land in its successor's log - where they describe a recording that folder
    does not contain, while the archive of the one they belong to is missing
    them.
    """
    if not cfg.get("alerts_in_session", True):
        return
    try:
        if not session:
            session = find_session(cfg["data_root"], cfg.get("session"))
        if not session or not os.path.isdir(session):
            return
        line = "%s  %s\n" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text)
        with open(os.path.join(session, SESSION_ALERT_LOG), "a",
                  encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass        # never let logging break a check


def maybe_archive(cfg, state, session, sname, reason, lines, notices, problems):
    """Copy a finished session to long-term storage, once.

    `reason` is how we concluded it was over - a clean close, or a stall long
    enough that it is clearly not coming back.
    """
    acfg = cfg.get("archive") or {}
    if not acfg.get("enabled") or not acfg.get("dest_root"):
        return

    sess_state = state.setdefault("sessions", {}).setdefault(sname, {})
    arc = sess_state.setdefault("archive", {})
    if arc.get("done"):
        return

    dest_root = acfg["dest_root"]
    if not os.path.isdir(dest_root):
        try:
            os.makedirs(dest_root, exist_ok=True)
        except OSError as exc:
            problems["archive:" + sname] = ("cannot reach archive destination %s: %s"
                                            % (dest_root, exc))
            return

    # Pick the destination once and remember it. Choosing again on a resumed
    # copy would see the half-finished folder and create a _2 beside it.
    dst = arc.get("dest")
    if not dst:
        dst = archive.unique_destination(dest_root, sname)
        arc["dest"] = dst
        arc["started_epoch"] = time.time()
    lines.append("archive: %s (%s) -> %s" % (sname, reason, os.path.basename(dst)))

    chans_wanted = acfg.get("channels")
    includes = acfg.get("include_paths", ["ConfigurationLog"])
    res = archive.copy_session(session, dst, log=log,
                               min_free_gb=acfg.get("min_free_gb", 0),
                               channels=chans_wanted, include_paths=includes)
    if not res.get("ok"):
        arc["last_error"] = res.get("error")
        problems["archive:" + sname] = ("archiving %s failed: %s"
                                        % (sname, res.get("error")))
        return

    if acfg.get("verify", True):
        ok, issues = archive.verify(session, dst, chans_wanted, includes)
        if not ok:
            arc["last_error"] = "; ".join(issues[:3])
            problems["archive:" + sname] = ("archive of %s did not verify: %s"
                                            % (sname, "; ".join(issues[:3])))
            return

    arc["done"] = True
    arc["finished_epoch"] = time.time()
    arc.pop("last_error", None)
    problems.pop("archive:" + sname, None)
    notices.append(("CheetahMon archived",
                    "archived %s to %s (%d files, %.1f GB)"
                    % (sname, os.path.basename(dst), res.get("files", 0),
                       (res.get("bytes", 0) or 0) / 1e9)))


def describe_ending(session_path, sname):
    """One line summarising a finished recording, for the end-of-session notice."""
    when, longest, nchan = "?", 0, 0
    try:
        names = [n for n in os.listdir(session_path) if n.lower().endswith(".ncs")]
    except OSError:
        names = []
    for n in names:
        p = os.path.join(session_path, n)
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        if size > ncs.HEADER_BYTES:
            nchan += 1
            longest = max(longest, ncs.record_count(size))
        if when == "?":
            tc = ncs.read_header(p).get("TimeClosed", "")
            if tc and "not closed" not in tc.lower():
                when = tc
    mins = longest * RECORD_PERIOD_US / 1e6 / 60.0
    return ("recording %s ended normally at %s after %.0f min on %d channels"
            % (sname, when, mins, nchan))


def measure(path, n_records, line_freq):
    """Stats for the most recent n_records of a channel."""
    hdr = ncs.read_header(path)
    fs = ncs.sample_rate(hdr)
    abv = ncs.adbitvolts(hdr)
    ts, samples = ncs.read_tail(path, n_records)
    if samples is None:
        return None
    st = signalstats.describe(samples, fs, abv, line_freq)
    if st is None:
        return None
    st["timing"] = signalstats.timing_report(ts, RECORD_PERIOD_US)
    st["last_ts_us"] = ts[-1] if ts else None
    return st


def find_onset(path, cfg, fs, abv, total):
    """Locate where a channel actually starts carrying signal.

    Not every source is live when Cheetah opens the files - cameras and other
    downstream kit can come up seconds or minutes later, leaving a flat noise
    floor at the head of the file. Baselining that floor would be worthless,
    so scan forward for a sustained step up in amplitude and treat that as
    record zero for this channel.

    Returns (onset_record, profile_sds). onset 0 means it was live from the
    start (or never starts, which the caller detects via the flat profile).
    """
    recs_per_s = 1e6 / RECORD_PERIOD_US
    search = int(cfg["onset_search_minutes"] * 60 * recs_per_s)
    probe = max(1, int(0.5 * recs_per_s))            # 0.5 s probe windows
    step = max(probe, int(5 * recs_per_s))           # every 5 s
    limit = min(total, search)

    profile = []
    pos = 0
    while pos + probe <= limit:
        _ts, s = ncs.read_window(path, pos, probe)
        st = signalstats.describe(s, fs, abv, cfg["line_freq"])
        profile.append((pos, st["sd_uv"] if st else 0.0))
        pos += step
    if len(profile) < 4:
        return 0, [p[1] for p in profile]

    sds = [p[1] for p in profile]
    lo = min(sds)
    top = sorted(sds)[int(len(sds) * 0.75):]         # robust plateau level
    hi = sum(top) / len(top)

    if lo <= 0:
        lo = 1e-9
    if hi / lo < cfg["onset_ratio"]:
        return 0, sds                                # no step: live throughout

    # Only a rise *out of a flat noise floor* counts as a channel coming
    # online. A channel that was already carrying real signal and then jumps
    # (saturation, a stim artefact) is a fault, not a late start - without
    # this guard the jump would be adopted as the baseline and the fault
    # would be silently normalised away.
    lsb = abv * 1e6
    if (lo / lsb) >= cfg["thresholds"]["idle_sd_adu"]:
        return 0, sds

    thresh = (lo * hi) ** 0.5                        # geometric midpoint
    for i in range(len(profile) - 3):
        if all(sds[i + k] > thresh for k in range(4)):   # sustained, not a blip
            return profile[i][0], sds
    return 0, sds


def record_at(path, ts_us):
    """Record index holding Cheetah timestamp `ts_us`, clamped to the file."""
    total = ncs.record_count(os.path.getsize(path)) - 1
    if total <= 0:
        return 0
    first, _ = ncs.read_window(path, 0, 1)
    if not first:
        return 0
    idx = int((ts_us - first[0]) / RECORD_PERIOD_US)
    return max(0, min(idx, total))


def build_baseline(path, cfg, start_record=None):
    """Reference stats for a channel, taken from `baseline_minutes` of real
    signal - measured from channel onset, not from file start.

    `start_record` overrides that: the baseline is taken from there instead.
    Used when the opening of a recording is known to be unusable - someone
    was still working on the rig - so the reference has to come from a later
    stretch. The onset search is skipped in that case: a channel that is
    already running cannot "come online", and searching would only find the
    original start again.
    """
    hdr = ncs.read_header(path)
    fs = ncs.sample_rate(hdr)
    abv = ncs.adbitvolts(hdr)
    recs_per_s = 1e6 / RECORD_PERIOD_US

    settle = int(cfg["settle_seconds"] * recs_per_s)
    span = int(cfg["baseline_minutes"] * 60 * recs_per_s)
    chunk = max(1, int(cfg["window_seconds"] * recs_per_s))
    n_chunks = max(1, int(cfg["baseline_chunks"]))

    total = ncs.record_count(os.path.getsize(path)) - 1
    if start_record is None:
        onset, profile = find_onset(path, cfg, fs, abv, total)
    else:
        onset = max(0, min(int(start_record), total))
    settle = onset + settle
    if total < settle + span:
        return None
    character = channel_character(path, cfg, onset, total, fs, abv)

    step = max(chunk, (span - chunk) // max(1, n_chunks - 1)) if n_chunks > 1 else chunk
    sds, means, lines, rails = [], [], [], []
    for i in range(n_chunks):
        start = settle + i * step
        if start + chunk > settle + span:
            break
        _ts, samples = ncs.read_window(path, start, chunk)
        st = signalstats.describe(samples, fs, abv, cfg["line_freq"])
        if st:
            sds.append(st["sd_uv"])
            means.append(st["mean_uv"])
            lines.append(st["line_ratio"])
            rails.append(st["rail_frac"])
    if not sds:
        return None

    def avg(xs):
        return sum(xs) / len(xs)

    def median(xs):
        s = sorted(xs)
        mid = len(s) // 2
        return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2.0

    lsb = abv * 1e6
    med = median(sds)
    return {
        "sd_uv": med,               # median: one artefact chunk cannot drag the baseline
        "sd_mean": avg(sds),
        "sd_min": min(sds),
        "sd_max": max(sds),
        "mean_uv": avg(means),
        "line_ratio": median(lines),
        "rail_frac": avg(rails),
        "lsb_uv": lsb,
        "character": character,
        "chunks": len(sds),
        "onset_record": onset,
        "onset_seconds": onset * RECORD_PERIOD_US / 1e6,
        "manual_start": start_record is not None,
        # An "idle" channel never carried real signal during the search window.
        # It is still watched for change, but a later rise is read as a late
        # start rather than a fault. A hand-placed start says the channel was
        # already running, so the idle reading cannot apply.
        "idle": (start_record is None
                 and (med / lsb) < cfg["thresholds"]["idle_sd_adu"]
                 and onset == 0),
    }


def channel_character(path, cfg, onset, total, fs, abv):
    """How this channel normally behaves, measured over a long window.

    A five-minute baseline says what a channel looked like at the start; it
    does not say what is *normal* for it. Two failures came from that gap:

      * CSC39 sat flat all one session and spent a fifth of the next session
        at zero by design - the five-minute baseline caught one phase and the
        other phase read as a dead channel;
      * CSC37 peaks at about twice its median a few times an hour, which is
        exactly where a fixed 2.0x ceiling sits.

    So scan up to `character_minutes` from onset, coarsely, and record the
    range the channel actually occupies plus how often it falls silent.
    """
    ccfg = cfg.get("character") or {}
    minutes = ccfg.get("minutes", 30)
    recs_per_s = 1e6 / RECORD_PERIOD_US
    probe = max(1, int(ccfg.get("probe_seconds", 0.5) * recs_per_s))
    span = int(minutes * 60 * recs_per_s)
    limit = min(total, onset + span)
    # Spacing, not a point count. CSC39 alternates on a ~30 s cycle, and
    # sampling every 30 s aliased 74 real transitions down to 2 - enough to
    # classify a bursting channel as steady and alert on it as dead. Sample
    # several times per cycle instead.
    spacing = max(1, int(ccfg.get("spacing_seconds", 5) * recs_per_s))
    usable = limit - onset - probe
    if usable <= 0:
        return None
    step = max(probe, spacing)

    lsb = abv * 1e6
    vals = []
    pos = onset
    while pos + probe <= limit:
        _ts, s = ncs.read_window(path, pos, probe)
        st = signalstats.describe(s, fs, abv, cfg["line_freq"])
        if st:
            vals.append(st["sd_uv"])
        pos += step
    if len(vals) < 5:
        return None

    seq = list(vals)        # time order, for counting transitions
    vals.sort()
    med = vals[len(vals) // 2]
    dead_uv = cfg["thresholds"]["dead_sd_adu"] * lsb
    silent = sum(1 for v in vals if v <= max(dead_uv, med * 0.05))
    p05 = vals[int(len(vals) * 0.05)]
    p95 = vals[min(len(vals) - 1, int(len(vals) * 0.95))]

    # Episodic: either it goes silent a meaningful fraction of the time, or
    # its own spread covers orders of magnitude. Amplitude cannot be judged
    # against a single number for such a channel, so stop trying.
    silent_frac = silent / float(len(vals))
    spread = (p95 / p05) if p05 > 1e-9 else 1e9

    # Transitions, in time order, between silent and active. This is what
    # separates a channel driven in bursts from one that simply died: an
    # episodic channel crosses back and forth repeatedly, a dead one crosses
    # once and stays down. Without this a channel that failed during the
    # character window would be classified "episodic" and silently excused.
    thresh = max(dead_uv, med * 0.05)
    states = [v > thresh for v in seq]
    transitions = sum(1 for i in range(1, len(states)) if states[i] != states[i - 1])
    min_tr = ccfg.get("min_transitions", 4)

    episodic = (transitions >= min_tr
                and (silent_frac >= ccfg.get("silent_fraction", 0.05)
                     or spread >= ccfg.get("episodic_spread", 20.0)))

    return {
        "median_uv": med, "min_uv": vals[0], "max_uv": vals[-1],
        "p05_uv": p05, "p95_uv": p95,
        "silent_fraction": silent_frac, "spread": spread,
        "transitions": transitions,
        "episodic": bool(episodic), "windows": len(vals),
        "minutes": minutes,
    }


def alert_band(baseline, th):
    """Amplitude band this channel must stay inside.

    Two sources of tolerance, whichever is looser:
      * a fixed ratio around the baseline median, and
      * the spread actually observed during the baseline window, widened by
        variability_margin.
    A channel that was steady for 5 min gets a tight band; a channel that was
    already swinging wildly (e.g. an episodic stim/EMG trace) widens its own
    band until it stops crying wolf, instead of paging every cycle.
    """
    med = baseline["sd_uv"]
    lo = min(th["sd_low_ratio"] * med, baseline["sd_min"] / th["variability_margin"])
    hi = max(th["sd_high_ratio"] * med, baseline["sd_max"] * th["variability_margin"])

    # The character window deliberately does NOT widen the band. Widening to
    # the extremes observed there swallows any fault that happened during it -
    # measured: a dead channel, a drop to 14% and a rise to 1639% all fell
    # inside the widened band and stopped alerting. Brief honest excursions
    # are handled by requiring persistence instead, which distinguishes them
    # from a fault by duration rather than by size.
    return lo, hi


# --------------------------------------------------------------- the check

def evaluate(cfg, state, quiet=False):
    """One pass.

    Returns (problems, lines, notices). Problems are faults and repeat until
    cleared; notices are one-shot confirmations like a recording ending
    normally, which must never nag.
    """
    problems = {}
    lines = []
    notices = []
    th = cfg["thresholds"]

    session = find_session(cfg["data_root"], cfg.get("session"))
    if not session:
        return {"nosession": "no recording session found in %s" % cfg["data_root"]}, lines, notices
    sname = os.path.basename(session)
    # Remembered so alerts are filed against the recording they describe,
    # rather than whatever find_session would pick a moment later.
    state["examined_session"] = session
    lines.append("session %s" % sname)

    # A session Cheetah closed properly is finished, not failing. Checking a
    # finished file's tail against its baseline produces nothing but noise -
    # the last window is simply the end of the recording - so report the
    # ending once and stop. Silence here is what keeps the real alerts
    # credible.
    closed = session_is_closed(session)
    sess_state = state.setdefault("sessions", {}).setdefault(sname, {})
    if closed:
        lines.append("session closed cleanly by Cheetah")
        if cfg.get("notify_on_session_end", True) and not sess_state.get("end_announced"):
            notices.append(("CheetahMon recording ended",
                            describe_ending(session, sname)))
            sess_state["end_announced"] = True
        sess_state["closed"] = True
        maybe_archive(cfg, state, session, sname, "closed cleanly",
                      lines, notices, problems)
        return problems, lines, notices

    chans = active_channels(session, cfg.get("channels", "auto"),
                            cfg.get("exclude_channels", []))
    if not chans:
        # Cheetah creates the files before it writes past the headers, so a
        # session that started seconds ago legitimately has no data yet.
        # Alerting on that greets every new recording with a fault.
        started = camera.parse_stamp(sname)
        age_min = ((dt.datetime.now() - started).total_seconds() / 60.0
                   if started else 1e9)
        grace = cfg.get("session_grace_minutes", 5)
        if age_min < grace:
            lines.append("session %s started %.1f min ago - waiting for data"
                         % (sname, age_min))
            return problems, lines, notices
        return {"nochannels": "session %s has no channels with data" % sname}, lines, notices

    recs_per_s = 1e6 / RECORD_PERIOD_US
    n_win = max(1, int(cfg["window_seconds"] * recs_per_s))

    # --- is it still being written? --------------------------------------
    sizes = {c: os.path.getsize(p) for c, p in chans.items()}
    total_bytes = sum(sizes.values())

    # Channels are written in lockstep (verified: identical byte counts across
    # all 12 live channels). A single channel falling behind means that board
    # or stream died while the rest kept going - invisible to a total-bytes
    # check, so compare each channel against the furthest-ahead one.
    counts = {c: ncs.record_count(s) for c, s in sizes.items()}
    lead = max(counts.values()) if counts else 0
    for c, n in sorted(counts.items()):
        behind = lead - n
        if behind > th["max_channel_lag_records"]:
            problems["desync:" + c] = "%s stopped writing: %.0fs behind the other channels" % (
                c, behind * RECORD_PERIOD_US / 1e6)

    # Measure write lag from the furthest-ahead channel, not an arbitrary one.
    ref_chan = max(counts, key=counts.get) if counts else sorted(chans)[0]
    ref_stats = measure(chans[ref_chan], n_win, cfg["line_freq"])

    lag_s = None
    if ref_stats and ref_stats.get("last_ts_us"):
        lag_s = (dt.datetime.now() - ts_to_local(ref_stats["last_ts_us"])).total_seconds()
        lines.append("write lag %.0fs" % lag_s)

    # A cleanly closed session already returned above, so from here on the
    # recording is live and silence is a fault.
    prev_bytes = sess_state.get("last_total_bytes")
    prev_time = sess_state.get("last_check_epoch")

    if lag_s is not None and lag_s > th["max_write_lag_s"]:
        problems["stalled"] = "file stalled: no new data for %.0fs" % lag_s
        # A recording that died never gets a -TimeClosed, so a long stall is
        # the only signal that it is over. Wait well past the alert threshold
        # before archiving, so a brief hiccup the rig recovers from does not
        # trigger a copy of a session that is still running.
        after = (cfg.get("archive") or {}).get("after_stall_minutes", 15)
        if lag_s > after * 60:
            maybe_archive(cfg, state, session, sname,
                          "stalled %.0f min" % (lag_s / 60.0),
                          lines, notices, problems)
    elif prev_bytes is not None and prev_time:
        elapsed = time.time() - prev_time
        grew = total_bytes - prev_bytes
        expected = len(chans) * (ncs.RECORD_BYTES * recs_per_s) * elapsed
        if elapsed > 30 and expected > 0:
            frac = grew / expected
            lines.append("growth %.0f MB in %.0fs (%.0f%% of expected)"
                         % (grew / 1e6, elapsed, frac * 100))
            if frac < th["min_growth_fraction"]:
                problems["growth"] = (
                    "file growing too slowly: %.0f%% of expected (%.0f MB/%.0fmin)"
                    % (frac * 100, grew / 1e6, elapsed / 60))

    # --- baseline ---------------------------------------------------------
    # Captured per channel, not all at once: a source that comes up late only
    # has enough post-onset signal to baseline on a later pass.
    baselines = dict(sess_state.get("baselines") or {})
    newly = []
    # A hand-placed start point, set by the `rebaseline` command when the
    # opening of a recording is known to be unusable.
    after_us = sess_state.get("baseline_after_us")
    for c, p in sorted(chans.items()):
        if c in baselines:
            continue
        sr = record_at(p, after_us) if after_us else None
        b = build_baseline(p, cfg, sr)
        if b:
            baselines[c] = b
            newly.append("%s%s" % (c, (" (onset +%.0fs)" % b["onset_seconds"])
                                   if b["onset_record"] else ""))
    if newly:
        lines.append("baseline captured from %g min of signal%s: %s"
                     % (cfg["baseline_minutes"],
                        " after the hand-set start point" if after_us
                        else " from the start of the recording",
                        ", ".join(newly)))
    pending = [c for c in chans if c not in baselines]
    if pending:
        lines.append("baseline pending: %s" % ", ".join(sorted(pending)))

    # --- channels with a declared role ------------------------------------
    # These carry signals whose expected behaviour is known in advance, so
    # they are checked against that spec rather than against their own past.
    # Far more sensitive: "no sync pulse for 90 s" is a hard fault visible in
    # seconds, where amplitude monitoring needs minutes and a threshold
    # argument. Such channels are not amplitude-judged at all.
    channel_roles = cfg.get("channel_roles") or {}
    for c in sorted(chans):
        spec = channel_roles.get(c)
        if not spec or not spec.get("enabled", True):
            continue
        rm, rprobs = roles.check(c, chans[c], spec, cfg)
        for i, text in enumerate(rprobs):
            problems["role%d:%s" % (i, c)] = text
        if rm and not quiet:
            if spec.get("role") == "pulse_code":
                lines.append("  %s [%s] %d pulses, %.2f-%.2f s, period %.1f s"
                             % (c, spec["role"], rm.get("pulses", 0),
                                rm.get("dur_min", 0), rm.get("dur_max", 0),
                                rm.get("period_med", 0)))
            else:
                lines.append("  %s [%s] %d cycles, on %.1f s, period %.1f s"
                             % (c, spec["role"], rm.get("cycles", 0),
                                rm.get("on_med", 0), rm.get("period_med", 0)))

    # --- disconnect / cable break -----------------------------------------
    # Separate from the amplitude band above, and deliberately so. The
    # amplitude test asks "is this channel the size it used to be"; these ask
    # for two specific electrical signatures over a five-minute occupancy.
    # They apply to channels that are amplitude-exempt too - CSC43 is episodic
    # by design, which excuses it from the band but not from being unplugged.
    dcfg = cfg.get("disconnect") or {}
    if dcfg.get("enabled"):
        dstate = sess_state.setdefault("disconnect", {})
        for c in sorted(set(dcfg.get("channels") or []) & set(chans)):
            try:
                _summary, dprobs, note = disconnect.check(
                    c, chans[c], cfg, baselines.get(c), dstate)
            except (OSError, ValueError) as exc:
                lines.append("  %s disconnect check failed: %s" % (c, exc))
                continue
            problems.update(dprobs)
            if not quiet:
                lines.append("  " + note)

    # --- per-channel comparison -------------------------------------------
    exempt = set(cfg.get("amplitude_exempt", []))
    for c in sorted(chans):
        if c in channel_roles and channel_roles[c].get("enabled", True):
            continue        # judged by its role, not its amplitude
        st = ref_stats if c == ref_chan else measure(chans[c], n_win, cfg["line_freq"])
        if st is None:
            continue
        b = baselines.get(c)
        desc = "%s sd %.1fuV" % (c, st["sd_uv"])
        auto = ((baselines.get(c) or {}).get("character") or {}).get("episodic")
        if c in exempt or auto:
            # Still covered by the write-stall and desync checks above; only
            # its amplitude is unjudgeable. Either it was listed by hand, or
            # it was measured over the character window to spend part of its
            # time silent / to span orders of magnitude - a channel driven in
            # bursts, which no single baseline can describe.
            if not quiet:
                lines.append("  %s (amplitude exempt%s)"
                             % (desc, ", auto-detected" if auto and c not in exempt else ""))
            continue
        if b:
            ratio = st["sd_uv"] / b["sd_uv"] if b["sd_uv"] > 1e-9 else 0.0
            desc += " (%.0f%% of base %.1f)" % (ratio * 100, b["sd_uv"])

            # A channel carrying no signal cannot be judged by ratio. One
            # here sits at 1.9 uV of noise, so 3 uV of drift reads as 270%
            # and alerts about nothing. Below an absolute floor the ratio is
            # meaningless, so say so and move on.
            if b["sd_uv"] < cfg.get("min_baseline_uv", 10.0):
                if not quiet:
                    lines.append("  %s (below %.0fuV - no signal to judge)"
                                 % (desc, cfg.get("min_baseline_uv", 10.0)))
                sess_state.setdefault("pending", {}).pop(c, None)
                continue

            # Dead-channel floor in AD units, not microvolts: this rig mixes
            # 1000 uV and 50000 uV input ranges, so a fixed uV threshold would
            # mean totally different things on different channels.
            lsb = b.get("lsb_uv") or 1e-9
            sd_adu = st["sd_uv"] / lsb
            base_adu = b["sd_uv"] / lsb
            lo, hi = alert_band(b, th)

            # A channel that was idle through the onset search and has now
            # come alive started late rather than failed. Adopt the new signal
            # as its baseline instead of paging about a rise.
            if b.get("idle") and sd_adu >= th["idle_sd_adu"] * cfg["onset_ratio"]:
                baselines.pop(c, None)
                lines.append("  %s came online late (%.1fuV) - re-baselining"
                             % (c, st["sd_uv"]))
                continue

            # Amplitude faults must persist. A single 2-second window outside
            # the band is not evidence: CSC37 honestly peaks near 2x its
            # median a few times an hour, which a fixed ceiling can only ever
            # meet with a false alarm. A real fault is still there on the next
            # check, so cost is one cycle of delay and the gain is not firing
            # on every transient. Sustained is the signal; large is not.
            pend = sess_state.setdefault("pending", {})
            fault = None
            if sd_adu < th["dead_sd_adu"] and base_adu >= th["dead_sd_adu"] * 3:
                fault = ("dead", "%s DEAD %.2fuV (base %.1f)"
                         % (c, st["sd_uv"], b["sd_uv"]))
            elif st["sd_uv"] < lo:
                fault = ("drop", "%s dropped to %.0f%% (%.1f vs %.1fuV)"
                         % (c, ratio * 100, st["sd_uv"], b["sd_uv"]))
            elif st["sd_uv"] > hi:
                fault = ("rise", "%s rose to %.0f%% (%.1f vs %.1fuV)"
                         % (c, ratio * 100, st["sd_uv"], b["sd_uv"]))

            need = cfg.get("amplitude_confirmations", 2)
            if fault:
                kind, text = fault
                seen = pend.get(c, {}).get("count", 0) if pend.get(c, {}).get("kind") == kind else 0
                seen += 1
                pend[c] = {"kind": kind, "count": seen}
                if seen >= need:
                    problems["%s:%s" % (kind, c)] = text
                elif not quiet:
                    lines.append("  %s %s seen %d/%d - waiting to confirm"
                                 % (c, kind, seen, need))
            else:
                pend.pop(c, None)

            if st["rail_frac"] > th["rail_frac_max"] > b["rail_frac"]:
                problems["rail:" + c] = "%s saturating %.1f%% of samples" % (
                    c, st["rail_frac"] * 100)

            if (st["line_ratio"] > th["line_ratio_min"]
                    and st["line_ratio"] - b["line_ratio"] > th["line_ratio_rise"]):
                problems["line:" + c] = "%s %gHz noise up (%.2f vs %.2f)" % (
                    c, cfg["line_freq"], st["line_ratio"], b["line_ratio"])
        if not quiet:
            lines.append("  " + desc)

    if ref_stats and ref_stats.get("timing"):
        t = ref_stats["timing"]
        if t["big_gaps"] > th["max_big_gaps"]:
            problems["timing"] = "%d timestamp gaps on %s" % (t["big_gaps"], ref_chan)

    # --- persist ----------------------------------------------------------
    # Merge rather than replace: flags such as end_announced must survive.
    entry = state.setdefault("sessions", {}).setdefault(sname, {})
    entry.update({
        "last_total_bytes": total_bytes,
        "last_check_epoch": time.time(),
        "baselines": baselines,
        "closed": False,     # a closed session returns before reaching here
    })
    return problems, lines, notices


# ----------------------------------------------------------- camera checks

def _b64(data):
    return base64.b64encode(bytes(data)).decode("ascii")


def _unb64(text):
    return base64.b64decode(text.encode("ascii"))


def analyse_chunk(path, cfg, n_expected):
    """Decode a chunk and return (static_frame, temporal_sd, w, h)."""
    vcfg = cfg["camera"]["video"]
    w, h = vcfg["width"], vcfg["height"]
    frames = videocheck.sample_gray(
        cfg["camera"]["ffmpeg"], path, vcfg["sample_frames"],
        n_expected or vcfg["assumed_frames"], w, h, vcfg["decode_timeout_s"])
    if len(frames) < vcfg["min_sampled_frames"]:
        return None, None, w, h
    return videocheck.median_frame(frames), videocheck.temporal_sd(frames), w, h


def check_camera(cfg, state, quiet=False):
    """Timestamp QC plus static-scene comparison on the newest finished chunk."""
    problems = {}
    lines = []
    ccfg = cfg.get("camera") or {}
    if not ccfg.get("enabled"):
        return problems, lines

    th = ccfg["thresholds"]
    cstate = state.setdefault("camera", {})
    root = ccfg["root"]

    # The reference scene belongs to one recording session. When a new session
    # starts the old reference has to go: comparing today's video against
    # yesterday's scene would either cry wolf over a rearranged cage or, worse,
    # quietly accept a camera that was knocked between sessions.
    sess_path = find_session(cfg["data_root"], cfg.get("session"))
    sess_name = os.path.basename(sess_path) if sess_path else None
    recording_active = not session_is_closed(sess_path)

    # The video share holds one folder per animal, so the directory changes
    # with the subject. Pick whichever folder is actually being written to,
    # preferring one active since this recording started.
    sess_epoch = None
    if sess_name:
        started = camera.parse_stamp(sess_name)
        if started:
            sess_epoch = started.timestamp()
    root, note = camera.resolve_dir(root, ccfg.get("subdir", "auto"), sess_epoch)
    if note:
        lines.append("camera: " + note)
    lines.append("camera: watching %s" % os.path.basename(root.rstrip("\\/")))

    # A reference belongs to one session AND one animal folder; either
    # changing means the old scene is no longer the right comparison.
    # A hand-set reference point belongs to the session it was set in. It
    # must not survive into the next recording, where the opening is normal
    # again and deferring the reference would only blind the camera checks.
    if cstate.get("reference_after") and cstate.get("reference_after_session") != sess_name:
        cstate.pop("reference_after", None)
        cstate.pop("reference_after_session", None)
        lines.append("camera: hand-set reference point cleared - new session")

    ref = cstate.get("reference") or {}
    if ref and (ref.get("session") != sess_name or ref.get("camdir") != root):
        for key in ("reference", "previous", "last_checked_stem", "last_sync_metrics"):
            cstate.pop(key, None)
        why = ("new session %s" % (sess_name or "?")
               if ref.get("session") != sess_name
               else "camera folder changed to %s" % os.path.basename(root))
        lines.append("camera: %s - rebuilding reference scene" % why)

    chunks = camera.find_chunks(root)
    if not chunks:
        problems["cam_nochunks"] = "no camera files found in %s" % root
        return problems, lines
    lines.append("camera: %d chunks" % len(chunks))

    # --- is the camera still producing? ----------------------------------
    # Only expected to be producing while a recording is actually running.
    # When Cheetah has closed the session properly the camera stops too, and
    # paging about that would mean an alert at the end of every normal
    # session - which trains people to ignore the alerts that matter.
    expect_live = recording_active or not ccfg.get("require_active_session", True)
    # The camera does not necessarily start the instant the recording does.
    sess_started = camera.parse_stamp(sess_name) if sess_name else None
    if expect_live and sess_started:
        age_min = (dt.datetime.now() - sess_started).total_seconds() / 60.0
        if age_min < cfg.get("session_grace_minutes", 5) + th["max_chunk_age_min"]:
            expect_live = False
    newest = chunks[-1]
    prev_newest = cstate.get("newest_stem")
    now = time.time()
    if newest.get("mtime"):
        age_min = (now - newest["mtime"]) / 60.0
        lines.append("camera: newest chunk %s written %.1f min ago%s"
                     % (newest["stem"][-19:], age_min,
                        "" if expect_live else " (recording stopped; not expected)"))
        if expect_live and age_min > th["max_chunk_age_min"]:
            problems["cam_stalled"] = ("no new camera file for %.0f min (newest %s)"
                                       % (age_min, newest["stem"][-19:]))
    # Relative check too: this PC's clock drifts, so also notice that the
    # newest chunk simply stopped advancing between our own checks.
    if prev_newest == newest["stem"]:
        since = (now - cstate.get("newest_seen_epoch", now)) / 60.0
        if expect_live and since > th["max_no_new_chunk_min"]:
            problems["cam_norotate"] = ("camera chunk %s has not rotated in %.0f min"
                                        % (newest["stem"][-19:], since))
    else:
        cstate["newest_stem"] = newest["stem"]
        cstate["newest_seen_epoch"] = now

    # Every finished chunk must have both halves of the pair.
    for c in chunks[:-1]:
        if not c["video"]:
            problems["cam_novideo:" + c["stem"]] = "%s has no .h264" % c["stem"][-19:]
        if not c["sync"]:
            problems["cam_nosync:" + c["stem"]] = "%s has no sync_timestamp.csv" % c["stem"][-19:]

    # --- the newest finished chunk ---------------------------------------
    finished = [c for c in chunks[:-1] if c["sync"] and c["video"]]
    if not finished:
        lines.append("camera: no finished chunk to inspect yet")
        return problems, lines

    # The reference must come from the START of this session, not from
    # whatever chunk happened to be current when the watchdog first ran -
    # otherwise a camera already knocked askew becomes the thing we call
    # normal. Anchor it to the Cheetah session so both halves of the rig
    # describe the same stretch of time.
    ref_choice = ccfg.get("reference_chunk", "session_start")
    ref_target = None
    if ref_choice == "session_start":
        sess_start = camera.parse_stamp(sess_name) if sess_name else None
        # A hand-set point takes precedence over the session start, for the
        # same reason the ephys baseline has one: if the opening of the
        # recording was spent adjusting the camera, the first chunk of the
        # session is the worst possible reference. Only chunks that STARTED
        # after the point qualify - one that merely finished after it still
        # contains the disturbance.
        pinned = cstate.get("reference_after")
        if pinned:
            try:
                at = dt.datetime.fromisoformat(pinned)
                sess_start = max(sess_start, at) if sess_start else at
            except (TypeError, ValueError):
                pass
        if sess_start:
            later = [c for c in finished if c["started"] and c["started"] >= sess_start]
            ref_target = later[0] if later else None
        if ref_target is None and not cstate.get("reference"):
            # The camera has produced nothing since this recording started, so
            # there is no scene from this session to compare against yet. Wait
            # for one. Falling back to an older chunk would silently measure
            # today against yesterday's cage - which is exactly what happened
            # before this guard existed.
            lines.append("camera: no chunk yet from %s - deferring the "
                         "reference scene"
                         % ("the hand-set start point" if cstate.get("reference_after")
                            else "this session"))
            cstate["last_checked_stem"] = None
            return problems, lines
        if ref_target is None:
            ref_target = finished[-1]
    elif ref_choice in ("current", "first"):
        ref_target = finished[0] if ref_choice == "first" else finished[-1]
    else:
        match = [c for c in finished if c["stem"].endswith(ref_choice)]
        ref_target = match[0] if match else finished[0]

    target = finished[-1]
    stem = target["stem"]
    if cstate.get("last_checked_stem") == stem:
        lines.append("camera: %s already checked" % stem[-19:])
        return problems, lines

    # --- sync timestamp QC ------------------------------------------------
    # Was this chunk the last of a run? If the next chunk starts long after
    # this one, the camera stopped here and this chunk is short by nature.
    idx = chunks.index(target) if target in chunks else -1
    nxt = chunks[idx + 1] if 0 <= idx < len(chunks) - 1 else None
    is_final = False
    if nxt and target.get("started") and nxt.get("started"):
        gap_s = (nxt["started"] - target["started"]).total_seconds()
        is_final = gap_s > th.get("restart_gap_s", 600)
    metrics, probs = camera.qc_sync(target["sync"], cfg, final=is_final)
    if is_final:
        lines.append("camera: %s was the last chunk before a stop - "
                     "length checks skipped" % stem[-19:])
    for i, p in enumerate(probs):
        problems["cam_sync%d:%s" % (i, stem)] = p
    lines.append("camera: %s %d frames %.2f fps dropped=%d drift=%.0fms"
                 % (stem[-19:], metrics.get("n", 0), metrics.get("fps", 0),
                    metrics.get("dropped", 0), metrics.get("drift_ms", 0)))

    prev_metrics = cstate.get("last_sync_metrics")
    for i, p in enumerate(camera.qc_continuity(prev_metrics, metrics, stem[-19:], cfg)):
        problems["cam_cont%d:%s" % (i, stem)] = p

    size = os.path.getsize(target["video"])
    if size < th["min_video_bytes"]:
        problems["cam_small:" + stem] = "%s video only %.1f MB" % (stem[-19:], size / 1e6)

    # --- static scene comparison -----------------------------------------
    if ccfg["video"].get("enabled", True):
        try:
            static, tsd, w, h = analyse_chunk(target["video"], cfg, metrics.get("n"))
        except Exception as exc:
            problems["cam_decode:" + stem] = "%s decode failed: %s" % (
                stem[-19:], type(exc).__name__)
            static = None
        if static is not None:
            ref = cstate.get("reference")
            if not ref:
                # Build the reference from the session-start chunk, decoding it
                # separately when it is not the chunk we just looked at.
                if ref_target["stem"] == stem:
                    rstat, rtsd = static, tsd
                else:
                    try:
                        rstat, rtsd, w, h = analyse_chunk(ref_target["video"], cfg, None)
                    except Exception as exc:
                        rstat = None
                        problems["cam_refdecode"] = "reference chunk decode failed: %s" % (
                            type(exc).__name__)
                if rstat is None:
                    rstat, rtsd = static, tsd
                    lines.append("camera: falling back to current chunk for reference")
                stem_for_ref = ref_target["stem"] if rstat is not static else stem
                mask = videocheck.build_wall_mask(rstat, rtsd, w, h, cfg)
                nwall, wmean, wsd = videocheck.masked_stats(rstat, mask, 1)
                nedge = sum(1 for m in mask if m == 2)
                if nwall < cfg["camera"]["video"]["min_wall_pixels"]:
                    problems["cam_mask:" + stem] = (
                        "reference mask found only %d wall pixels" % nwall)
                else:
                    cstate["reference"] = {
                        "stem": stem_for_ref, "session": sess_name,
                        "camdir": root, "w": w, "h": h,
                        "static": _b64(rstat), "mask": _b64(mask),
                        "wall_mean": wmean, "wall_sd": wsd,
                        "n_wall": nwall, "n_edge": nedge,
                    }
                    lines.append("camera: reference scene set from %s "
                                 "(%d wall px, %d edge px)"
                                 % (stem_for_ref[-19:], nwall, nedge))
                    ref = cstate["reference"]
            # Compare whenever a reference exists and this is not that very
            # chunk - including on the pass that just created it, so a camera
            # already bumped earlier in the session is caught immediately.
            if ref and ref.get("stem") != stem:
                rstatic = _unb64(ref["static"])
                mask = _unb64(ref["mask"])
                # Align on everything left after the arena is removed - wall
                # and rim together. Edges alone leave too few pixels once the
                # arena goes (79 on this rig), and the wall, though low in
                # contrast, is large and never moves unless the camera does.
                edge_w = bytes(1 if m else 0 for m in mask)
                dx, dy, sad_best, sad_zero = videocheck.best_shift(
                    rstatic, static, w, h, cfg["camera"]["video"]["max_shift_px"],
                    weight=edge_w)
                _cdx, _cdy, agree_ref, _nt = videocheck.consensus_shift(
                    rstatic, static, w, h, mask,
                    cfg["camera"]["video"]["max_shift_px"],
                    tile=cfg["camera"]["video"].get("consensus_tile_px", 30),
                    min_tile_px=cfg["camera"]["video"].get("consensus_min_tile_px", 120))
                dx, dy = _cdx, _cdy
                _, wmean, wsd = videocheck.masked_stats(static, mask, 1)
                bright = wmean / ref["wall_mean"] if ref["wall_mean"] else 0.0
                contrast = wsd / ref["wall_sd"] if ref["wall_sd"] else 0.0
                shift = max(abs(dx), abs(dy))

                # The raw difference against session start grows slowly all
                # session as bedding and nest get rearranged - measured 5.7
                # after one hour versus 0.8-1.9 between neighbours. Judging
                # "has the scene changed" against the reference would
                # therefore drift into a false alarm on a long recording.
                # So: position is judged against the session reference (a bump
                # must never be forgiven, however gradual), while sudden change
                # is judged against the PREVIOUS chunk, where slow drift
                # cancels out and only an abrupt event stands out.
                # Measured over the WALL, not the edges. The edge mask contains
                # the rod and the tether, which sit exactly where the animal
                # lives, so an animal simply waking up and moving drove this to
                # 7.2 while the wall stayed at 0.61. The wall is the part of
                # the scene the animal cannot occupy, so change there means
                # something happened to the view rather than inside it.
                wall_w = bytes(1 if m == 1 else 0 for m in mask)
                prev = cstate.get("previous")
                sad_prev = None
                if prev and prev.get("stem") != stem:
                    pstatic = _unb64(prev["static"])
                    sad_prev = videocheck.masked_sad(pstatic, static, wall_w)
                sad_ref_wall = videocheck.masked_sad(rstatic, static, wall_w)

                lines.append("camera: %s vs ref %s  shift=(%+d,%+d) edge_sad=%.1f "
                             "(best %.1f) wall_ref=%.2f wall_prev=%s "
                             "bright=x%.3f contrast=x%.3f"
                             % (stem[-19:], ref["stem"][-19:], dx, dy, sad_zero, sad_best,
                                sad_ref_wall,
                                ("%.2f" % sad_prev) if sad_prev is not None else "-",
                                bright, contrast))

                # A bump translates every region by the same amount, so the
                # test is regional AGREEMENT, not the size of one estimate.
                # The wall is low in texture and matching it is
                # ill-conditioned: a single whole-mask estimate returns a
                # confident-looking number that is really an average of
                # unrelated local minima. Measured on a camera that had not
                # moved, tiles disagreed completely while the whole-mask
                # estimate read a steady (-1,+5) for half an hour and alerted
                # repeatedly.
                #
                # The estimate also wanders by a pixel or three late in a long
                # session, once enough of the masked bedding has been rearranged
                # (measured (0,-1) at 90 min, (-3,+3) at 135 min on a camera
                # that had not moved). So require the SAME displacement twice
                # running: a real bump holds its new position indefinitely,
                # while alignment noise lands somewhere different each time.
                # Cost is one cycle of delay; benefit is not crying wolf.
                # Measure the STEP between consecutive chunks, not the offset
                # from session start. A bump is an event: it happens once and
                # the camera then sits at its new position. Comparing against
                # the session reference turns one small nudge into an alert
                # that repeats for the rest of the recording - which is
                # exactly what happened here. Measured chunk-to-chunk, a
                # healthy rig reads (0,0) or (0,1) all day, and a real nudge
                # appeared as a single (0,+5).
                sdx = sdy = 0
                sagree = 0.0
                ntiles = 0
                if prev and prev.get("stem") != stem:
                    sdx, sdy, sagree, ntiles = videocheck.consensus_shift(
                        _unb64(prev["static"]), static, w, h, mask,
                        cfg["camera"]["video"]["max_shift_px"],
                        tile=cfg["camera"]["video"].get("consensus_tile_px", 30),
                        min_tile_px=cfg["camera"]["video"].get(
                            "consensus_min_tile_px", 120))
                    lines.append("camera: step since previous chunk (%+d,%+d), "
                                 "%.0f%% of %d tiles agree"
                                 % (sdx, sdy, sagree * 100, ntiles))
                step = max(abs(sdx), abs(sdy))

                if (step >= th["bump_shift_px"]
                        and sagree >= th.get("min_tile_agreement", 0.4)):
                    problems["cam_bump"] = ("camera moved: scene stepped (%+d,%+d) px "
                                            "between consecutive chunks" % (sdx, sdy))
                elif sad_prev is not None and sad_prev > th["scene_sad_max"]:
                    problems["cam_scene"] = ("camera background changed abruptly "
                                             "(diff %.1f vs previous chunk)" % sad_prev)
                elif (shift >= th.get("drift_shift_px", 8)
                      and agree_ref >= th.get("min_tile_agreement", 0.4)):
                    problems["cam_drift"] = ("camera view has drifted %+d,%+d px from "
                                             "session start" % (dx, dy))
                elif sad_ref_wall > th["scene_sad_ref_max"]:
                    problems["cam_drift"] = ("camera background has drifted from session "
                                             "start (diff %.1f)" % sad_ref_wall)
                if not (th["bright_lo"] <= bright <= th["bright_hi"]):
                    problems["cam_bright"] = ("camera view brightness x%.2f of start "
                                              "- lens covered?" % bright)
                if not (th["contrast_lo"] <= contrast <= th["contrast_hi"]):
                    problems["cam_contrast"] = ("camera view contrast x%.2f of start "
                                                "- lens covered or defocused?" % contrast)

                # Any camera fault gets a picture. "Has the camera moved or is
                # that just the animal?" is unanswerable from a number on a
                # phone, and obvious from the difference panel.
                if any(k.startswith("cam_") for k in problems):
                    outdir = os.path.dirname(STATE_PATH or ".")
                    out = os.path.join(outdir, "last_camera_alert.png")
                    # Difference is computed on the static frames the checks
                    # use; the two photographs are real frames, because a
                    # person needs to recognise the scene, not the algorithm's
                    # working image.
                    dpath = os.path.join(outdir, "_camdiff.pgm")
                    d = bytearray(w * h)
                    for i in range(w * h):
                        v = abs(rstatic[i] - static[i]) * 4
                        d[i] = 255 if v > 255 else v
                    videocheck.write_pgm(dpath, bytes(d), w, h)
                    # Prefer the immediately preceding chunk, so BEFORE/AFTER
                    # brackets the moment. Fall back to the session reference
                    # when there is no previous chunk, or when it would be the
                    # same file - comparing a chunk with itself shows nothing.
                    before_vid = (prev or {}).get("video")
                    before_lbl = (prev or {}).get("stem", "")
                    if not before_vid or before_vid == target["video"]:
                        before_vid = ref_target.get("video")
                        before_lbl = ref.get("stem", "")
                    before_lbl = (before_lbl or "start")[-8:]
                    img, perr = plot.render_camera_alert(
                        cfg["camera"]["ffmpeg"], out, before_vid, target["video"],
                        "BEFORE  " + before_lbl, "AFTER  " + stem[-8:],
                        diff_pgm=dpath)
                    try:
                        os.remove(dpath)
                    except OSError:
                        pass
                    if img:
                        cstate["alert_image"] = img
                        lines.append("camera: alert image -> %s" % os.path.basename(img))
                    elif perr:
                        lines.append("camera: alert image failed (%s)" % perr[:80])

            # Remember this chunk as the neighbour for the next comparison.
            cstate["previous"] = {"stem": stem, "static": _b64(static),
                                  "video": target["video"]}


    # --- is the rotor actually turning? -----------------------------------
    # Runs on the same finished chunk, but answers a different question:
    # the camera checks above ask whether the VIEW is still trustworthy,
    # this asks whether the thing in view is moving when it is told to.
    try:
        sess_path = state.get("examined_session")
        csc39 = None
        if sess_path:
            cand = os.path.join(sess_path, "CSC39.ncs")
            csc39 = cand if os.path.exists(cand) else None
        rprobs, rlines = rotor.check(cfg, state, root, target, csc39,
                                     cfg["camera"]["ffmpeg"])
        problems.update(rprobs)
        lines.extend(rlines)
    except Exception as exc:
        lines.append("rotor: check failed (%s: %s)" % (type(exc).__name__, exc))
    cstate["last_checked_stem"] = stem
    cstate["last_sync_metrics"] = metrics
    return problems, lines


# ---------------------------------------------------------- alert plumbing

def reconcile(cfg, state, problems):
    """Decide what to send: new problems, overdue repeats, recoveries."""
    now = time.time()
    active = state.setdefault("active_alerts", {})
    renotify = cfg["renotify_minutes"] * 60

    fresh, repeat = [], []
    for key, text in problems.items():
        rec = active.get(key)
        if rec is None:
            active[key] = {"first": now, "last_notified": now, "text": text}
            fresh.append((key, text))
        elif now - rec["last_notified"] >= renotify:
            rec["last_notified"] = now
            rec["text"] = text
            repeat.append((key, text))

    cleared = []
    for key in list(active):
        if key not in problems:
            cleared.append((key, active[key]["text"]))
            del active[key]

    return fresh, repeat, cleared


AMPLITUDE_KEYS = ("dead", "drop", "rise", "rail", "line", "desync")


def _ffmpeg(cfg):
    tool = (cfg.get("camera") or {}).get("ffmpeg")
    return tool or paths.find_tool(None, "ffmpeg")


def build_amplitude_evidence(cfg, state, problems):
    """Plot channel amplitude over the last hour for a recording alert.

    An alert says a channel is at 33% of baseline. The plot says whether it
    has been there for forty minutes or for one window, and whether the other
    channels moved with it. Those are the two things that decide whether to
    walk to the rig.
    """
    pcfg = cfg.get("plot") or {}
    if not pcfg.get("enabled", True):
        return None
    try:
        session = find_session(cfg["data_root"], cfg.get("session"))
        if not session:
            return None
        sname = os.path.basename(session)
        chans = active_channels(session, cfg.get("channels", "auto"),
                                cfg.get("exclude_channels", []))
        baselines = (state.get("sessions", {}).get(sname, {}).get("baselines")) or {}
        if not chans or not baselines:
            return None

        flagged = set()
        for key in problems:
            if ":" in key and key.split(":", 1)[0] in AMPLITUDE_KEYS:
                flagged.add(key.split(":", 1)[1])

        span = pcfg.get("span_minutes", 60)
        prof = plot.amplitude_profile(session, chans, span,
                                      pcfg.get("points", 90))
        if not prof:
            return None
        out = os.path.join(os.path.dirname(STATE_PATH or "."),
                           "last_recording_alert.png")
        path, err = plot.render_amplitude_plot(
            out, _ffmpeg(cfg), prof, baselines, flagged, span,
            cfg["thresholds"],
            title="%s - amplitude vs baseline, last %g min" % (sname, span),
            exempt=cfg.get("amplitude_exempt", []))
        if err:
            log("amplitude plot failed: %s" % err)
        return path
    except Exception as exc:
        log("amplitude plot error %s: %s" % (type(exc).__name__, exc))
        return None


def compose(fresh, repeat, cleared, stamp, camera_keys=()):
    """Alerts, split by what evidence answers them.

    Camera faults and recording faults go out as separate messages so each can
    carry its own picture - a scene comparison for the camera, an amplitude
    plot for the channels. One combined message could only carry one of them.
    Returns [(subject, body, evidence_kind)].
    """
    camera_keys = set(camera_keys)

    def split(items):
        cam = [t for k, t in items if k in camera_keys]
        rig = [t for k, t in items if k not in camera_keys]
        return cam, rig

    f_cam, f_rig = split(fresh)
    r_cam, r_rig = split(repeat)

    msgs = []
    for label, fr, rp, kind in (("camera", f_cam, r_cam, "camera"),
                                ("recording", f_rig, r_rig, "recording")):
        if not fr and not rp:
            continue
        items = fr + ["(ongoing) " + r for r in rp]
        msgs.append(("CheetahMon %s ALERT" % label,
                     "%s %s ALERT\n%s" % (stamp, label.upper(), "\n".join(items)),
                     kind))
    if cleared:
        texts = [t for _k, t in cleared]
        msgs.append(("CheetahMon OK", "%s recovered\n%s" % (stamp, "\n".join(texts)),
                     None))
    return msgs


def run_once(cfg, state, send=True, quiet=False):
    problems, lines, notices = evaluate(cfg, state, quiet=quiet)
    try:
        cam_problems, cam_lines = check_camera(cfg, state, quiet=quiet)
        problems.update(cam_problems)
        lines.extend(cam_lines)
    except Exception as exc:
        problems["cam_error"] = "camera check failed: %s: %s" % (type(exc).__name__, exc)
    for ln in lines:
        log(ln)
    if problems:
        for p in problems.values():
            log("PROBLEM: " + p)
    else:
        log("all checks OK")

    fresh, repeat, cleared = reconcile(cfg, state, problems)
    stamp = dt.datetime.now().strftime("%m-%d %H:%M")
    cam_keys = [k for k in problems if k.startswith("cam_")]
    raw = compose(fresh, repeat, cleared, stamp, camera_keys=cam_keys)

    # Each kind of alert carries the picture that answers it: a scene
    # comparison for the camera, an amplitude plot for the channels.
    evidence = {"camera": (state.get("camera") or {}).pop("alert_image", None),
                "recording": None}
    if any(kind == "recording" for _s, _b, kind in raw):
        evidence["recording"] = build_amplitude_evidence(cfg, state, problems)
    messages = [(subj, body, evidence.get(kind)) for subj, body, kind in raw]
    for subject, text in notices:
        log("NOTICE: " + text)
        messages.append((subject, "%s\n%s" % (stamp, text), None))
    for subject, body, shot in messages:
        if shot and not os.path.exists(shot):
            shot = None
        if not send:
            log("[would send] %s%s | %s"
                % (subject, " +image" if shot else "", body.replace("\n", " | ")))
            continue
        log_to_session(cfg, "%s | %s" % (subject, body.replace("\n", " | ")),
                       session=state.get("examined_session"))
        ok, detail = notify.send(cfg["notify"], subject, body, attachment=shot)
        # Record what was sent, not just where. Without the subject the log
        # cannot answer "what did it alert about yesterday" without guessing
        # from neighbouring lines.
        log("%s[%s]%s %s" % ("sent: " if ok else "SEND FAILED: ", subject,
                             " +image" if shot else "", detail))
        if not ok:
            state["last_send_error"] = detail
    save_json(STATE_PATH, state)
    return problems
