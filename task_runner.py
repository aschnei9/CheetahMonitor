"""Entry point for the Scheduled Task.

Runs one check. When run with python.exe (rather than pythonw.exe) a console
appears for a few seconds showing who owns this and why it is running, so
that anyone else on the machine can see at a glance that it is a lab tool
and not something to be alarmed about.

Banner text and dwell time come from the `console_banner` block in
config.json, so neither needs a code change to adjust.
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

from cheetahmon import core, paths  # noqa: E402
from cheetahmon.cli import load_settings  # noqa: E402

DEFAULTS = {
    "enabled": True,
    "title": "CheetahMonitor",
    "owner": "",
    "lines": [],
    "min_seconds": 6,
}


def _set_title(text):
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW(text)
    except Exception:
        pass


def banner(cfg):
    b = dict(DEFAULTS)
    b.update(cfg.get("console_banner") or {})
    if not b.get("enabled"):
        return b

    owner = b.get("owner") or "the lab"
    title = "%s - %s" % (b.get("title", "CheetahMonitor"), owner)
    _set_title(title)

    lines = b.get("lines") or [
        "%s by %s is running." % (b.get("title", "CheetahMonitor"), owner),
        "It checks that the electrophysiology recording and camera are healthy.",
        "It does not record or transmit anything about how you use this computer.",
        "If you are not %s, please let %s know if you are recording on this"
        " computer." % (owner, owner),
    ]
    width = max([len(x) for x in lines] + [len(title)]) + 4
    bar = "=" * width
    print(bar)
    print(title.center(width))
    print(bar)
    for ln in lines:
        print("  " + ln)
    print(bar)
    print()
    sys.stdout.flush()
    return b


def main():
    started = time.time()
    try:
        cfg, _where = load_settings(None)
    except Exception as exc:
        print("CheetahMonitor: cannot load config: %s" % exc)
        time.sleep(8)
        return 2

    b = banner(cfg)

    state = core.load_json(core.STATE_PATH, {})
    rc = 0
    try:
        core.run_once(cfg, state)
    except Exception as exc:
        core.log("CHECK ERROR %s: %s" % (type(exc).__name__, exc))
        rc = 1

    # Hold the window open long enough to actually be read. A fast pass takes
    # well under a second, which would make the banner useless.
    if b.get("enabled"):
        remaining = float(b.get("min_seconds", 6)) - (time.time() - started)
        if remaining > 0:
            time.sleep(remaining)
    return rc


if __name__ == "__main__":
    sys.exit(main())
