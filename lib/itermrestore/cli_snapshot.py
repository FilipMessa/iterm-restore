"""`iterm-snapshot` entry point."""
import argparse
import json
import sys
import time
from typing import List, Optional

from . import config, iterm, snapshot
from .util import Paths, atomic_write_json, load_json, log, setup_logging, state_lock


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="iterm-snapshot", description="Save the iTerm2 layout and running sessions.")
    ap.add_argument("--print", action="store_true", help="only print the captured state, save nothing")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args(argv)

    paths = Paths()
    setup_logging("snapshot", paths, args.verbose)
    now = time.time()
    # warn=False: this runs every minute, and `iterm-restore` reports a broken config itself
    allow = config.load(warn=False)
    with state_lock(paths, wait=0) as got:
        if not got and not args.print:
            log.info("state locked (restore in progress), skipping this run")
            return 0
        try:
            new = snapshot.capture(paths, now, write_cache=not args.print, allow=allow)
        except iterm.AppleScriptError as e:
            # Never overwrite a good snapshot after an AppleScript failure (e.g. -1743 not authorized).
            log.error("AppleScript failed (code %s), snapshot not written: %s", e.code, e)
            if not args.print:
                health = load_json(paths.health) or {}
                atomic_write_json(paths.health, dict(health, error_code=e.code,
                                                     error_since=health.get("error_since") or now))
            if e.code == -1743:
                print(iterm.AUTOMATION_HELP, file=sys.stderr)
            return 1
        if new is None:
            log.debug("iTerm not running, nothing to do")
            if not args.print:
                atomic_write_json(paths.health, {"ok_at": now})
            if args.print:
                print("iTerm is not running.")
            return 0
        if args.print:
            json.dump(new, sys.stdout, indent=1, ensure_ascii=False)
            print()
            return 0
        status = snapshot.persist(paths, new, now, allow)
        atomic_write_json(paths.health, {"ok_at": now})
        log.info("snapshot: %d windows, %s", len(new["windows"]), status)
    return 0
