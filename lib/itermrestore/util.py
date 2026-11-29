"""Shared helpers: paths, subprocess wrapper, logging, atomic JSON IO, locking."""
import contextlib
import fcntl
import json
import logging
import logging.handlers
import os
import subprocess
import sys
import time
from typing import Any, Iterator, List, Optional, Tuple

SUBPROCESS_TIMEOUT = 20  # seconds, applied to every external command

ITERM_BUNDLE_ID = "com.googlecode.iterm2"

# Absolute paths so the LaunchAgents do not depend on PATH.
PS = "/bin/ps"
LSOF = "/usr/sbin/lsof"
SYSCTL = "/usr/sbin/sysctl"
OSASCRIPT = "/usr/bin/osascript"
OPEN = "/usr/bin/open"

# ps/lstart output must not be localized (the user's locale prints e.g. "po 9 nov").
C_ENV = dict(os.environ, LC_ALL="C", LANG="C")

log = logging.getLogger("iterm-restore")


def home() -> str:
    return os.path.expanduser("~")


class Paths:
    """All state file locations, derived from one state directory (overridable for tests)."""

    def __init__(self, state_dir: Optional[str] = None):
        self.state_dir = state_dir or os.environ.get("ITERM_RESTORE_STATE_DIR") or os.path.join(
            home(), ".local", "state", "iterm-restore")
        self.snapshot = os.path.join(self.state_dir, "snapshot.json")
        self.previous = os.path.join(self.state_dir, "previous-session.json")
        self.history_dir = os.path.join(self.state_dir, "history")
        self.codex_cache = os.path.join(self.state_dir, "codex-cache.json")
        self.guard = os.path.join(self.state_dir, "guard.json")
        self.restored = os.path.join(self.state_dir, "restored.json")
        self.health = os.path.join(self.state_dir, "health.json")
        self.lock = os.path.join(self.state_dir, "lock")

    def log_file(self, name: str) -> str:
        return os.path.join(self.state_dir, "%s.log" % name)


def claude_sessions_dir() -> str:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home(), ".claude")
    return os.path.join(base, "sessions")


def codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(home(), ".codex")


def setup_logging(name: str, paths: Paths, verbose: bool = False) -> None:
    """Log to <state>/<name>.log (rotating) and warnings+ to stderr (captured by launchd)."""
    os.makedirs(paths.state_dir, exist_ok=True)
    log.setLevel(logging.DEBUG)
    log.handlers[:] = []
    fh = logging.handlers.RotatingFileHandler(paths.log_file(name), maxBytes=1_000_000, backupCount=2,
                                              encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(process)d] %(levelname)s %(message)s"))
    fh.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(logging.Formatter("%(name)s: %(levelname)s %(message)s"))
    sh.setLevel(logging.DEBUG if verbose else logging.WARNING)
    log.addHandler(sh)


def run(cmd: List[str], timeout: int = SUBPROCESS_TIMEOUT, env: Optional[dict] = None,
        input_text: Optional[str] = None) -> Tuple[int, str, str]:
    """Run a command with a timeout. Never raises; returns (returncode, stdout, stderr)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, env=env, input=input_text)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        log.warning("command timed out after %ss: %s", timeout, cmd[:3])
        return 124, "", "timeout"
    except OSError as e:
        log.warning("command failed to start: %s: %s", cmd[:1], e)
        return 127, "", str(e)


def load_json(path: str) -> Optional[Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("cannot read %s: %s", path, e)
        return None


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_json(path: str, data: Any, mode: Optional[int] = None) -> None:
    """Write JSON via tmp file + flush + fsync + os.replace so readers never see a partial file.
    `mode` (e.g. 0o600) sets the file permissions; the default keeps the umask's."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            if mode is not None:
                os.fchmod(f.fileno(), mode)
            json.dump(data, f, indent=1, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    _fsync_dir(d)


def atomic_move(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.replace(src, dst)
    _fsync_dir(os.path.dirname(dst))


@contextlib.contextmanager
def state_lock(paths: Paths, wait: float = 0.0) -> Iterator[bool]:
    """Process mutex (flock) between snapshot and restore. Yields True if acquired.

    It is held only while a process runs, so there is no stale time-based lock.
    """
    os.makedirs(paths.state_dir, exist_ok=True)
    fd = os.open(paths.lock, os.O_RDWR | os.O_CREAT, 0o644)
    acquired = False
    try:
        deadline = time.time() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.time() >= deadline:
                    break
                time.sleep(0.5)
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)
