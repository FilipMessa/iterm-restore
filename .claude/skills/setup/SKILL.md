---
name: setup
description: Install and configure iterm-restore end to end, including the restore_commands allowlist. Safe to re-run.
disable-model-invocation: true
---

Set up iterm-restore on this Mac, working from the repo root. Read `README.md` fully first; it is the source of truth for steps, requirements and the config format, and this skill points into it by section and step name.

Every step names its **probe** (a read-only check that shows whether the step already holds) and ends on a "Done when". When the probe passes, say so in one line and move on. That makes a re-run ("add ssh to my allowlist") a short pass that lands on step 4.

Ground rules:

- The human performs the manual steps in step 3. The agent never writes iTerm2 preferences (`defaults write` included), and config and install changes happen only after the human agrees.
- Your own environment was fixed when this session started, so read `PATH` the way the human's terminal does: `$SHELL -lic 'echo $PATH; command -v claude codex'`. Run `./bin/iterm-restore` from the repo root: it works before any install, and `~/.local/bin` may be missing from the session `PATH`.
- **Snapshot success** is a `snapshot: N windows,` line in `~/.local/state/iterm-restore/snapshot.log`, no older than 2 minutes (the snapshot runs every 60 s). The status after the comma is one or more of `rotated`, `notified`, `sticky=N`, `written:…` and `held`; any of them is success (`held` keeps the previous snapshot on purpose).
- **Config check** passes when `/usr/bin/python3 -m json.tool <file>` passes and the output of `./bin/iterm-restore --dry-run --ignore-running --from ~/.local/state/iterm-restore/snapshot.json 2>&1` has no `WARNING` line about the config and no failure to run (traceback, command not found). "Is not a valid snapshot" (a missing `snapshot.json`) is fine: config warnings print before it. Judge that output, not the exit code or `restore.log`, which keeps old lines.
- **Config write**, for every write including a repair: `mkdir -p` the directory, copy an existing file to `<file>.bak-<date>`, write, run the config check. On failure restore the backup and report the error.
- **Menu bar expected** means `launchctl list` shows `local.iterm-restore.menubar` after a real `./install.sh`. It is false when install printed a skip ("swiftc not found", "not ours", "could not build"), or when the only `[dry-run]` lines left are the menu bar app (any line naming `iTerm Restore.app`, `swiftc`, `codesign` or `local.iterm-restore.menubar`, such as staging, `rm -rf`, `mv` and `bootout`) and the human declined or install just printed "could not build". When false, expect two agents instead of three, ignore those lines, and do not propose the rebuild again this run.

## 1. Requirements

Probe: check each row of README **Requirements**, plus that `~/.local/bin` is on the login-shell `PATH`. The `swiftc` probe is `xcrun --find swiftc` (the same check as `install.sh`); `/usr/bin/swiftc` is always present as a shim, so `command -v swiftc` proves nothing. Without the Command Line Tools `/usr/bin/python3` is a stub too, so the Python row blocks; with Python working but no `xcrun --find swiftc`, only the menu bar app is skipped. A `~/.local/bin` missing from `PATH` is a warning: the LaunchAgents use absolute paths, so tell the human to add `export PATH="$HOME/.local/bin:$PATH"` to their shell profile and continue. Any other gap blocks: stop and tell the human how to fix it.

Done when every row has a verdict (met, optional, warning or blocking) and each blocking one has been given to the human with its fix.

## 2. Install

Probe, in this order:

1. `launchctl print-disabled gui/$(id -u) | grep -E '"local.iterm-restore.[a-z]+" => (disabled|true)'` prints nothing (older macOS prints `true`, newer `disabled`). A disabled label means the human ran `iterm-restore --turn-off`, and `install.sh` skips disabled labels, so the next probe would pass without proving anything. Tell the human it is turned off, offer `./bin/iterm-restore --turn-on`, and run it only after they agree. Then continue with the dry-run below: `--turn-on` marks old sessions as handled, so the restore agent that `./install.sh` loads next does not reopen them.
2. `./install.sh --dry-run` prints no `[dry-run]` lines, apart from the menu bar lines when **Menu bar expected** is false: it prints one for every action, so none means the symlinks, LaunchAgents and menu bar app are installed and current (also after a `git pull`). Show any other `[dry-run]` lines to the human, naming what would be moved, backed up, reloaded or rebuilt, and ask before running `./install.sh`. The snapshot agent runs at load, so the Automation dialog may pop up during the install; tell the human to click OK right away.

**If the human declines** `--turn-on` or the install: when an install already works (`ls -l ~/.local/bin/iterm-restore` is a symlink into this checkout and `launchctl list` shows the snapshot agent), say it stays as it is and continue with step 3. Otherwise end cleanly: say what stays as it is (the tool stays off, or nothing is installed) and how to continue later (`./bin/iterm-restore --turn-on`, `./install.sh`, or `/setup` again), and skip steps 3 and 5. An allowlist edit the human asked for can still run as step 4, because the config does not need the install; say it takes effect once the tool is installed and on.

Done when one of these holds: the probe passes, or `./install.sh` ran and a second dry-run shows no other `[dry-run]` lines, or the human declined and that is reported (with the existing install kept, or the run ended). Remind the human that the installed commands are symlinks into this checkout, so the checkout must stay where it is.

## 3. Manual steps

Probe for Automation: a snapshot success line exists and `health.json` has no `error_code`. `health.json` alone proves nothing, because it also records `ok_at` when iTerm is not running. A pass skips the Automation part.

Guide the human through the **Window restoration policy** and **Grant Automation permission** parts of README **Installation step by step**, one at a time.

- **Window restoration policy.** Probe: `defaults read com.googlecode.iterm2 OpenNoWindowsAtStartup` prints `1` ("Don't Open Any Windows"); say so in one line and move on. Any other output (`0`, or an error because the key is missing) means the policy is not set: iTerm then reopens its own windows after a restart, and the human gets every window twice (plain shells from iTerm next to the full windows from iterm-restore). Point the human to that README part, which has both the Settings path and the `defaults` commands for them to run, then probe again. Ask at most twice per run; on "later", note it as open in the summary and go on.
- **Automation.** Note the line count of `snapshot.log`, run `launchctl kickstart -k gui/$(id -u)/local.iterm-restore.snapshot`, ask the human to click OK on the dialog, then read only the lines added since. The verdicts:
  - A snapshot success line is allowed.
  - `AppleScript not authorized (-1743)` or `AppleScript failed (code -1743)` is not allowed: follow the README recovery, then kick again.
  - `command timed out` with `AppleScript failed (code None)` means the 20 s AppleScript timeout expired while the dialog waited. Once the human has clicked, kick again.
  - No new line within about a minute usually means iTerm is not running (logged only at debug level); ask the human to open it and kick again.

Done when the policy is confirmed or noted as open, and the Automation probe passes.

## 4. restore_commands

Probe: read `~/.config/iterm-restore/config.json` if it exists (path overridable by `ITERM_RESTORE_CONFIG`), show the human the current entries, and run the config check on it. This step has no skip: the human decides whether the list is final.

**A failing check on the existing file** (invalid JSON, an unknown key such as `restore_command`, an invalid entry) would fail again after any merge, so fix it first. Show the human the exact problem and offer a repair: move the entries from a typo key into `restore_commands`, drop invalid entries, or, for unparseable JSON, start fresh from the entries they confirm. With their consent, do the repair as its own config write before any candidate question, so a later "none" keeps it. If they decline, leave the file untouched, report the problem, and end step 4 there.

**Explain the setting in two or three plain sentences, then the risks:** by default only Claude and Codex sessions come back after a restart; programs on this list are also retyped into their pane, in the same directory; with no config file the feature is off.

- An allowlisted command starts by itself after a reboot, without asking.
- Its full command line is stored on disk in the snapshot files, so nothing with a secret in its arguments belongs on the list.
- An entry is a prefix: `["ssh"]` covers every ssh, `["npm","run","dev"]` covers `npm run dev -- --port 3000`.

**Candidates.** An entry names the launching command with its subcommand when the program is a runner: `["npm","run","dev"]`, `["yarn","dev"]`, `["make","watch"]`, never a bare `["npm"]`, `["node"]` or `["esbuild"]`. The first token is a bare program name, never a path: `["ssh"]`, not `["/usr/bin/ssh"]` (the config drops path entries). Sources:

1. A command the human names directly ("add ssh") is a candidate even if it never ran. A plain program such as `ssh` can be just its name. Say what the prefix covers and ask for confirmation. An entry that has not run yet shows nothing in `snapshot.log` or the dry-run until it runs in a pane; that is expected, not a failure.
2. `~/.local/state/iterm-restore/snapshot.json` (read the file; `iterm-snapshot --print` runs osascript from the agent's own process, which can raise a second Automation prompt): shell panes with a `fg_command` are running something other than a shell. `fg_command` is the last foreground process, so for any program that spawns a child (npm, yarn, make) it shows the child, an `esbuild` binary for instance, and not what the human typed. `fg_argv` appears only for programs already allowlisted.
3. For a live pane, find the typed command: take the pane's `tty` from `snapshot.json`, run `ps -t <tty> -o pid=,ppid=,stat=,args=`, skip `login` and the shell (`-zsh`), and pick the process whose `stat` has `+` and whose `ppid` is the shell's `pid` (`npm run dev`, not the `node` and `esbuild` below it).
4. `~/.local/state/iterm-restore/history/*.json`, same fields, for programs that ran earlier. The process is gone, so `ps` cannot help: map a child path back to the launching command only when that is evident (`node_modules/.bin/vite` or `esbuild` suggests `npm run dev` or `yarn dev`), and otherwise ask the human what they ran in that directory.

Propose only commands the config does not already cover and whose argv holds no secrets. Ask which to allow, or none ("none" means no new entries), then do a config write with the merged list.

Done when one of these holds: the human answered for every candidate and the file on disk passes the config check and matches their answer (an existing file stays as it is under "none"; only a run that started without a file may end without one); or the human declined a repair, the file is untouched, and that is reported.

## 5. Verify and summarize

Probe, all of:

1. `launchctl list | grep iterm-restore` shows the snapshot and restore agents, plus menubar when **Menu bar expected**.
2. A snapshot success line exists. Read the counts from its `written:N-agents[,M-commands]` part; on `held` or without `written:`, read them from `snapshot.json`. A new allowlist entry applies from the next snapshot, so wait up to a minute and read the log again before judging `M-commands`.
3. `./bin/iterm-restore --dry-run --ignore-running --from ~/.local/state/iterm-restore/snapshot.json` lists what a restore would open. Plain `--dry-run` reads `previous-session.json` when it exists, so name the file.

Done when all three hold, or each miss is reported with its README **Troubleshooting** entry.

Close with a summary for the human: what was installed or already in place, the manual steps confirmed, the final allowlist (or that the feature is off), and the dry-run result.
