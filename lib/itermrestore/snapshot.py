"""Build, protect, rotate and persist snapshots of the iTerm layout."""
import json
import os
import socket
import time
from typing import Callable, Dict, List, Optional, Set

from . import agents, config as config_mod, iterm, procs
from .util import Paths, atomic_move, atomic_write_json, claude_sessions_dir, codex_home, load_json, log, run, \
    OSASCRIPT

SNAPSHOT_VERSION = 2
STICKY_WINDOW = 120  # s: keep an agent id if the same pane showed it this recently but now shows a shell
EMPTY_GRACE = 600  # s: an agent snapshot is only replaced by an agent-less one after this long (same iTerm)
HISTORY_KEEP = 10
PRIVATE = 0o600  # snapshots can hold argv of allowlisted programs, so only the user may read them
AGENT_KINDS = ("claude", "codex")


# ---------------------------------------------------------------------------
# Snapshot model helpers (pure)
# ---------------------------------------------------------------------------

def normalize(data: Optional[dict]) -> Optional[dict]:
    """Accept both the v2 format and the original v1 format ({"windows": [[[pane]]]})."""
    if not isinstance(data, dict) or not isinstance(data.get("windows"), list):
        return None
    if data.get("version") == SNAPSHOT_VERSION:
        return data
    windows = []
    for w in data["windows"]:
        tabs = []
        for tab in (w if isinstance(w, list) else []):
            panes = [dict(p) for p in (tab if isinstance(tab, list) else []) if isinstance(p, dict)]
            tabs.append({"title": "", "custom_title": False, "panes": panes})
        windows.append({"bounds": None, "current_tab": None, "tabs": tabs})
    return {"version": SNAPSHOT_VERSION, "saved_at": data.get("saved_at"), "iterm": None,
            "windows": windows, "legacy": True}


def iter_panes(snap: Optional[dict]):
    if not snap:
        return
    for w in snap.get("windows", []):
        for t in w.get("tabs", []):
            for p in t.get("panes", []):
                yield p


def count_agents(snap: Optional[dict]) -> int:
    return sum(1 for p in iter_panes(snap) if p.get("kind") in AGENT_KINDS)


def is_command_pane(pane: dict) -> bool:
    """A non-agent pane whose foreground program was allowlisted when the snapshot was taken
    (`fg_argv` is only ever stored for those)."""
    return pane.get("kind") not in AGENT_KINDS and bool(pane.get("fg_argv"))


def count_commands(snap: Optional[dict]) -> int:
    return sum(1 for p in iter_panes(snap) if is_command_pane(p))


def count_stored_restorable(snap: Optional[dict]) -> int:
    """Panes worth keeping, as stored: agent sessions plus panes with a saved allowlisted program.
    Used by rotation and the guard. It does not look at the config; what a restore would really
    start is `restore.count_plannable`."""
    return count_agents(snap) + count_commands(snap)


def counts_text(snap: Optional[dict], item: str = "{n} {name}", sep: str = ", ") -> str:
    """Agents, plus commands only when there are any, so output without a config stays as before.
    Default "3 agents" / "3 agents, 1 commands"; `item` and `sep` give the other spellings
    ("agents=3 commands=1", "3-agents,1-commands", ...)."""
    parts = [item.format(n=count_agents(snap), name="agents")]
    commands = count_commands(snap)
    if commands:
        parts.append(item.format(n=commands, name="commands"))
    return sep.join(parts)


def same_instance(snap: Optional[dict], cur: Optional[dict]) -> bool:
    """Is the snapshot from the currently running iTerm instance?"""
    if not snap or not cur:
        return False
    inst = snap.get("iterm")
    if inst and inst.get("pid") is not None:
        return inst.get("pid") == cur.get("pid") and inst.get("lstart") == cur.get("lstart")
    # Legacy snapshot without instance info: same instance if written after iTerm started.
    saved, started = snap.get("saved_at"), cur.get("started_at")
    return saved is not None and started is not None and saved >= started


def snapshot_key(snap: dict) -> str:
    inst = snap.get("iterm") or {}
    return "%s|%s|%s" % (snap.get("saved_at"), inst.get("pid"), inst.get("lstart"))


def signature(snap: Optional[dict]) -> str:
    """Content signature without timestamps, used to de-duplicate history entries."""
    if not snap:
        return ""
    out = []
    for w in snap.get("windows", []):
        # fg_argv only when present, so signatures stay as before without a config
        out.append([[(p.get("kind"), p.get("id"), p.get("cwd")) + ((p["fg_argv"],) if p.get("fg_argv") else ())
                     for p in t.get("panes", [])]
                    for t in w.get("tabs", [])])
    return json.dumps(out, sort_keys=True)


def apply_sticky(new: dict, old: Optional[dict], now: float, window: float = STICKY_WINDOW,
                 allow: Optional[config_mod.Config] = None) -> int:
    """If a pane (same iTerm session unique id) had an agent id, or a restartable program (`fg_argv`),
    <= window seconds ago and now shows a plain shell, keep the old entry: the pane was not closed,
    the program is probably restarting or being killed during shutdown. Returns the number of panes kept.
    A saved program is only kept while `allow` (the current config) still allows it."""
    if not old:
        return 0
    prev = {}
    for p in iter_panes(old):
        sid = p.get("iterm_session_id")
        if sid and ((p.get("kind") in AGENT_KINDS and p.get("id"))
                    or (is_command_pane(p) and allow is not None and allow.allowed_argv(p["fg_argv"]))):
            prev[sid] = p
    kept = 0
    for w in new.get("windows", []):
        for t in w.get("tabs", []):
            for i, p in enumerate(t.get("panes", [])):
                if p.get("kind") != "shell":
                    continue
                o = prev.get(p.get("iterm_session_id"))
                if not o:
                    continue
                if is_command_pane(p):
                    continue  # the pane runs an allowlisted program now, which is newer than the old entry
                last_seen = o.get("seen_at") or old.get("saved_at") or 0
                if now - last_seen <= window:
                    q = dict(o)
                    q["sticky"] = True
                    q["tty"] = p.get("tty")
                    t["panes"][i] = q
                    kept += 1
    return kept


def guard_decision(new: dict, old: Optional[dict], is_same_instance: bool, guard: dict, now: float,
                   grace: float = EMPTY_GRACE):
    """Decide whether `new` may overwrite `old`. Returns (write: bool, new_guard_state: dict, reason)."""
    if old is None or not is_same_instance:
        return True, {}, "new-instance" if old is not None else "first"
    if count_stored_restorable(new) == 0 and count_stored_restorable(old) > 0:
        since = guard.get("empty_since") or now
        if now - since >= grace:
            return True, {}, "empty-confirmed"
        return False, {"empty_since": since}, "empty-held"
    return True, {}, "normal"


def should_rotate(old: Optional[dict], cur_instance: Optional[dict]) -> bool:
    return old is not None and not same_instance(old, cur_instance) and count_stored_restorable(old) > 0


def history_add(paths: Paths, snap: dict, prefix: str, now: float, keep: int = HISTORY_KEEP) -> Optional[str]:
    """Keep a ring of the last `keep` distinct snapshots per prefix ("snapshot"/"previous")."""
    os.makedirs(paths.history_dir, exist_ok=True)
    names = sorted(n for n in os.listdir(paths.history_dir) if n.startswith(prefix + "-") and n.endswith(".json"))
    if names and prefix == "snapshot":
        last = normalize(load_json(os.path.join(paths.history_dir, names[-1])))
        if signature(last) == signature(snap):
            return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    path = os.path.join(paths.history_dir, "%s-%s.json" % (prefix, stamp))
    n = 1
    while os.path.exists(path):
        path = os.path.join(paths.history_dir, "%s-%s-%d.json" % (prefix, stamp, n))
        n += 1
    atomic_write_json(path, snap, PRIVATE)
    names = sorted(n for n in os.listdir(paths.history_dir) if n.startswith(prefix + "-") and n.endswith(".json"))
    for old in names[:-keep] if len(names) > keep else []:
        try:
            os.unlink(os.path.join(paths.history_dir, old))
        except OSError:
            pass
    return path


# ---------------------------------------------------------------------------
# Live capture
# ---------------------------------------------------------------------------

def describe_pane(session: dict, tty_procs: List[procs.Proc], sessions_dir: str,
                  resolver: agents.CodexResolver, claimed: Set[str],
                  argv_of: Callable[[procs.Proc], List[str]],
                  cwd_of: Callable[[int], Optional[str]], now: float,
                  allow: Optional[config_mod.Config] = None) -> dict:
    """Classify one pane: claude / codex / shell, with cwd, id and the original argv.
    `allow` (the user's config) decides whether another foreground program's argv is recorded."""
    pane = {"kind": "shell", "cwd": None, "tty": session.get("tty"),
            "iterm_session_id": session.get("unique_id"), "profile": session.get("profile") or "",
            "seen_at": now}
    fg = [p for p in tty_procs if p.foreground]
    ordered = fg + [p for p in tty_procs if not p.foreground]
    # Claude: any process on the tty with a matching interactive session file (foreground first).
    for p in ordered:
        data = agents.read_claude_session(sessions_dir, p)
        if data:
            pane.update(kind="claude", id=data.get("sessionId"), cwd=data.get("cwd") or cwd_of(p.pid),
                        name=data.get("name"), argv=argv_of(p), pid=p.pid, proc_start=p.lstart,
                        confidence="high", id_source="claude-session-file")
            return pane
    # Codex TUI, preferring the native binary over a node wrapper.
    codex = []
    for p in ordered:
        if "codex" not in p.command:
            continue
        argv = argv_of(p)
        parsed = agents.parse_codex_argv(argv)
        if parsed and parsed["tui"]:
            codex.append((0 if procs.basename(argv[0]) == "codex" else 1, p, argv))
    if codex:
        codex.sort(key=lambda x: x[0])
        best = None
        for _, p, argv in codex:
            cwd = cwd_of(p.pid)
            res = resolver.resolve(p, argv, cwd, claimed)
            cand = (p, argv, cwd, res)
            if best is None or (res.get("id") and not best[3].get("id")):
                best = cand
            if res.get("id") and res.get("confidence") != "low":
                best = cand
                break
        p, argv, cwd, res = best
        if res.get("id"):
            claimed.add(res["id"])
        pane.update(kind="codex", id=res.get("id"), cwd=cwd, argv=argv, pid=p.pid, proc_start=p.lstart,
                    confidence=res.get("confidence"), id_source=res.get("id_source"))
        return pane
    # Plain shell / other program: remember the cwd of the foreground process.
    if fg:
        leader = fg[-1]
        pane["cwd"] = cwd_of(leader.pid) or (cwd_of(fg[0].pid) if len(fg) > 1 else None)
        if not procs.is_shell(leader.command.split(" ")[0]):
            pane["fg_command"] = leader.command[:200]
        # Full argv and cwd of the first foreground process the user allowlisted (for `npm run dev`
        # that is npm, not the node child it spawned). Nothing else is recorded: argv can hold
        # secrets, and the extra lookup costs an lsof.
        if allow is not None and allow.restore_commands:
            for p in fg:
                argv = allow.allowed_argv(argv_of(p))
                if argv:
                    pane["fg_argv"] = argv
                    pane["fg_cwd"] = cwd_of(p.pid)
                    break
    elif tty_procs:
        pane["cwd"] = cwd_of(tty_procs[-1].pid)
    return pane


def capture(paths: Paths, now: float, ps_rows: Optional[List[procs.Proc]] = None,
            windows: Optional[list] = None, write_cache: bool = True,
            allow: Optional[config_mod.Config] = None) -> Optional[dict]:
    """Capture the live state. Returns None when iTerm is not running.
    Raises iterm.AppleScriptError on AppleScript failures (caller must not write anything)."""
    ps_rows = ps_rows if ps_rows is not None else procs.ps_table()
    cur = procs.find_iterm(ps_rows)
    if cur is None:
        return None
    if windows is None:
        windows = iterm.query_windows()
    if windows is None:
        return None
    ttys = procs.by_tty(ps_rows)
    sessions_dir = claude_sessions_dir()
    cache = load_json(paths.codex_cache) or {}
    resolver = agents.CodexResolver(codex_home(), cache)
    claimed = set()  # type: Set[str]
    argv_cache = {}  # type: Dict[int, List[str]]
    cwd_cache = {}  # type: Dict[int, Optional[str]]

    def argv_of(p):
        if p.pid not in argv_cache:
            argv_cache[p.pid] = procs.proc_argv(p.pid, p.command)
        return argv_cache[p.pid]

    def cwd_of(pid):
        if pid not in cwd_cache:
            cwd_cache[pid] = procs.cwd_of(pid)
        return cwd_cache[pid]

    out_windows = []
    try:
        for w in windows:
            if w.get("hotkey") or not w.get("tabs"):
                continue  # hotkey window is managed by iTerm itself; tab-less windows are not terminals
            tabs = []
            for t in w["tabs"]:
                panes = []
                for s in t["sessions"]:
                    tty = (s.get("tty") or "").replace("/dev/", "")
                    panes.append(describe_pane(s, ttys.get(tty, []), sessions_dir, resolver, claimed,
                                               argv_of, cwd_of, now, allow))
                tabs.append({"title": t.get("title", ""), "custom_title": bool(t.get("custom_title")),
                             "panes": panes})
            out_windows.append({"window_id": w.get("window_id"), "bounds": w.get("bounds"),
                                "current_tab": w.get("current_tab"), "tabs": tabs})
    finally:
        resolver.close()
    if write_cache:
        live_keys = {"%d:%s" % (p.pid, p.lstart) for p in ps_rows}
        try:
            atomic_write_json(paths.codex_cache, agents.prune_codex_cache(resolver.cache, live_keys))
        except OSError as e:
            log.warning("cannot write codex cache: %s", e)
    return {"version": SNAPSHOT_VERSION, "saved_at": now, "host": socket.gethostname(),
            "iterm": cur, "boot_time": procs.boot_time(), "windows": out_windows}


def notify(title: str, message: str) -> None:
    script = 'display notification %s with title %s' % (iterm.as_quote(message), iterm.as_quote(title))
    rc, _, err = run([OSASCRIPT, "-e", script])
    if rc != 0:
        log.warning("notification failed: %s", err.strip())


def restored_key(paths: Paths) -> Optional[str]:
    data = load_json(paths.restored) or {}
    return data.get("key")


def persist(paths: Paths, new: dict, now: float, allow: Optional[config_mod.Config] = None) -> str:
    """Apply sticky/guard/rotation rules and write snapshot.json. Returns a short status string."""
    old = normalize(load_json(paths.snapshot))
    cur = new.get("iterm")
    status = []
    if should_rotate(old, cur):
        atomic_move(paths.snapshot, paths.previous)
        try:
            os.chmod(paths.previous, PRIVATE)
        except OSError:
            pass
        history_add(paths, old, "previous", now)
        status.append("rotated")
        log.info("new iTerm instance (pid %s): previous snapshot (%s) -> previous-session.json",
                 (cur or {}).get("pid"), counts_text(old))
        boot = new.get("boot_time")
        no_reboot = boot is not None and (old.get("saved_at") or 0) >= boot
        if no_reboot and restored_key(paths) != snapshot_key(old):
            notify("iTerm restore", "Restore previous sessions? (%s) Run: iterm-restore"
                   % counts_text(old))
            status.append("notified")
        old = None
    is_same = same_instance(old, cur)
    if old is not None and is_same:
        kept = apply_sticky(new, old, now, allow=allow)
        if kept:
            status.append("sticky=%d" % kept)
    guard = load_json(paths.guard) or {}
    write, new_guard, reason = guard_decision(new, old, is_same, guard, now)
    if new_guard != guard:
        atomic_write_json(paths.guard, new_guard)
    if not write:
        log.warning("not overwriting snapshot with %s by one without %s (%s)", counts_text(old),
                    "agents or commands" if count_commands(old) else "agents", reason)
        status.append("held")
        return ",".join(status)
    atomic_write_json(paths.snapshot, new, PRIVATE)
    history_add(paths, new, "snapshot", now)
    status.append("written:" + counts_text(new, "{n}-{name}", ","))
    return ",".join(status)
