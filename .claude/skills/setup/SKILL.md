---
name: setup
description: Install and configure iterm-restore end to end, including the restore_commands allowlist. Safe to re-run.
disable-model-invocation: true
---

Set up iterm-restore on this Mac, working from the repo root. Read `README.md` fully first; it is the source of truth for steps, requirements and the config format, and this skill points into it by section and step name.

Every step opens with a **probe** (a read-only check). When the probe shows the step already holds, say so in one line and move on. That makes a re-run ("add ssh to my allowlist") a short pass that lands on step 4.

Ground rules: the human performs the manual steps in step 3, the agent never writes iTerm2 preferences (`defaults write` included), and config and install changes happen only after the human agrees. Your own environment was fixed when this session started, so read `PATH` the way the human's terminal does: `$SHELL -lic 'echo $PATH; command -v claude codex'`.

**Menu bar expected** means `swiftc` exists or `~/Applications/iTerm Restore.app` exists. Without it `install.sh` skips the menu bar agent, so exactly two agents load; with it, three.

## 1. Requirements

Check each row of README **Requirements**, plus that `~/.local/bin` is on the login-shell `PATH`. A missing `swiftc` only skips the menu bar app; any other gap, stop and tell the human how to fix it.

Done when every row is reported met, optional, or blocking.

## 2. Install

Probe: both `~/.local/bin/iterm-snapshot` and `~/.local/bin/iterm-restore` are symlinks into this checkout (`ls -l`), and `launchctl list | grep iterm-restore` shows the expected agents (`…snapshot`, `…restore`, plus `…menubar` when the menu bar app is expected). All present means skip to step 3.

1. Run `./install.sh --dry-run` and show the human the output, naming anything it would move, back up or rebuild.
2. After the human says yes, run `./install.sh`.

Done when the probe passes. The installed commands are symlinks into this checkout, so tell the human the checkout must stay where it is.

## 3. Manual steps

Probe for Automation: `~/.local/state/iterm-restore/snapshot.log` has a `snapshot: N windows,` line from the last few minutes (the status after the comma, `written:…` or `held`, are both successes), and `health.json` has no `error_code`. `health.json` alone proves nothing, because it also records `ok_at` when iTerm is not running. A pass skips the Automation part.

Guide the human through the **Window restoration policy** and **Grant Automation permission** parts of README **Installation step by step**, one at a time.

- **Window restoration policy.** No preference key reads back reliably, so ask the human whether it is set to "Don't Open Any Windows" and accept their answer. On a re-run, ask once and treat a yes as final.
- **Automation.** Note the line count of `snapshot.log`, run `launchctl kickstart -k gui/$(id -u)/local.iterm-restore.snapshot`, ask the human to click OK on the dialog, then read only the lines added since. The verdicts:
  - `snapshot: N windows,` is allowed.
  - `AppleScript not authorized (-1743)` or `AppleScript failed (code -1743)` is not allowed: follow the README recovery, then kick again.
  - `command timed out` with `AppleScript failed (code None)` means the 20 s AppleScript timeout expired while the dialog waited. Once the human has clicked, kick again.
  - No new line within about a minute usually means iTerm is not running (logged only at debug level); ask the human to open it and kick again.

Done when the human confirmed the policy and the Automation probe passes.

## 4. restore_commands

Read `~/.config/iterm-restore/config.json` if it exists (path overridable by `ITERM_RESTORE_CONFIG`) and show the human the current entries.

**Explain the risks in plain words before proposing anything:**

- An allowlisted command starts by itself after a reboot, without asking.
- Its full command line is stored on disk in the snapshot files, so nothing with a secret in its arguments belongs on the list.
- An entry is a prefix: `["ssh"]` covers every ssh, `["npm","run","dev"]` covers `npm run dev -- --port 3000`.

**Propose candidates from real data**, shortest argv that names the program:

1. `iterm-snapshot --print`: shell panes with a `fg_command` are running something other than a shell. `fg_argv` appears only for programs already allowlisted.
2. `~/.local/state/iterm-restore/history/*.json`, same fields, for programs that ran earlier but are not running now.
3. Programs such as npm rewrite their title, so `fg_command` can show a child (an `esbuild` binary). The useful entry is the foreground child of the pane's login shell. Take the pane's `tty` from the `iterm-snapshot --print` pane, then run `ps -t <tty> -o pid=,ppid=,stat=,args=`: skip `login` and the shell (`-zsh`), and pick the process whose `stat` has `+` and whose `ppid` is the shell's `pid` (`npm run dev`, not the `node` and `esbuild` below it).

Propose only commands the config does not already cover and whose argv holds no secrets.

Ask which candidates to allow, or none. Without a config file the feature is off, and "none" with no file leaves it that way. To write: `mkdir -p` the config directory, merge approved entries into the existing file keeping its other entries and keys, then validate in two passes. `/usr/bin/python3 -m json.tool <file>` checks the syntax; `iterm-restore --dry-run --ignore-running --from ~/.local/state/iterm-restore/snapshot.json` surfaces shape warnings (a typo such as `"restore_command"`) in its output and in `restore.log`. If either fails, restore the previous content and report the error.

Done when the human has answered for every candidate and the file on disk passes both checks and matches their answer.

## 5. Verify and summarize

1. `launchctl list | grep iterm-restore` shows the expected agents (two, or three with the menu bar app).
2. `tail ~/.local/state/iterm-restore/snapshot.log` shows `written:N-agents[,M-commands]`. A new allowlist entry applies from the next snapshot, so wait up to a minute and read the log again before judging `M-commands`.
3. `iterm-restore --dry-run --ignore-running --from ~/.local/state/iterm-restore/snapshot.json` lists what a restore would open. Plain `--dry-run` reads `previous-session.json` when it exists, so name the file.

Done when all three hold, or each miss is reported with its README **Troubleshooting** entry.

Close with a summary for the human: what was installed or already in place, the manual steps confirmed, the final allowlist (or that the feature is off), and the dry-run result.
