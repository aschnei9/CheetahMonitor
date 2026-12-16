"""Copying a finished recording to long-term storage.

Runs once a session is over - closed cleanly, or stalled long enough that it
is clearly not coming back. Sessions measured here are 7-16 GB over 68 files
at about 80 MB/s to the share, so a copy takes one to four minutes: slow
enough to need care, fast enough not to need a background process.

Three properties matter more than speed:

  * never overwrite  - an existing destination gets _2, _3, ...
  * resumable        - a file already present at the right size is skipped,
                       so an interrupted copy continues instead of restarting
  * verified         - names and sizes are compared before it is called done,
                       because a silent partial copy of the only record of an
                       experiment is worse than an obvious failure
"""
import os
import shutil
import time

PART_SUFFIX = ".cheetahmon-part"


def unique_destination(dest_root, name):
    """dest_root/name, or name_2, name_3 ... if taken."""
    candidate = os.path.join(dest_root, name)
    if not os.path.exists(candidate):
        return candidate
    n = 2
    while True:
        candidate = os.path.join(dest_root, "%s_%d" % (name, n))
        if not os.path.exists(candidate):
            return candidate
        n += 1


def wanted(rel, channels, include_paths):
    """Should this file, named relative to the session, be archived?

    `channels` None or "all" takes everything. Otherwise only the named
    channels' .ncs files, plus anything under `include_paths`.
    """
    if not channels or channels == "all":
        return True
    head = rel.replace("\\", "/").split("/")[0]
    if head in (include_paths or []):
        return True
    name = os.path.basename(rel)
    stem, ext = os.path.splitext(name)
    if ext.lower() == ".ncs":
        return stem in channels
    return name in (include_paths or [])


def session_files(src, channels=None, include_paths=None):
    """Files to archive, as (path relative to src, size), sorted.

    Walks subdirectories: a Cheetah session contains a ConfigurationLog folder
    holding CheetahLastConfiguration.cfg, which records how the rig was set
    up. A top-level-only copy would silently leave that behind - an archive
    that looks complete but has lost the provenance of the recording.

    The channel filter exists because the long-term archive keeps only the
    channels that later analysis needs, not all 64 the rig can write. Copying
    everything would be five times the size for data nothing reads.
    """
    out = []
    for root, dirs, files in os.walk(src):
        dirs.sort()
        rel_root = os.path.relpath(root, src)
        for name in sorted(files):
            if name.endswith(PART_SUFFIX):
                continue
            rel = name if rel_root == "." else os.path.join(rel_root, name)
            if not wanted(rel, channels, include_paths):
                continue
            try:
                out.append((rel, os.path.getsize(os.path.join(root, name))))
            except OSError:
                continue
    return sorted(out)


def free_gb(path):
    probe = path
    while probe and not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent
    try:
        return shutil.disk_usage(probe).free / 1e9
    except OSError:
        return None


def copy_session(src, dst, log=None, min_free_gb=0,
                 channels=None, include_paths=None):
    """Copy every file from src to dst. Returns a result dict.

    Writes through a .part name and renames on completion, so an interrupted
    copy never leaves a full-size-looking file that the resume logic would
    mistake for finished work.
    """
    def say(msg):
        if log:
            log(msg)

    files = session_files(src, channels, include_paths)
    total_bytes = sum(s for _n, s in files)

    if min_free_gb:
        free = free_gb(dst)
        needed = max(min_free_gb, total_bytes / 1e9 * 1.1)
        if free is not None and free < needed:
            return {"ok": False,
                    "error": ("only %.1f GB free at destination; need %.1f GB "
                              "(session is %.1f GB, min_free_gb is %g)"
                              % (free, needed, total_bytes / 1e9, min_free_gb)),
                    "copied": 0, "skipped": 0, "bytes": 0}

    os.makedirs(dst, exist_ok=True)
    say("archiving %d files (%.1f GB)%s -> %s"
        % (len(files), total_bytes / 1e9,
           "" if not channels or channels == "all" else " [%s]" % ", ".join(channels),
           dst))

    copied = skipped = 0
    bytes_copied = 0
    started = time.time()
    for name, size in files:
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        try:
            if os.path.exists(d) and os.path.getsize(d) == size:
                skipped += 1
                continue
            parent = os.path.dirname(d)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            tmp = d + PART_SUFFIX
            shutil.copyfile(s, tmp)
            os.replace(tmp, d)
            copied += 1
            bytes_copied += size
        except OSError as exc:
            return {"ok": False, "error": "%s: %s" % (name, exc),
                    "copied": copied, "skipped": skipped, "bytes": bytes_copied}

    elapsed = max(0.001, time.time() - started)
    say("archived %d files (%d already present) in %.0f s, %.0f MB/s"
        % (copied, skipped, elapsed, bytes_copied / 1e6 / elapsed))
    return {"ok": True, "copied": copied, "skipped": skipped,
            "bytes": bytes_copied, "seconds": elapsed, "files": len(files)}


def verify(src, dst, channels=None, include_paths=None):
    """Compare names and sizes. Returns (ok, [problems]).

    Applies the same filter as the copy: without it every channel we chose
    not to archive would be reported missing.
    """
    problems = []
    want = dict(session_files(src, channels, include_paths))
    try:
        have = dict(session_files(dst, channels, include_paths))
    except OSError as exc:
        return False, ["cannot read destination: %s" % exc]

    for name, size in sorted(want.items()):
        if name not in have:
            problems.append("missing %s" % name)
        elif have[name] != size:
            problems.append("%s is %d bytes, source is %d" % (name, have[name], size))

    # session_files() deliberately hides .part files, so look for them
    # directly - a leftover one means a copy died midway and the archive is
    # not what it appears to be.
    leftover = []
    for root, _dirs, files in os.walk(dst):
        leftover.extend(os.path.relpath(os.path.join(root, n), dst)
                        for n in files if n.endswith(PART_SUFFIX))
    problems.extend("incomplete %s" % n for n in sorted(leftover))
    return (not problems), problems
