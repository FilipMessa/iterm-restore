"""On/off control of the LaunchAgents and the status shown by the menu bar app."""
import json
import os
import re
import sys
import time
from typing import Callable, List, Optional, Tuple

from . import config as config_mod, procs, restore
from . import snapshot as snap_mod
from .util import Paths, atomic_write_json, load_json, run

LAUNCHCTL = "/bin/launchctl"
SYSCTL = "/usr/sbin/sysctl"
LABEL_PREFIX = "local.iterm-restore"
SERVICE_KINDS = ("snapshot", "restore")
STALE_AFTER = 300  # s without a successful snapshot run while iTerm is open (agent interval is 60 s)
AUTOMATION_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation"
ELLIPSIS = "…"
DOT = " · "

Runner = Callable[[List[str]], Tuple[int, str, str]]


def _domain() -> str:
    return "gui/%d" % os.getuid()


def _label(kind: str) -> str:
    return "%s.%s" % (LABEL_PREFIX, kind)


# ---------------------------------------------------------------------------
# On / off
# ---------------------------------------------------------------------------

def is_disabled(print_disabled_output: str, label: str) -> bool:
    """Parse `launchctl print-disabled`; lines look like `"label" => disabled` (older: `=> true`)."""
    m = re.search(r'"%s"\s*=>\s*(\S+)' % re.escape(label), print_disabled_output)
    return bool(m) and m.group(1) in ("disabled", "true")


def is_enabled(runner: Runner = run) -> bool:
    rc, out, _ = runner([LAUNCHCTL, "print-disabled", _domain()])
    return rc != 0 or not is_disabled(out, _label("snapshot"))


def set_enabled(on: bool, agents_dir: str, runner: Runner = run) -> List[str]:
    """Turn the service on or off, persistently across restarts. Returns error messages.

    Off needs both steps: `bootout` alone stops the agents only until the next login.
    On loads only the snapshot agent. The restore agent has RunAtLoad and would reopen old
    sessions right away, so it is left enabled and launchd loads it at the next login.
    """
    errors = []
    domain = _domain()
    for kind in SERVICE_KINDS:
        target = "%s/%s" % (domain, _label(kind))
        rc, _, err = runner([LAUNCHCTL, "enable" if on else "disable", target])
        if rc != 0:
            errors.append("%s: %s" % (target, err.strip()))
        if not on:
            runner([LAUNCHCTL, "bootout", target])  # non-zero just means it was not loaded
    if on:
        target = "%s/%s" % (domain, _label("snapshot"))
        if runner([LAUNCHCTL, "print", target])[0] != 0:
            plist = os.path.join(agents_dir, _label("snapshot") + ".plist")
            rc, _, err = runner([LAUNCHCTL, "bootstrap", domain, plist])
            if rc != 0:
                errors.append("%s: %s" % (plist, err.strip()))
    return errors


# ---------------------------------------------------------------------------
# Status view model (pure, unit-tested)
# ---------------------------------------------------------------------------

def plural(n: int, noun: str) -> str:
    return "%d %s%s" % (n, noun, "" if n == 1 else "s")


def ago(seconds: float) -> str:
    """Coarse on purpose: a menu that counts seconds looks busy and is out of date when read."""
    if seconds < 120:
        return "just now"
    if seconds < 3600:
        return "%d min ago" % (seconds // 60)
    if seconds < 86400:
        return "%d h ago" % (seconds // 3600)
    return "%d d ago" % (seconds // 86400)


def restore_view(src: Optional[dict], src_path: Optional[str], counts: Optional[dict]) -> dict:
    sessions = sum(counts.get(name, 0) for name in restore.START_ACTIONS) if counts else 0
    if not src or not counts or counts["tabs"] == 0 or sessions == 0:
        return {"title": "No Sessions to Restore", "enabled": False}
    return {
        "title": "Restore %s%s" % (plural(sessions, "Session"), ELLIPSIS),
        "enabled": True,
        "message": "Restore %s?" % plural(sessions, "session"),
        "informative": "Opens %s with %s in iTerm. Saved %s." % (
            plural(counts["windows"], "window"), plural(counts["tabs"], "tab"),
            time.strftime("%b %-d at %H:%M", time.localtime(src.get("saved_at") or 0))),
        "busy_title": "Restoring" + ELLIPSIS,
        "source": src_path,
        "key": snap_mod.snapshot_key(src),
    }


def view_model(enabled: bool, health: Optional[dict], iterm_running: bool, snap: Optional[dict],
               restore_info: dict, wake: Optional[float], now: float, log_path: str,
               sessions: Optional[int] = None) -> dict:
    """Everything the menu shows. Off wins over problems, because off means nothing is expected to run.
    `sessions` is what the saved snapshot would restore (`restore.count_plannable`); default: its agents."""
    health = health or {}
    last_good = health.get("ok_at") or health.get("error_since")
    automation_fix = {"title": "Open Automation Settings" + ELLIPSIS, "url": AUTOMATION_SETTINGS_URL}
    state, fix = "on", None
    if not enabled:
        state = "off"
        headline = "iTerm Restore Is Off"
        detail = "Not saving, and no automatic restore"
    elif health.get("error_code") == -1743:
        state = "attention"
        headline = "iTerm Restore Needs Permission"
        detail = "Allow it to control iTerm to keep saving"
        fix = automation_fix
    elif iterm_running and last_good and now - max(last_good, wake or 0) > STALE_AFTER:
        state = "attention"
        headline = "Saving Has Stopped"
        detail = "Last check %s. See the log for details" % ago(now - last_good)
    else:
        headline = "iTerm Restore Is On"
        saved_at = snap.get("saved_at") if snap else None
        if not saved_at:
            detail = "Waiting for the first save"
        elif iterm_running:
            n = snap_mod.count_agents(snap) if sessions is None else sessions
            detail = "Saved %s%s%s in %s" % (ago(now - saved_at), DOT, plural(n, "session"),
                                             plural(len(snap.get("windows", [])), "window"))
        else:
            detail = "iTerm is closed%sSaved %s" % (DOT, ago(now - saved_at))
    return {
        "state": state,
        "headline": headline,
        "detail": detail,
        "toggle_title": "Turn Off" if enabled else "Turn On",
        "toggle_busy_title": ("Turning Off" if enabled else "Turning On") + ELLIPSIS,
        "toggle_command": "--turn-off" if enabled else "--turn-on",
        "restore": restore_info,
        "fix": fix,
        "automation_fix": automation_fix,
        "log_path": log_path,
    }


# ---------------------------------------------------------------------------
# Live status
# ---------------------------------------------------------------------------

def wake_time(runner: Runner = run) -> Optional[float]:
    """Last wake from sleep. Agents do not run during sleep, so that gap is not a failure."""
    rc, out, _ = runner([SYSCTL, "-n", "kern.waketime"])
    m = re.search(r"sec\s*=\s*(\d+)", out) if rc == 0 else None
    return float(m.group(1)) if m else None


def status(paths: Paths, now: float) -> dict:
    rows = procs.ps_table()
    cur = procs.find_iterm(rows)
    src_path, src = restore.select_source(paths, cur)
    allow = config_mod.load(warn=False)  # polled often: a broken config is reported by iterm-restore itself
    counts = None
    if src:
        # Scanning processes for running commands is only worth it if the snapshot has any to restart.
        scan = allow if restore.count_plannable_commands(src, allow) else None
        counts = restore.plan_counts(restore.build_plan(
            src, restore.running_ids(rows, paths, write_cache=False, allow=scan), scan))
    wake = max(filter(None, (wake_time(), procs.boot_time())), default=None)
    snap = snap_mod.normalize(load_json(paths.snapshot))
    return view_model(is_enabled(), load_json(paths.health), cur is not None, snap,
                      restore_view(src, src_path, counts), wake, now, paths.log_file("snapshot"),
                      restore.count_plannable(snap, allow))


def prepare_turn_on(paths: Paths, cur_instance: Optional[dict], now: float) -> None:
    """Start clean when turning on.

    Sessions from before the service was off must not reopen on their own at the next login, so
    the current restore source counts as handled. It stays available to a manual restore.
    Agents did not run while off, so the gap must not read as a failure either.
    """
    src_path, src = restore.select_source(paths, cur_instance)
    if src:
        atomic_write_json(paths.restored, {"key": snap_mod.snapshot_key(src), "source": src_path, "at": now,
                                           "tabs": 0, "errors": 0, "turned_on": True})
    atomic_write_json(paths.health, {"ok_at": now})


def main(paths: Paths, turn_on: bool, turn_off: bool) -> int:
    if turn_on or turn_off:
        if turn_on and not is_enabled():
            prepare_turn_on(paths, procs.find_iterm(procs.ps_table()), time.time())
        agents_dir = os.path.expanduser("~/Library/LaunchAgents")
        errors = set_enabled(turn_on, agents_dir)
        for e in errors:
            print(e, file=sys.stderr)
        return 1 if errors else 0
    json.dump(status(paths, time.time()), sys.stdout)
    print()
    return 0
