"""Process inspection: ps table, exact argv, start times, cwd, boot time, iTerm instance."""
import ctypes
import ctypes.util
import os
import re
import struct
import time
from typing import Dict, List, Optional

from .util import C_ENV, LSOF, PS, SYSCTL, log, run

LSTART_FMT = "%a %b %d %H:%M:%S %Y"
ITERM_EXE_RE = re.compile(r"/iTerm\.app/Contents/MacOS/iTerm2(\s|$)")


class Proc:
    __slots__ = ("pid", "stat", "tty", "lstart", "command")

    def __init__(self, pid: int, stat: str, tty: str, lstart: str, command: str):
        self.pid = pid
        self.stat = stat
        self.tty = tty
        self.lstart = lstart
        self.command = command

    @property
    def foreground(self) -> bool:
        return "+" in self.stat

    @property
    def started_at(self) -> Optional[float]:
        return lstart_to_epoch(self.lstart)

    def __repr__(self) -> str:
        return "Proc(%d %s %s %r)" % (self.pid, self.stat, self.tty, self.command[:40])


def lstart_to_epoch(s: str) -> Optional[float]:
    """Parse a C-locale `ps -o lstart` value (local time) to epoch seconds."""
    try:
        return time.mktime(time.strptime(" ".join(s.split()), LSTART_FMT))
    except (ValueError, OverflowError):
        return None


def parse_ps_table(text: str) -> List[Proc]:
    """Parse `ps -ax -o pid=,stat=,tty=,lstart=,command=` output (C locale).

    lstart is always 5 whitespace-separated fields, e.g. "Wed Nov  4 08:38:18 2026".
    """
    procs = []
    for line in text.splitlines():
        parts = line.split(None, 8)
        if len(parts) < 8:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        lstart = " ".join(parts[3:8])
        command = parts[8] if len(parts) > 8 else ""
        procs.append(Proc(pid, parts[1], parts[2], lstart, command))
    return procs


def ps_table() -> List[Proc]:
    rc, out, err = run([PS, "-ax", "-o", "pid=,stat=,tty=,lstart=,command="], env=C_ENV)
    if rc != 0:
        log.warning("ps failed rc=%s: %s", rc, err.strip())
        return []
    return parse_ps_table(out)


def by_tty(procs: List[Proc]) -> Dict[str, List[Proc]]:
    out = {}  # type: Dict[str, List[Proc]]
    for p in procs:
        if p.tty and p.tty not in ("??", "-"):
            out.setdefault(p.tty, []).append(p)
    return out


def proc_lstart(pid: int) -> Optional[str]:
    rc, out, _ = run([PS, "-o", "lstart=", "-p", str(pid)], env=C_ENV)
    s = " ".join(out.split())
    return s if rc == 0 and s else None


# --- exact argv via sysctl(KERN_PROCARGS2); ps joins argv with spaces and loses quoting ---

_CTL_KERN = 1
_KERN_PROCARGS2 = 49
_libc = None


def _get_libc():
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    return _libc


def parse_procargs2(raw: bytes) -> Optional[List[str]]:
    """Decode the KERN_PROCARGS2 buffer: int argc, exec path, NUL padding, argv[0..argc)."""
    if len(raw) < 4:
        return None
    argc = struct.unpack("i", raw[:4])[0]
    rest = raw[4:]
    try:
        i = rest.index(b"\0")
    except ValueError:
        return None
    rest = rest[i:].lstrip(b"\0")
    parts = rest.split(b"\0")
    if argc <= 0 or len(parts) < argc:
        return None
    return [p.decode("utf-8", "replace") for p in parts[:argc]]


def proc_argv(pid: int, fallback_command: Optional[str] = None) -> List[str]:
    try:
        libc = _get_libc()
        mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) == 0 and size.value:
            buf = ctypes.create_string_buffer(size.value)
            if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) == 0:
                argv = parse_procargs2(buf.raw[:size.value])
                if argv:
                    return argv
    except (OSError, AttributeError, ValueError) as e:
        log.debug("procargs2 failed for %s: %s", pid, e)
    return (fallback_command or "").split()


def cwd_of(pid: int) -> Optional[str]:
    rc, out, err = run([LSOF, "-a", "-p", str(pid), "-d", "cwd", "-Fn"])
    for line in out.splitlines():
        if line.startswith("n"):
            return line[1:]
    if rc not in (0, 1):
        log.debug("lsof cwd failed for %s rc=%s %s", pid, rc, err.strip())
    return None


def parse_boottime(text: str) -> Optional[float]:
    m = re.search(r"sec\s*=\s*(\d+)", text)
    return float(m.group(1)) if m else None


def boot_time() -> Optional[float]:
    rc, out, _ = run([SYSCTL, "-n", "kern.boottime"])
    return parse_boottime(out) if rc == 0 else None


def find_iterm(procs: List[Proc]) -> Optional[dict]:
    """Return the running iTerm2 instance as {pid, lstart, started_at}, or None."""
    for p in procs:
        if ITERM_EXE_RE.search(p.command) and not p.command.split("/")[-1].startswith("iTermServer"):
            return {"pid": p.pid, "lstart": p.lstart, "started_at": p.started_at}
    return None


def pid_alive(procs_by_pid: Dict[int, Proc], pid: int) -> bool:
    return pid in procs_by_pid


def basename(path: str) -> str:
    return os.path.basename(path.rstrip("/")) if path else ""


SHELL_NAMES = frozenset(("sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh"))


def is_shell(argv0: str) -> bool:
    """Is this program name (argv[0], possibly a login shell like "-zsh") a shell?"""
    return basename(argv0.lstrip("-")) in SHELL_NAMES


def effective_argv(argv: List[str]) -> List[str]:
    """Programs like npm set their process title to their command line, which overwrites argv in
    place: KERN_PROCARGS2 then shows ["npm run dev", "", ""]. Recover the words from the title
    (whitespace split, so arguments that contain spaces cannot be recovered)."""
    if len(argv) > 1 and argv[0].split() != [argv[0]] and not any(argv[1:]):
        return argv[0].split()
    return list(argv)
