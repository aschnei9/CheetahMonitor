"""Command line for the Cheetah recording watchdog."""
import argparse
import datetime as dt
import os
import sys
import time

from . import camera, core, notify, paths
from .version import __version__

COMMANDS = ("run", "once", "status", "test", "check", "reset")


def load_settings(explicit_config):
    """Resolve the config, merge secrets, locate ffmpeg. Returns (cfg, paths)."""
    config_path, runtime_dir = paths.resolve_config(explicit_config)
    core.configure(runtime_dir)

    cfg = core.load_json(config_path, None)
    if cfg is None:
        raise ValueError("%s is not valid JSON" % config_path)

    # Credentials live in their own file so config.json stays safe to copy,
    # share or commit. Anything non-empty there overrides "notify".
    secrets = core.load_json(core.SECRETS_PATH, {})
    if secrets:
        ncfg = cfg.setdefault("notify", {})
        for k, v in secrets.items():
            if k.startswith("_"):
                continue              # inline documentation, not a setting
            if v not in ("", None, []):
                ncfg[k] = v

    # An empty ffmpeg/ffprobe in config means "find it", which keeps the
    # config portable between machines.
    cam = cfg.get("camera") or {}
    if cam.get("enabled"):
        for tool in ("ffmpeg", "ffprobe"):
            cam[tool] = paths.find_tool(cam.get(tool), tool)

    return cfg, {"config": config_path, "runtime": runtime_dir}


def cmd_check(cfg, where):
    """Validate the install without sending anything or touching state."""
    ok = True
    print("config      : %s" % where["config"])
    print("runtime dir : %s" % where["runtime"])
    print("state       : %s" % core.STATE_PATH)
    print("log         : %s" % core.LOG_PATH)
    print()

    root = cfg.get("data_root")
    if root and os.path.isdir(root):
        sessions = [d for d in os.listdir(root)
                    if os.path.isdir(os.path.join(root, d))]
        print("ephys root  : %s  (%d session folders)" % (root, len(sessions)))
    else:
        print("ephys root  : %s  ** NOT FOUND **" % root)
        ok = False

    cam = cfg.get("camera") or {}
    if not cam.get("enabled"):
        print("camera      : disabled")
    else:
        croot = cam.get("root")
        if croot and os.path.isdir(croot):
            print("camera root : %s" % croot)
            # Report the folder it would actually watch, not the parent -
            # the parent holds one folder per animal and no video of its own.
            resolved, note = camera.resolve_dir(croot, cam.get("subdir", "auto"))
            n = len([f for f in os.listdir(resolved)
                     if f.lower().endswith(".h264")]) if os.path.isdir(resolved) else 0
            label = "watching" if cam.get("subdir", "auto") == "auto" else "subdir"
            print("%-12s: %s  (%d .h264 files)" % (label, os.path.basename(resolved), n))
            if note:
                print("              %s" % note)
            if n == 0:
                print("              ** no video found there **")
                ok = False
        else:
            print("camera root : %s  ** NOT REACHABLE **" % croot)
            ok = False
        for tool in ("ffmpeg", "ffprobe"):
            p = cam.get(tool)
            if p:
                print("%-12s: %s" % (tool, p))
            else:
                print("%-12s: ** NOT FOUND ** (install it, or set camera.%s "
                      "in config.json)" % (tool, tool))
                ok = False

    print()
    ncfg = cfg.get("notify") or {}
    push = ncfg.get("pushover") or {}
    if push.get("enabled"):
        keys = [u for u in (push.get("user_keys") or []) if u]
        print("pushover    : %d recipient(s), priority %s"
              % (len(keys), push.get("priority", 1)))
        if not keys or not push.get("token"):
            print("              ** token or user_keys missing **")
            ok = False
    else:
        print("pushover    : off")

    to, bad = notify.build_recipients(ncfg)
    if ncfg.get("smtp_host"):
        print("smtp        : %s as %s" % (ncfg["smtp_host"], ncfg.get("smtp_user", "?")))
        for a in to:
            print("  -> %s" % a)
    else:
        print("smtp        : off")
    for b in bad:
        print("  !! %s" % b)
    if not to and not push.get("enabled"):
        print("  ** no delivery channel configured - alerts would go nowhere **")
        ok = False

    print()
    print("OK" if ok else "PROBLEMS FOUND (see ** markers above)")
    return 0 if ok else 1


def cmd_test(cfg):
    ncfg = cfg.get("notify", {})
    push = ncfg.get("pushover") or {}
    print("Channels configured:")
    if push.get("enabled"):
        keys = [u for u in (push.get("user_keys") or []) if u]
        print("   pushover: %d recipient(s), priority %s"
              % (len(keys), push.get("priority", 1)))
    else:
        print("   pushover: off")
    to, bad = notify.build_recipients(ncfg)
    if ncfg.get("smtp_host"):
        for a in to:
            print("   email   ->", a)
    else:
        print("   email   : off")
    for b in bad:
        print("   !! ignored:", b)
    if not to and not push.get("enabled"):
        print("Nothing to send to. Fill in secrets.json.")
        return 1
    ok, detail = notify.send(
        ncfg, "CheetahMon test",
        "CheetahMon test message - %s" % dt.datetime.now().strftime("%H:%M:%S"))
    print(("OK: " if ok else "FAILED: ") + detail)
    return 0 if ok else 1


def cmd_reset(state, what):
    if what in ("all", "baselines"):
        state["sessions"] = {}
    if what in ("all", "camera"):
        state.pop("camera", None)
    state.pop("active_alerts", None)
    core.save_json(core.STATE_PATH, state)
    core.log("reset: %s" % what)
    print("Cleared %s. They rebuild on the next check." % what)
    return 0


def build_parser():
    ap = argparse.ArgumentParser(
        prog="cheetah-monitor",
        description="Watchdog for Neuralynx Cheetah recordings and the bucket camera.",
        epilog="Run 'cheetah-monitor check' first to confirm paths and alert routes.")
    ap.add_argument("command", nargs="?", default="run", choices=COMMANDS,
                    help="run: loop forever (default). once: a single pass. "
                         "status: read and print, send nothing. test: send a test "
                         "alert. check: validate config and exit. reset: clear "
                         "stored baselines.")
    ap.add_argument("--config", metavar="PATH",
                    help="config.json to use (default: ./config.json, or beside "
                         "the package; $%s also honoured)" % paths.ENV_CONFIG)
    ap.add_argument("--what", default="all", choices=("all", "baselines", "camera"),
                    help="for 'reset': which references to clear (default: all)")
    ap.add_argument("--interval", type=float, metavar="MIN",
                    help="override check_interval_minutes for 'run'")
    ap.add_argument("--version", action="version", version="cheetah-monitor " + __version__)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)

    try:
        cfg, where = load_settings(args.config)
    except (FileNotFoundError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.command == "check":
        return cmd_check(cfg, where)
    if args.command == "test":
        return cmd_test(cfg)

    state = core.load_json(core.STATE_PATH, {})

    if args.command == "reset":
        return cmd_reset(state, args.what)
    if args.command == "status":
        core.run_once(cfg, state, send=False, quiet=False)
        return 0
    if args.command == "once":
        core.run_once(cfg, state)
        return 0

    interval = (args.interval or cfg.get("check_interval_minutes", 5)) * 60
    core.log("watchdog started (v%s); checking every %g min"
             % (__version__, interval / 60.0))
    while True:
        try:
            core.run_once(cfg, state)
        except KeyboardInterrupt:
            core.log("stopped by user")
            return 0
        except Exception as exc:
            core.log("CHECK ERROR %s: %s" % (type(exc).__name__, exc))
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            core.log("stopped by user")
            return 0
