"""Locating the config, the runtime files, and ffmpeg.

Keeping this in one place is what lets the package live anywhere - a clone,
a pip install, a network share - while its config and state stay with the
rig they describe.
"""
import glob
import os
import shutil

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(PACKAGE_DIR)

CONFIG_NAME = "config.json"
SECRETS_NAME = "secrets.json"
STATE_NAME = "state.json"
LOG_NAME = "monitor.log"

ENV_CONFIG = "CHEETAHMON_CONFIG"


def resolve_config(explicit=None):
    """Work out which config.json to use.

    Order: --config, then $CHEETAHMON_CONFIG, then ./config.json, then one
    beside the package. Returns (config_path, runtime_dir); runtime_dir is
    where state, log and secrets live, so a single rig's files stay together
    even if the code is installed elsewhere.
    """
    # An explicitly named config must exist. Falling back to a different one
    # would quietly monitor the wrong rig while looking like it worked.
    for value, label in ((explicit, "--config"), (os.environ.get(ENV_CONFIG), ENV_CONFIG)):
        if not value:
            continue
        p = os.path.abspath(os.path.expanduser(value))
        if os.path.isdir(p):
            p = os.path.join(p, CONFIG_NAME)
        if os.path.isfile(p):
            return p, os.path.dirname(p)
        raise FileNotFoundError("%s points at %s, which does not exist." % (label, p))

    candidates = [os.path.join(os.getcwd(), CONFIG_NAME),
                  os.path.join(REPO_ROOT, CONFIG_NAME)]

    for c in candidates:
        c = os.path.abspath(os.path.expanduser(c))
        if os.path.isdir(c):
            c = os.path.join(c, CONFIG_NAME)
        if os.path.isfile(c):
            return c, os.path.dirname(c)

    # Nothing found: report where we looked rather than a bare "missing file".
    raise FileNotFoundError(
        "No %s found. Looked in:\n  %s\n\n"
        "Copy config.example.json to config.json and edit it, or pass --config PATH."
        % (CONFIG_NAME, "\n  ".join(os.path.abspath(c) for c in candidates)))


def runtime_paths(runtime_dir):
    return {
        "secrets": os.path.join(runtime_dir, SECRETS_NAME),
        "state": os.path.join(runtime_dir, STATE_NAME),
        "log": os.path.join(runtime_dir, LOG_NAME),
    }


def _winget_ffmpeg(name):
    """ffmpeg installed by `winget install Gyan.FFmpeg` is not on PATH."""
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return None
    pattern = os.path.join(base, "Microsoft", "WinGet", "Packages",
                           "*FFmpeg*", "*", "bin", name)
    hits = sorted(glob.glob(pattern))
    return hits[-1] if hits else None


def find_tool(configured, name):
    """Locate ffmpeg/ffprobe: explicit config, then PATH, then winget.

    Returns the path, or None. An empty config value means "find it for me",
    which keeps config.json portable between machines.
    """
    if configured:
        p = os.path.expanduser(configured)
        if os.path.isfile(p):
            return p
        found = shutil.which(p)
        if found:
            return found
        return None          # explicitly set but wrong: don't silently fall back

    exe = name + ".exe" if os.name == "nt" else name
    found = shutil.which(name) or shutil.which(exe)
    if found:
        return found
    if os.name == "nt":
        return _winget_ffmpeg(exe)
    return None
