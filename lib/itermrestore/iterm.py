"""iTerm2 AppleScript: read the window layout and build scripts for restoring it."""
import re
import time
from typing import List, Optional, Tuple

from .util import ITERM_BUNDLE_ID, OPEN, OSASCRIPT, log, run

US = "\x1f"  # field separator
RS = "\x1e"  # record separator (titles may in theory contain newlines)

# One script, guarded so that the snapshot never launches iTerm by itself.
QUERY_SCRIPT = '''
if application id "%(bid)s" is running then
  tell application id "%(bid)s"
    set US to character id 31
    set RS to character id 30
    set out to "OK" & RS
    repeat with wi from 1 to (count of windows)
      set w to window wi
      set hk to "false"
      try
        set hk to (is hotkey window of w) as string
      end try
      set bs to ""
      try
        set b to bounds of w
        set bs to ((item 1 of b) as string) & "," & (item 2 of b) & "," & (item 3 of b) & "," & (item 4 of b)
      end try
      set cs to ""
      try
        set cs to unique ID of current session of current tab of w
      end try
      set out to out & "W" & US & (id of w) & US & hk & US & bs & US & cs & RS
      repeat with ti from 1 to (count of tabs of w)
        set t to tab ti of w
        set tt to ""
        try
          set tt to title of t
        end try
        set out to out & "T" & US & ti & US & tt & RS
        repeat with si from 1 to (count of sessions of t)
          set s to session si of t
          set pn to ""
          try
            set pn to profile name of s
          end try
          set out to out & "S" & US & (tty of s) & US & (name of s) & US & (unique ID of s) & US & pn & RS
        end repeat
      end repeat
    end repeat
    return out
  end tell
else
  return "NOT_RUNNING"
end if
''' % {"bid": ITERM_BUNDLE_ID}


class AppleScriptError(Exception):
    def __init__(self, message: str, code: Optional[int] = None):
        Exception.__init__(self, message)
        self.code = code


AUTOMATION_HELP = ("Automation permission is missing (error -1743). Grant it in System Settings -> "
                   "Privacy & Security -> Automation: for the process that runs the script (Terminal/iTerm, iTerm Restore, "
                   "or python3/osascript for the LaunchAgent), enable iTerm.")


def error_code(stderr: str) -> Optional[int]:
    m = re.search(r"\((-?\d+)\)\s*$", stderr.strip())
    return int(m.group(1)) if m else None


def osascript(script: str, timeout: int = 20) -> str:
    rc, out, err = run([OSASCRIPT, "-"], timeout=timeout, input_text=script)
    if rc != 0:
        code = error_code(err)
        if code == -1743:
            log.error("AppleScript not authorized (-1743): %s", AUTOMATION_HELP)
        raise AppleScriptError(err.strip() or ("osascript rc=%s" % rc), code)
    return out.rstrip("\n")


def parse_query_output(text: str) -> Optional[list]:
    """Parse QUERY_SCRIPT output into windows. Returns None when iTerm is not running."""
    text = text.strip("\n")
    if text == "NOT_RUNNING":
        return None
    records = text.split(RS)
    if not records or records[0] != "OK":
        raise AppleScriptError("unexpected AppleScript output: %r" % text[:80])
    windows = []  # type: list
    current_session_ids = []  # type: List[str]
    for rec in records[1:]:
        rec = rec.strip("\n")
        if not rec:
            continue
        f = rec.split(US)
        if f[0] == "W" and len(f) >= 5:
            bounds = None
            try:
                bounds = [int(float(x)) for x in f[3].split(",")] if f[3] else None
                if bounds is not None and len(bounds) != 4:
                    bounds = None
            except ValueError:
                bounds = None
            windows.append({"window_id": f[1], "hotkey": f[2] == "true", "bounds": bounds,
                            "current_tab": None, "tabs": []})
            current_session_ids.append(f[4])
        elif f[0] == "T" and len(f) >= 3 and windows:
            windows[-1]["tabs"].append({"title": f[2], "sessions": []})
        elif f[0] == "S" and len(f) >= 4 and windows and windows[-1]["tabs"]:
            windows[-1]["tabs"][-1]["sessions"].append({
                "tty": f[1], "name": f[2], "unique_id": f[3], "profile": f[4] if len(f) > 4 else ""})
    for w, cs in zip(windows, current_session_ids):
        for ti, tab in enumerate(w["tabs"]):
            if any(s["unique_id"] == cs for s in tab["sessions"]):
                w["current_tab"] = ti
        for tab in w["tabs"]:
            names = {s["name"] for s in tab["sessions"]}
            tab["custom_title"] = bool(tab["title"]) and tab["title"] not in names
    return windows


def query_windows() -> Optional[list]:
    """Read iTerm windows (z-order, front first). None if iTerm is not running."""
    return parse_query_output(osascript(QUERY_SCRIPT))


# ---------------------------------------------------------------------------
# Restore scripts
# ---------------------------------------------------------------------------

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def as_quote(s: str) -> str:
    """AppleScript string literal. Control characters are dropped (a newline would execute early)."""
    s = _CTRL_RE.sub("", s)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _bounds_lines(var: str, bounds: Optional[list]) -> str:
    if not bounds or len(bounds) != 4:
        return ""
    return ("    try\n      set bounds of %s to {%d, %d, %d, %d}\n    end try\n"
            % (var, bounds[0], bounds[1], bounds[2], bounds[3]))


def _create(kind: str, profile: str) -> str:
    """kind: 'window' or 'tab'. Falls back to the default profile if the saved one is gone."""
    if kind == "window":
        with_p, default = "create window with profile %s" % as_quote(profile), "create window with default profile"
        target = "w"
    else:
        with_p, default = "create tab with profile %s" % as_quote(profile), "create tab with default profile"
        target = "t"
    if not profile:
        return "    set %s to (%s)\n" % (target, default)
    return ("    try\n      set %s to (%s)\n    on error\n      set %s to (%s)\n    end try\n"
            % (target, with_p, target, default))


def _panes_lines(commands: List[str], pane_delay: float) -> str:
    """Write the first command into the tab's session, then add vertical splits for the rest."""
    lines = "    set s to current session of t\n"
    for i, cmd in enumerate(commands):
        if i > 0:
            lines += "    delay %s\n" % pane_delay
            lines += "    tell s\n      set s to (split vertically with default profile)\n    end tell\n"
        if cmd:
            lines += "    tell s\n      write text %s\n    end tell\n" % as_quote(cmd)
    return lines


def _title_lines(title: Optional[str]) -> str:
    if not title:
        return ""
    return "    try\n      set title of t to %s\n    end try\n" % as_quote(title)


def script_new_window(profile: str, bounds: Optional[list], commands: List[str], title: Optional[str],
                      pane_delay: float = 1.0) -> str:
    return ('tell application id "%s"\n' % ITERM_BUNDLE_ID
            + _create("window", profile)
            + _bounds_lines("w", bounds)
            + "    set t to current tab of w\n"
            + _panes_lines(commands, pane_delay)
            + _title_lines(title)
            + "    return id of w\nend tell\n")


def script_new_tab(window_id: str, profile: str, commands: List[str], title: Optional[str],
                   pane_delay: float = 1.0) -> str:
    return ('tell application id "%s"\n' % ITERM_BUNDLE_ID
            + "    set w to window id %d\n" % int(window_id)
            + "    tell w\n"
            + _create("tab", profile)
            + "    end tell\n"
            + _panes_lines(commands, pane_delay)
            + _title_lines(title)
            + "    return \"ok\"\nend tell\n")


def script_finalize(window_id: str, current_tab: Optional[int], bounds: Optional[list]) -> str:
    s = 'tell application id "%s"\n' % ITERM_BUNDLE_ID
    s += "    set w to window id %d\n" % int(window_id)
    s += _bounds_lines("w", bounds)
    if current_tab is not None:
        s += "    try\n      select tab %d of w\n    end try\n" % (int(current_tab) + 1)
    s += '    return "ok"\nend tell\n'
    return s


def wait_for_iterm(launch: bool = True, max_wait: float = 30.0) -> bool:
    """Launch iTerm (if asked) and wait until it answers `count windows`."""
    if launch:
        rc, _, err = run([OPEN, "-b", ITERM_BUNDLE_ID])
        if rc != 0:
            log.error("open -b %s failed: %s", ITERM_BUNDLE_ID, err.strip())
            return False
    deadline = time.time() + max_wait
    while time.time() < deadline:
        try:
            osascript('tell application id "%s" to count windows' % ITERM_BUNDLE_ID, timeout=10)
            return True
        except AppleScriptError as e:
            if e.code == -1743:
                raise
            time.sleep(1.0)
    return False
