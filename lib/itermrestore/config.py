"""Optional user config: an allowlist of extra programs that restore may restart.

No file means the feature is off. A broken file never raises: it is logged and ignored.
Schema (JSON): {"restore_commands": [["npm", "run", "dev"], ["ssh"], ...]}
"""
import json
import os
from typing import List, Optional

from .procs import basename, effective_argv, is_shell
from .util import home, log

ENV_VAR = "ITERM_RESTORE_CONFIG"
KNOWN_KEYS = ("restore_commands",)


def config_path() -> str:
    return os.environ.get(ENV_VAR) or os.path.join(home(), ".config", "iterm-restore", "config.json")


class Config:
    """`restore_commands` are argv prefixes: a program is allowed when basename(argv[0]) equals the
    first token and the following tokens equal the rest of the entry exactly. Extra arguments after
    the prefix are fine (["ssh"] allows `ssh host`), a partial token is not (["npm","run","dev"] does
    not allow `npm run devtools`, and `npm run` alone is shorter than the entry)."""

    def __init__(self, restore_commands: Optional[List[List[str]]] = None):
        self.restore_commands = restore_commands or []

    def matches(self, argv: Optional[List[str]]) -> bool:
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0]:
            return False
        name = basename(argv[0])
        for entry in self.restore_commands:
            if name == entry[0] and argv[1:len(entry)] == entry[1:]:
                return True
        return False

    def allowed_argv(self, argv) -> Optional[List[str]]:
        """The one place that decides "may this program be recorded or restarted?": argv (with a
        renamed process title undone) if it is a non-shell program on the allowlist, else None."""
        if not self.restore_commands or not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
            return None
        argv = effective_argv(argv)
        if not argv or is_shell(argv[0]) or not self.matches(argv):
            return None
        return argv


def _parse_entry(entry) -> Optional[List[str]]:
    if not isinstance(entry, list) or not entry or not all(isinstance(t, str) for t in entry):
        return None
    if not entry[0] or "/" in entry[0]:
        return None  # the program is matched by its basename, so a path would only pretend to pin one
    return list(entry)


def load(path: Optional[str] = None, warn: bool = True) -> Config:
    """Read the config. Missing file: feature off. Malformed file: warning, feature off.
    An invalid single entry is dropped (fail closed) and the others are kept."""
    path = path or config_path()
    complain = log.warning if warn else log.debug
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return Config()
    except (OSError, ValueError) as e:
        complain("ignoring config %s: %s", path, e)
        return Config()
    if isinstance(data, dict):
        for key in data:
            if key not in KNOWN_KEYS:  # catches typos such as "restore_command"
                complain("config %s: unknown key %r ignored (known: %s)", path, key, ", ".join(KNOWN_KEYS))
    raw = data.get("restore_commands") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        complain("ignoring config %s: expected an object with a \"restore_commands\" list", path)
        return Config()
    entries = []
    for i, entry in enumerate(raw):
        parsed = _parse_entry(entry)
        if parsed is None:
            complain("config %s: restore_commands[%d] ignored (need a non-empty list of strings whose "
                     "first item is a bare program name)", path, i)
        else:
            entries.append(parsed)
    return Config(entries)
