"""Claude Code / Codex detection, session-ID resolution and argv rewriting."""
import calendar
import json
import os
import re
import sqlite3
import time
import urllib.parse
from typing import Dict, List, Optional, Set, Tuple

from .procs import LSTART_FMT, Proc, basename
from .util import log

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
START_TOLERANCE = 2.0  # seconds between Claude's recorded procStart and ps lstart
CODEX_CREATED_WINDOW = 10  # seconds between process start and threads.created_at


def is_uuid(s: Optional[str]) -> bool:
    return bool(s) and bool(UUID_RE.match(s))


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

def _parse_proc_start(value: str) -> List[float]:
    """Claude writes procStart like ps lstart (observed in UTC). Return candidate epochs (UTC, local)."""
    value = " ".join(str(value).split())
    for fmt in (LSTART_FMT, "%Y-%m-%dT%H:%M:%S"):
        try:
            st = time.strptime(value[:19] if "T" in value else value, fmt)
        except ValueError:
            continue
        return [float(calendar.timegm(st)), time.mktime(st)]
    return []


def claude_start_matches(data: dict, proc_started_at: Optional[float]) -> bool:
    """Verify the session file belongs to this process instance (guards against PID reuse)."""
    if proc_started_at is None:
        return False
    cands = _parse_proc_start(data["procStart"]) if data.get("procStart") else []
    if cands:
        return any(abs(c - proc_started_at) <= START_TOLERANCE for c in cands)
    started = data.get("startedAt")
    if isinstance(started, (int, float)):
        return started / 1000.0 >= proc_started_at - START_TOLERANCE
    return False


def read_claude_session(sessions_dir: str, proc: Proc) -> Optional[dict]:
    """Return the interactive Claude session for this PID, or None.

    Detection is by ~/.claude/sessions/<pid>.json (not by binary name). Background/daemon
    sessions (kind != "interactive") are ignored.
    """
    path = os.path.join(sessions_dir, "%d.json" % proc.pid)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.debug("bad claude session file %s: %s", path, e)
        return None
    if not isinstance(data, dict) or data.get("kind") != "interactive":
        return None
    try:
        if int(data.get("pid", proc.pid)) != proc.pid:
            return None
    except (TypeError, ValueError):
        return None
    if not claude_start_matches(data, proc.started_at):
        log.debug("claude session %s: procStart mismatch (pid reuse?)", path)
        return None
    return data


def running_claude_ids(sessions_dir: str, procs_by_pid: Dict[int, Proc]) -> Set[str]:
    ids = set()
    try:
        names = os.listdir(sessions_dir)
    except OSError:
        return ids
    for name in names:
        m = re.match(r"^(\d+)\.json$", name)
        if not m:
            continue
        proc = procs_by_pid.get(int(m.group(1)))
        if proc is None:
            continue
        data = read_claude_session(sessions_dir, proc)
        if data and data.get("sessionId"):
            ids.add(data["sessionId"])
    return ids


# Claude CLI options. Only session options are removed; everything else is preserved.
CLAUDE_DROP_FLAG = {"--continue", "-c", "--fork-session"}
CLAUDE_DROP_VALUE = {"--session-id"}
CLAUDE_DROP_OPTIONAL_VALUE = {"--resume", "-r", "--from-pr"}
CLAUDE_VALUE = {
    "--model", "--permission-mode", "--settings", "--setting-sources", "--append-system-prompt",
    "--system-prompt", "--append-system-prompt-file", "--system-prompt-file", "--agent", "--agents",
    "--fallback-model", "--output-format", "--input-format", "--max-turns", "--max-budget-usd",
    "--json-schema", "--permission-prompt-tool", "--name", "-n", "--effort", "--worktree", "-w",
}
CLAUDE_VARIADIC = {
    "--add-dir", "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools",
    "--mcp-config", "--tools", "--betas", "--plugin-dir", "--file",
}
CLAUDE_BOOL = {
    "--verbose", "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--ide",
    "--strict-mcp-config", "--chrome", "--no-chrome", "--include-partial-messages",
    "--replay-user-messages", "--disable-slash-commands", "--bare", "--debug", "-d",
}
CLAUDE_ALL_DROP = CLAUDE_DROP_FLAG | CLAUDE_DROP_VALUE | CLAUDE_DROP_OPTIONAL_VALUE


def strip_claude_args(args: List[str]) -> List[str]:
    """Remove session arguments (and a positional prompt) from Claude argv[1:]."""
    out = []  # type: List[str]
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        nxt = args[i + 1] if i + 1 < n else None
        if tok == "--":
            break  # everything after is a positional prompt
        if tok.startswith("--") and "=" in tok:
            if tok.split("=", 1)[0] not in CLAUDE_ALL_DROP:
                out.append(tok)
            i += 1
            continue
        if tok in CLAUDE_DROP_FLAG:
            i += 1
        elif tok in CLAUDE_DROP_VALUE:
            i += 2
        elif tok in CLAUDE_DROP_OPTIONAL_VALUE:
            i += 2 if (nxt is not None and not nxt.startswith("-")) else 1
        elif tok in CLAUDE_VALUE:
            out.append(tok)
            if nxt is not None:
                out.append(nxt)
            i += 2
        elif tok in CLAUDE_VARIADIC:
            out.append(tok)
            i += 1
            while i < n and not args[i].startswith("-"):
                out.append(args[i])
                i += 1
        elif tok in CLAUDE_BOOL:
            out.append(tok)
            i += 1
        elif tok.startswith("-") and len(tok) > 1:
            # Unknown option: keep it, and assume a following non-option token is its value.
            out.append(tok)
            i += 1
            if nxt is not None and not nxt.startswith("-"):
                out.append(nxt)
                i += 1
        else:
            i += 1  # positional prompt: never replay it
    return out


def claude_restore_argv(saved_argv: Optional[List[str]], session_id: Optional[str]) -> List[str]:
    """Build `claude <original flags> --resume [<id>]`. No id -> interactive picker."""
    args = strip_claude_args(list(saved_argv[1:])) if saved_argv else []
    cmd = ["claude"] + args + ["--resume"]
    if session_id:
        cmd.append(session_id)
    return cmd


# ---------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------

CODEX_VALUE = {
    "-c", "--config", "-m", "--model", "-p", "--profile", "-s", "--sandbox", "-a",
    "--ask-for-approval", "-C", "--cd", "--add-dir", "--enable", "--disable", "--local-provider",
    "--remote", "--remote-auth-token-env", "-i", "--image",
}
CODEX_BOOL = {"--full-auto", "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--oss", "--search",
              "--no-alt-screen"}
CODEX_DROP_FLAG = {"--last", "--all", "--include-non-interactive"}
CODEX_TUI_SUBCOMMANDS = {"resume", "fork"}
CODEX_OTHER_SUBCOMMANDS = {
    "exec", "e", "review", "login", "logout", "mcp", "mcp-server", "app-server", "exec-server", "app",
    "completion", "sandbox", "debug", "apply", "a", "cloud", "features", "help", "proto", "generate-ts",
    "responses-api-proxy", "stdio-to-uds",
}


def codex_argv_start(argv: List[str]) -> Optional[int]:
    """Index of the first Codex argument, or None if this is not a codex process."""
    if not argv:
        return None
    b0 = basename(argv[0])
    if b0 == "codex":
        return 1
    if b0.startswith("node") and len(argv) > 1 and basename(argv[1]) in ("codex", "codex.js"):
        return 2
    return None


def parse_codex_argv(argv: List[str]) -> Optional[dict]:
    """Parse codex argv. Returns None if not codex, else
    {tui: bool, subcommand, session_arg, options: [kept tokens]}.

    Note Codex `-c key=value` is a config override (kept), unlike Claude's `-c` (continue).
    """
    start = codex_argv_start(argv)
    if start is None:
        return None
    args = argv[start:]
    options = []  # type: List[str]
    sub = None
    session_arg = None
    positional_seen = 0
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        nxt = args[i + 1] if i + 1 < n else None
        if tok == "--":
            break
        if tok.startswith("--") and "=" in tok:
            if tok.split("=", 1)[0] not in CODEX_DROP_FLAG:
                options.append(tok)
            i += 1
            continue
        if tok in CODEX_DROP_FLAG:
            i += 1
        elif tok in CODEX_VALUE:
            options.append(tok)
            if nxt is not None:
                options.append(nxt)
            i += 2
        elif tok in CODEX_BOOL:
            options.append(tok)
            i += 1
        elif tok.startswith("-") and len(tok) > 1:
            options.append(tok)
            i += 1
        else:
            if positional_seen == 0:
                if tok in CODEX_TUI_SUBCOMMANDS:
                    sub = tok
                elif tok in CODEX_OTHER_SUBCOMMANDS:
                    return {"tui": False, "subcommand": tok, "session_arg": None, "options": options}
                # otherwise: an initial prompt, dropped
            elif positional_seen == 1 and sub is not None:
                session_arg = tok
            positional_seen += 1
            i += 1
    return {"tui": True, "subcommand": sub, "session_arg": session_arg, "options": options}


def codex_restore_argv(saved_argv: Optional[List[str]], thread_id: Optional[str]) -> List[str]:
    """Build `codex <original options> resume [<id>]`. No id -> interactive picker."""
    parsed = parse_codex_argv(saved_argv) if saved_argv else None
    opts = parsed["options"] if parsed else []
    cmd = ["codex"] + opts + ["resume"]
    if thread_id:
        cmd.append(thread_id)
    return cmd


def ro_connect(path: str) -> Optional[sqlite3.Connection]:
    """Open a SQLite DB strictly read-only. Falls back to immutable=1 if plain ro cannot open."""
    if not os.path.exists(path):
        return None
    q = urllib.parse.quote(path)
    for uri in ("file:%s?mode=ro" % q, "file:%s?mode=ro&immutable=1" % q):
        try:
            db = sqlite3.connect(uri, uri=True, timeout=5)
            db.execute("select 1 from sqlite_master limit 1").fetchall()
            return db
        except sqlite3.Error as e:
            log.debug("sqlite open %s failed: %s", uri, e)
    log.warning("cannot open %s read-only", path)
    return None


class CodexResolver:
    """Resolve the Codex thread id of a running TUI process.

    Order: (a) argv `codex resume <uuid>`; (b) logs_2.sqlite by process pid;
    (c) threads.created_at within +-10 s of process start in the same cwd;
    (d) most recently updated thread in cwd -> confidence "low" (restore opens the picker).
    Results are cached per (pid, lstart).
    """

    def __init__(self, codex_dir: str, cache: Optional[dict] = None):
        self.codex_dir = codex_dir
        self.cache = cache if cache is not None else {}
        self._state = None  # type: Optional[sqlite3.Connection]
        self._logs = None  # type: Optional[sqlite3.Connection]
        self._opened = False

    def _open(self) -> None:
        if not self._opened:
            self._opened = True
            self._state = ro_connect(os.path.join(self.codex_dir, "state_5.sqlite"))
            self._logs = ro_connect(os.path.join(self.codex_dir, "logs_2.sqlite"))

    def close(self) -> None:
        for db in (self._state, self._logs):
            if db is not None:
                db.close()

    def _query(self, db: Optional[sqlite3.Connection], sql: str, params: tuple) -> list:
        if db is None:
            return []
        try:
            return db.execute(sql, params).fetchall()
        except sqlite3.Error as e:
            log.warning("codex sqlite query failed: %s", e)
            return []

    def from_logs(self, pid: int, started_at: Optional[float]) -> Optional[str]:
        self._open()
        sql = ("select thread_id from logs where process_uuid like ? and thread_id is not null "
               "and thread_id != ''")
        params = ("pid:%d:%%" % pid,)  # type: tuple
        if started_at is not None:  # guard against an older process that had the same pid
            sql += " and ts >= ?"
            params += (int(started_at) - 5,)
        sql += " order by ts desc, ts_nanos desc limit 1"
        rows = self._query(self._logs, sql, params)
        return rows[0][0] if rows else None

    _THREAD_FILTER = ("originator = 'codex-tui' and (source is null or source not like '{\"subagent%') "
                      "and archived = 0 and cwd = ?")

    def from_created_at(self, cwd: str, started_at: float, claimed: Set[str]) -> Optional[str]:
        self._open()
        rows = self._query(self._state,
                           "select id from threads where " + self._THREAD_FILTER +
                           " and abs(created_at - ?) <= ? order by abs(created_at - ?) asc",
                           (cwd, started_at, CODEX_CREATED_WINDOW, started_at))
        for (tid,) in rows:
            if tid not in claimed:
                return tid
        return None

    def latest_in_cwd(self, cwd: str, started_at: Optional[float], claimed: Set[str]) -> Optional[str]:
        self._open()
        base = "select id from threads where " + self._THREAD_FILTER
        queries = []
        if started_at is not None:
            queries.append((base + " and updated_at >= ? order by updated_at desc", (cwd, started_at - 10)))
        queries.append((base + " order by updated_at desc limit 50", (cwd,)))
        for sql, params in queries:
            for (tid,) in self._query(self._state, sql, params):
                if tid not in claimed:
                    return tid
        return None

    def resolve(self, proc: Proc, argv: List[str], cwd: Optional[str], claimed: Set[str]) -> dict:
        """Return {"id", "confidence", "id_source"}; id may be None."""
        parsed = parse_codex_argv(argv) or {}
        if parsed.get("subcommand") == "resume" and is_uuid(parsed.get("session_arg")):
            return {"id": parsed["session_arg"], "confidence": "high", "id_source": "argv"}
        key = "%d:%s" % (proc.pid, proc.lstart)
        cached = self.cache.get(key)
        if cached and cached.get("id") and cached["id"] not in claimed:
            if cached.get("id_source") == "logs":
                # The TUI can switch threads (/new); logs reflect that, so re-check cheaply.
                tid = self.from_logs(proc.pid, proc.started_at)
                if tid and tid != cached["id"]:
                    cached = {"id": tid, "confidence": "high", "id_source": "logs"}
                    self.cache[key] = cached
            return dict(cached)
        result = {"id": None, "confidence": None, "id_source": None}  # type: dict
        tid = self.from_logs(proc.pid, proc.started_at)
        if tid:
            result = {"id": tid, "confidence": "high", "id_source": "logs"}
        elif cwd and proc.started_at is not None:
            tid = self.from_created_at(cwd, proc.started_at, claimed)
            if tid:
                result = {"id": tid, "confidence": "medium", "id_source": "created_at"}
        if not result["id"] and cwd:
            tid = self.latest_in_cwd(cwd, proc.started_at, claimed)
            if tid:
                result = {"id": tid, "confidence": "low", "id_source": "latest_in_cwd"}
        if result["id"] and result["confidence"] != "low":
            self.cache[key] = dict(result, cached_at=time.time())
        return result


def prune_codex_cache(cache: dict, live_keys: Set[str]) -> dict:
    return {k: v for k, v in cache.items() if k in live_keys}


def find_codex_procs(procs: List[Proc], argv_of) -> List[Tuple[Proc, List[str]]]:
    """All interactive Codex TUI processes (any tty). argv_of(proc) -> argv list."""
    out = []
    for p in procs:
        if not p.tty or p.tty in ("??", "-"):
            continue
        if "codex" not in p.command:
            continue
        argv = argv_of(p)
        parsed = parse_codex_argv(argv)
        if parsed and parsed["tui"]:
            out.append((p, argv))
    return out
