"""Restore planning (pure) and execution, plus the `iterm-restore` CLI."""
import argparse
import os
import re
import shlex
import sys
import time
from typing import Any, List, Optional, Set, Tuple

from . import agents, config as config_mod, iterm, procs
from . import snapshot as snap_mod
from .util import Paths, atomic_write_json, claude_sessions_dir, codex_home, load_json, log, setup_logging, \
    state_lock

OLD_BEFORE_BOOT_WARN = 3600  # s
# Pane actions, in the order the summary lists them: (name, label, starts something, only shown if non-zero).
# A tab with an action that starts something is never skipped as "already running".
ACTIONS = (("resume", "resume", True, False), ("picker", "picker", True, False), ("cd", "cd", False, False),
           ("skip-running", "skipped (running)", False, False),
           ("command", "allowlisted commands", True, True))
START_ACTIONS = tuple(a[0] for a in ACTIONS if a[2])
RunKey = Tuple[Any, ...]  # in the `running` set: ("claude", id), ("codex", id) or ("cmd", argv tuple, cwd)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
EXIT_PERMISSION = 6  # read by menubar/main.swift
EXIT_SOURCE_CHANGED = 7


# ---------------------------------------------------------------------------
# Planning (pure, unit-tested)
# ---------------------------------------------------------------------------

def shell_line(cwd: Optional[str], argv: Optional[List[str]]) -> str:
    """`cd -- <cwd> && <cmd>` with POSIX quoting (zsh compatible)."""
    parts = []
    if cwd:
        parts.append("cd -- %s" % shlex.quote(cwd))
    if argv:
        parts.append(" ".join(shlex.quote(a) for a in argv))
    return " && ".join(parts)


def command_key(argv: List[str], cwd: Optional[str]) -> RunKey:
    """Identity of an allowlisted program in the `running` set: same argv and same cwd."""
    return "cmd", tuple(argv), cwd


def safe_argv(argv) -> bool:
    """A saved argv that may be typed into a shell: non-empty list of strings, no control characters
    (AppleScript quoting would drop a newline and change the command instead of failing)."""
    return (isinstance(argv, list) and bool(argv) and bool(argv[0])
            and all(isinstance(a, str) and not _CTRL_RE.search(a) for a in argv))


def plan_command(pane: dict, res: dict, running: Set[RunKey], allow: Optional[config_mod.Config]) -> None:
    """Non-agent pane whose saved foreground program is on the user's allowlist: restart it.
    The allowlist is checked here, at restore time, so editing the snapshot cannot run anything else."""
    argv = allow.allowed_argv(pane.get("fg_argv")) if allow is not None else None
    if not argv:
        return  # not allowlisted (any more), or a shell: the login shell itself is never "restarted"
    cwd = pane.get("fg_cwd") or pane.get("cwd")
    if not safe_argv(argv):
        res["note"] = "allowlisted command has unprintable characters, not restarted"
    elif not cwd:
        res["note"] = "allowlisted command has no saved directory, not restarted"
    elif command_key(argv, cwd) in running:
        res.update(kind="command", cwd=cwd, action="skip-running", note="already running")
    else:
        res.update(kind="command", cwd=cwd, action="command", argv=list(argv),
                   note="restarts the program that was running")


def plan_pane(pane: dict, running: Set[RunKey], seen: Set[RunKey],
              allow: Optional[config_mod.Config] = None) -> dict:
    """Decide what to do for one saved pane.

    actions: resume | picker | cd | skip-running | command

    Agent panes always win. `command` only applies to other panes, when `allow` (the config) lists
    the saved foreground program. Unlike agent IDs, commands are not de-duplicated inside a snapshot
    (two `ssh host` panes are legitimate); they are skipped when the same argv already runs in the
    same directory.
    """
    kind = pane.get("kind")
    cwd = pane.get("cwd")
    sid = pane.get("id")
    res = {"kind": kind, "cwd": cwd, "id": sid, "action": "cd", "argv": None, "note": "",
           "profile": pane.get("profile") or ""}
    if kind == "claude":
        if sid and ("claude", sid) in running:
            res.update(action="skip-running", note="already running")
        elif sid and ("claude", sid) in seen:
            res.update(action="cd", note="duplicate ID in snapshot, cd only")
        elif sid:
            seen.add(("claude", sid))
            res.update(action="resume", argv=agents.claude_restore_argv(pane.get("argv"), sid))
        else:
            res.update(action="picker", argv=agents.claude_restore_argv(pane.get("argv"), None),
                       note="missing ID, opening the picker")
    elif kind == "codex":
        low = pane.get("confidence") not in ("high", "medium")
        if sid and not low and ("codex", sid) in running:
            res.update(action="skip-running", note="already running")
        elif sid and not low and ("codex", sid) in seen:
            res.update(action="cd", note="duplicate ID in snapshot, cd only")
        elif sid and not low:
            seen.add(("codex", sid))
            res.update(action="resume", argv=agents.codex_restore_argv(pane.get("argv"), sid))
        else:
            res.update(action="picker", argv=agents.codex_restore_argv(pane.get("argv"), None),
                       note="low ID confidence (%s), opening the picker" % (sid or "none"))
    else:
        plan_command(pane, res, running, allow)
    res["line"] = shell_line(res["cwd"], res["argv"]) if res["action"] != "skip-running" else ""
    return res


def build_plan(snap: dict, running: Set[RunKey],
               allow: Optional[config_mod.Config] = None) -> List[dict]:
    """Restore plan in creation order: windows back-to-front (front window is created last).

    A tab/window whose agents are all still running (and that has nothing to resume) is skipped,
    because it most likely still exists - that keeps a repeated restore free of duplicates.
    """
    seen = set()  # type: Set[RunKey]
    windows = list(snap.get("windows", []))
    planned = []
    # Plan in z-order (front first) so the frontmost occurrence of a duplicate id gets resumed,
    # then reverse for creation.
    for zi, w in enumerate(windows):
        tabs = []
        for ti, t in enumerate(w.get("tabs", [])):
            panes = [plan_pane(p, running, seen, allow) for p in t.get("panes", [])]
            acts = {p["action"] for p in panes}
            skip = "skip-running" in acts and not acts & set(START_ACTIONS)
            tabs.append({"index": ti, "title": t.get("title") if t.get("custom_title") else None,
                         "panes": panes, "skip": skip})
        acts = {p["action"] for t in tabs for p in t["panes"]}
        wskip = (not tabs) or ("skip-running" in acts and not acts & set(START_ACTIONS))
        live_tabs = [t for t in tabs if not t["skip"]]
        if not live_tabs:
            wskip = True
        cur = w.get("current_tab")
        new_cur = None
        if cur is not None:
            for ni, t in enumerate(live_tabs):
                if t["index"] == cur:
                    new_cur = ni
        planned.append({"z": zi, "bounds": w.get("bounds"), "current_tab": new_cur, "tabs": tabs,
                        "skip": wskip})
    planned.reverse()
    return planned


def plan_counts(plan: List[dict]) -> dict:
    c = dict.fromkeys(("windows", "tabs") + tuple(a[0] for a in ACTIONS), 0)
    for w in plan:
        if not w["skip"]:
            c["windows"] += 1
        for t in w["tabs"]:
            if not w["skip"] and not t["skip"]:
                c["tabs"] += 1
            for p in t["panes"]:
                key = p["action"] if not (w["skip"] or t["skip"]) or p["action"] == "skip-running" else None
                if key:
                    c[key] += 1
    return c


def plan_summary(c: dict) -> str:
    """The `Total:` line. Counts of optional actions (allowlisted commands) only show up when non-zero."""
    parts = ["windows %d" % c["windows"], "tabs %d" % c["tabs"]]
    parts += ["%s %d" % (label, c[name]) for name, label, _, optional in ACTIONS if c[name] or not optional]
    return "Total: " + ", ".join(parts)


# ---------------------------------------------------------------------------
# Source selection / conditions
# ---------------------------------------------------------------------------

def select_source(paths: Paths, cur_instance: Optional[dict]) -> Tuple[Optional[str], Optional[dict]]:
    """previous-session.json, unless snapshot.json is from an older iTerm instance and was not
    rotated yet (e.g. right after reboot, before the snapshot agent ran)."""
    cur = snap_mod.normalize(load_json(paths.snapshot))
    if snap_mod.should_rotate(cur, cur_instance):
        return paths.snapshot, cur
    prev = snap_mod.normalize(load_json(paths.previous))
    if prev:
        return paths.previous, prev
    return None, None


def count_plannable_commands(src: Optional[dict], allow: Optional[config_mod.Config] = None) -> int:
    """Saved programs that would really plan as a `command` with the current config (the allowlist is
    checked again at restore time, so an entry removed since the snapshot does not count)."""
    return sum(1 for p in snap_mod.iter_panes(src)
               if snap_mod.is_command_pane(p) and plan_pane(p, set(), set(), allow)["action"] == "command")


def count_plannable(src: Optional[dict], allow: Optional[config_mod.Config] = None) -> int:
    """What a restore would start (used by `--auto` and the menu): agent panes plus plannable commands.
    The stored-only count used by rotation and the guard is `snapshot.count_stored_restorable`."""
    return snap_mod.count_agents(src) + count_plannable_commands(src, allow)


def auto_decision(src: Optional[dict], boot: Optional[float], restored_key: Optional[str],
                  allow: Optional[config_mod.Config] = None) -> Tuple[bool, str]:
    """Automatic restore at login only after a reboot, and only once per snapshot."""
    if not src:
        return False, "no snapshot"
    if count_plannable(src, allow) == 0:
        return False, ("snapshot has no agents and no commands allowed by the config"
                       if snap_mod.count_commands(src) else "snapshot has no agents")
    if boot is None:
        return False, "unknown boot time"
    if (src.get("saved_at") or 0) >= boot:
        return False, "snapshot is newer than boot (no reboot) - use `iterm-restore` manually"
    if restored_key == snap_mod.snapshot_key(src):
        return False, "this snapshot was already restored"
    return True, "reboot since snapshot"


def running_ids(ps_rows: List[procs.Proc], paths: Paths, write_cache: bool,
                allow: Optional[config_mod.Config] = None) -> Set[RunKey]:
    by_pid = {p.pid: p for p in ps_rows}
    ids = {("claude", i) for i in agents.running_claude_ids(claude_sessions_dir(), by_pid)}
    cache = load_json(paths.codex_cache) or {}
    resolver = agents.CodexResolver(codex_home(), cache)
    claimed = set()  # type: Set[str]
    try:
        for p, argv in agents.find_codex_procs(ps_rows, lambda pr: procs.proc_argv(pr.pid, pr.command)):
            res = resolver.resolve(p, argv, procs.cwd_of(p.pid), claimed)
            if res.get("id"):
                claimed.add(res["id"])
                ids.add(("codex", res["id"]))
    finally:
        resolver.close()
    if write_cache:
        try:
            atomic_write_json(paths.codex_cache, resolver.cache)
        except OSError:
            pass
    if allow is not None and allow.restore_commands:
        ids |= running_commands(ps_rows, allow)
    return ids


def running_commands(ps_rows: List[procs.Proc], allow: config_mod.Config) -> Set[RunKey]:
    """Allowlisted programs already running on any tty, keyed by (argv, cwd)."""
    out = set()  # type: Set[RunKey]
    for p in ps_rows:
        if not p.tty or p.tty in ("??", "-"):
            continue
        argv = allow.allowed_argv(procs.proc_argv(p.pid, p.command))
        if argv:
            out.add(command_key(argv, procs.cwd_of(p.pid)))
    return out


# ---------------------------------------------------------------------------
# Output / execution
# ---------------------------------------------------------------------------

def fmt_time(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "?"


def print_plan(plan: List[dict], out=sys.stdout, show_scripts: bool = False, pane_delay: float = 1.0) -> None:
    n = 0
    for w in plan:
        n += 1
        state = ("SKIP (already running)" if any(p["action"] == "skip-running" for t in w["tabs"] for p in t["panes"])
                 else "SKIP (empty)") if w["skip"] else "open"
        print("Window %d (z-order %d, %s) bounds=%s" % (n, w["z"] + 1, state, w["bounds"]), file=out)
        for t in w["tabs"]:
            tstate = " [skip]" if (t["skip"] and not w["skip"]) else ""
            title = (" \"%s\"" % t["title"]) if t["title"] else ""
            print("  Tab %d%s%s" % (t["index"] + 1, title, tstate), file=out)
            for pi, p in enumerate(t["panes"]):
                label = "pane" if pi == 0 else "split"
                missing = p["cwd"] and not os.path.isdir(p["cwd"])
                note = p["note"] + (" (directory does not exist!)" if missing else "")
                if p["action"] == "command":
                    note = "ALLOWLISTED COMMAND (restore_commands in the config): " + note
                print("    %-5s %-7s %-13s %s%s" % (label, p["kind"], p["action"], p["line"] or "-",
                                                   ("   # " + note) if note else ""), file=out)
        if show_scripts and not w["skip"]:
            for s in window_scripts(w, "<WINDOW_ID>", pane_delay):
                print("    --- AppleScript ---\n" + "\n".join("    " + l for l in s.splitlines()), file=out)


def window_scripts(w: dict, window_id: str, pane_delay: float) -> List[str]:
    """AppleScripts for one planned window (used for --verbose dry-run display)."""
    out = []
    live = [t for t in w["tabs"] if not t["skip"]]
    for i, t in enumerate(live):
        cmds = [p["line"] for p in t["panes"] if p["action"] != "skip-running"]
        profile = next((p.get("profile", "") for p in t["panes"]), "")
        if i == 0:
            out.append(iterm.script_new_window(profile, w["bounds"], cmds, t["title"], pane_delay))
        else:
            wid = window_id if window_id.isdigit() else "0"
            out.append(iterm.script_new_tab(wid, profile, cmds, t["title"], pane_delay))
    return out


def execute(plan: List[dict], tab_delay: float, pane_delay: float) -> Tuple[int, int]:
    """Open windows/tabs in iTerm. Returns (tabs_opened, errors)."""
    opened = errors = 0
    for w in plan:
        if w["skip"]:
            continue
        live = [t for t in w["tabs"] if not t["skip"]]
        wid = None
        for i, t in enumerate(live):
            cmds = [p["line"] for p in t["panes"] if p["action"] != "skip-running"]
            profile = t["panes"][0]["profile"] if t["panes"] else ""
            try:
                if wid is None:
                    wid = iterm.osascript(iterm.script_new_window(profile, w["bounds"], cmds, t["title"],
                                                                  pane_delay), timeout=20).strip()
                    if not wid.isdigit():
                        raise iterm.AppleScriptError("unexpected window id %r" % wid)
                else:
                    iterm.osascript(iterm.script_new_tab(wid, profile, cmds, t["title"], pane_delay), timeout=20)
                opened += 1
                log.info("opened tab: %s", " | ".join(cmds))
            except iterm.AppleScriptError as e:
                errors += 1
                log.error("failed to open tab (%s): %s", " | ".join(cmds), e)
                if e.code == -1743:
                    raise
                if wid is None:
                    break
            time.sleep(tab_delay)  # do not start many agents at once
        if wid is not None:
            try:
                iterm.osascript(iterm.script_finalize(wid, w["current_tab"], w["bounds"]))
            except iterm.AppleScriptError as e:
                log.warning("finalize window %s failed: %s", wid, e)
    return opened, errors


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_list(paths: Paths) -> int:
    files = [paths.snapshot, paths.previous]
    if os.path.isdir(paths.history_dir):
        files += [os.path.join(paths.history_dir, n) for n in sorted(os.listdir(paths.history_dir), reverse=True)
                  if n.endswith(".json")]
    print("Saved snapshots (%s):" % paths.state_dir)
    for f in files:
        s = snap_mod.normalize(load_json(f))
        if not s:
            continue
        tabs = sum(len(w.get("tabs", [])) for w in s["windows"])
        inst = s.get("iterm") or {}
        print("  %-60s %s  windows=%d tabs=%d %s  iTerm pid=%s" % (
            os.path.relpath(f, paths.state_dir), fmt_time(s.get("saved_at")), len(s["windows"]), tabs,
            snap_mod.counts_text(s, "{name}={n}", " "), inst.get("pid", "?")))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="iterm-restore",
                                 description="Restore iTerm2 windows/tabs and Claude Code / Codex sessions.")
    ap.add_argument("--dry-run", action="store_true", help="only print the plan, open nothing")
    ap.add_argument("--list", action="store_true", help="list saved snapshots")
    ap.add_argument("--from", dest="source", metavar="FILE", help="restore from a specific file")
    ap.add_argument("--yes", "-y", action="store_true", help="skip confirmation")
    ap.add_argument("--auto", action="store_true", help="LaunchAgent mode: restore only after a reboot, once")
    ap.add_argument("--tab-delay", type=float, default=1.5, help="pause between tabs in seconds (default 1.5)")
    ap.add_argument("--pane-delay", type=float, default=1.0, help="pause between splits in seconds (default 1.0)")
    ap.add_argument("--startup-delay", type=float, default=None,
                    help="pause before restoring in --auto mode (default 5 s)")
    ap.add_argument("--ignore-running", action="store_true",
                    help="with --dry-run only: show the plan as if nothing were running (e.g. after a reboot)")
    ap.add_argument("--verbose", "-v", action="store_true", help="details (with --dry-run, also the AppleScript)")
    ap.add_argument("--expect-key", metavar="KEY", help="refuse to restore unless the source is this snapshot")
    ap.add_argument("--status-json", action="store_true", help="print the status used by the menu bar app")
    ap.add_argument("--turn-off", action="store_true", help="stop saving and restoring, also after a restart")
    ap.add_argument("--turn-on", action="store_true", help="start saving and restoring again")
    args = ap.parse_args(argv)
    if args.ignore_running and not args.dry_run:
        ap.error("--ignore-running is only allowed with --dry-run")

    paths = Paths()
    setup_logging("restore", paths, args.verbose)
    if args.status_json or args.turn_on or args.turn_off:
        from . import service  # imported here because service builds on this module
        return service.main(paths, args.turn_on, args.turn_off)
    if args.list:
        return cmd_list(paths)
    # Loaded only now: the menu bar polls --status-json, and a broken config must not warn every time.
    allow = config_mod.load()

    ps_rows = procs.ps_table()
    cur = procs.find_iterm(ps_rows)
    boot = procs.boot_time()

    if args.source:
        src_path, src = args.source, snap_mod.normalize(load_json(args.source))
        if not src:
            print("File %s is not a valid snapshot." % args.source, file=sys.stderr)
            return 2
    else:
        src_path, src = select_source(paths, cur)
    if not src:
        print("No snapshot found to restore (%s)." % paths.state_dir)
        log.info("no snapshot to restore")
        return 0

    if args.expect_key and snap_mod.snapshot_key(src) != args.expect_key:
        print("The saved sessions changed. Open the menu and try again.", file=sys.stderr)
        log.info("restore refused: %s is no longer the confirmed snapshot", src_path)
        return EXIT_SOURCE_CHANGED

    if args.auto:
        ok, reason = auto_decision(src, boot, (load_json(paths.restored) or {}).get("key"), allow)
        log.info("auto restore from %s: %s (%s)", src_path, ok, reason)
        if not ok:
            return 0

    saved = src.get("saved_at")
    print("Source: %s (saved %s, %s)" % (src_path, fmt_time(saved), snap_mod.counts_text(src, "{name}: {n}")))
    if saved and boot and saved < boot - OLD_BEFORE_BOOT_WARN:
        msg = ("Warning: snapshot is %.1f h older than the last boot (%s) and may be stale."
               % ((boot - saved) / 3600.0, fmt_time(boot)))
        print(msg)
        log.info(msg)
    if src.get("legacy"):
        print("Note: snapshot is in the old format (no argv, bounds, or tab titles).")

    if allow.restore_commands:
        print("Config: %s (%d allowlisted commands)" % (config_mod.config_path(), len(allow.restore_commands)))
    running = set() if args.ignore_running else running_ids(ps_rows, paths, write_cache=not args.dry_run,
                                                            allow=allow)
    plan = build_plan(src, running, allow)
    c = plan_counts(plan)
    print_plan(plan, show_scripts=args.verbose and args.dry_run, pane_delay=args.pane_delay)
    print(plan_summary(c))

    if args.dry_run:
        print("--dry-run: nothing was opened.")
        return 0
    if c["tabs"] == 0:
        print("Nothing to restore.")
        return 0
    if not args.yes and not args.auto:
        if not sys.stdin.isatty():
            print("--yes is required without a terminal.", file=sys.stderr)
            return 2
        ans = input("Continue? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("Cancelled.")
            return 1

    with state_lock(paths, wait=30) as got:
        if not got:
            log.warning("could not get state lock in 30 s, continuing anyway")
        if args.auto:
            time.sleep(5.0 if args.startup_delay is None else args.startup_delay)
        try:
            if not iterm.wait_for_iterm(launch=True, max_wait=30):
                print("iTerm did not respond within 30 s.", file=sys.stderr)
                log.error("iTerm did not answer within 30 s")
                return 3
            # Re-check running ids right before opening anything (idempotency).
            running = running_ids(procs.ps_table(), paths, write_cache=True, allow=allow)
            plan = build_plan(src, running, allow)
            opened, errors = execute(plan, args.tab_delay, args.pane_delay)
        except iterm.AppleScriptError as e:
            if e.code == -1743:
                print(iterm.AUTOMATION_HELP, file=sys.stderr)
            else:
                print("AppleScript error: %s" % e, file=sys.stderr)
            log.error("restore aborted: %s", e)
            return EXIT_PERMISSION if e.code == -1743 else 4
        atomic_write_json(paths.restored, {"key": snap_mod.snapshot_key(src), "source": src_path,
                                           "at": time.time(), "tabs": opened, "errors": errors})
    print("Done: %d tabs opened, %d errors." % (opened, errors))
    log.info("restore done: %d tabs, %d errors", opened, errors)
    if errors:
        print("%d tabs could not be opened. Details: %s" % (errors, paths.log_file("restore")), file=sys.stderr)
    return 0 if errors == 0 else 5
