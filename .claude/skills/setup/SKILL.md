---
name: setup
description: Install and configure iterm-restore end to end, including the restore_commands allowlist. Safe to re-run.
disable-model-invocation: true
---

Set up iterm-restore on this Mac, working from the repo root. Read `README.md` fully first; it is the source of truth for steps, requirements and the config format, and this skill points into it by section name.

Every step opens with a **probe** (a read-only check). When the probe shows the step already holds, say so in one line and move on. That makes a re-run ("add ssh to my allowlist") a short pass that lands on step 4.

Two ground rules: the human performs the manual steps in step 3, and the agent never writes iTerm2 preferences (`defaults write` included). Config and install changes happen only after the human agrees.

## 1. Requirements

Check each row of README **Requirements**, plus that `~/.local/bin` is on `PATH`. A missing `swiftc` only skips the menu bar app; any other gap, stop and tell the human how to fix it.

Done when every row is reported met, optional, or blocking.

## 2. Install

Probe: `command -v iterm-snapshot iterm-restore` and `launchctl list | grep iterm-restore`. Three agents loaded and both commands present means skip to step 3.

1. Run `./install.sh --dry-run` and show the human the output, naming anything it would move, back up or rebuild.
2. After the human says yes, run `./install.sh`.

Done when the probe passes. The installed commands are symlinks into this checkout, so tell the human the checkout must stay where it is.

## 3. Manual steps

Guide the human through README **Installation step by step**, steps 2 and 5, one at a time.

- **Window restoration policy** (iTerm2 → Settings → General → Startup → "Don't Open Any Windows"). No preference key reads back reliably, so ask the human whether it is already set and accept their answer.
- **Automation.** Note the line count of `~/.local/state/iterm-restore/snapshot.log`, run `launchctl kickstart -k gui/$(id -u)/local.iterm-restore.snapshot`, ask the human to click OK on the "python3 wants to control iTerm" dialog, then read only the log lines added since. `-1743` means not allowed: send the human to System Settings → Privacy & Security → Automation, then kick again. A `snapshot: N windows, written:` line means allowed. iTerm2 not running yields no verdict; ask the human to open it.

Done when the human confirmed the policy and the log shows a successful snapshot after the kickstart.

## 4. restore_commands

Read README **Configuration** first. Then read `~/.config/iterm-restore/config.json` if it exists (path overridable by `ITERM_RESTORE_CONFIG`) and show the human the current entries.

**Explain the risks in plain words before proposing anything:**

- An allowlisted command starts by itself after a reboot, without asking.
- Its full command line is stored on disk in the snapshot files, so nothing with a secret in its arguments belongs on the list.
- An entry is a prefix: `["ssh"]` covers every ssh, `["npm","run","dev"]` covers `npm run dev -- --port 3000`.

**Propose candidates from real data**, shortest argv that names the program:

1. `iterm-snapshot --print`: shell panes with a `fg_command` are running something other than a shell. `fg_argv` appears only for programs already allowlisted.
2. `~/.local/state/iterm-restore/history/*.json`, same fields, for programs that ran earlier but are not running now.
3. Programs such as npm rewrite their title, so `fg_command` can show a child process (an `esbuild` binary). The useful entry is the first non-shell process on the pane's tty: `ps -t <tty> -o args=` and take the topmost parent (`npm run dev`).

Leave out entries the config already covers and commands with secrets in argv.

Ask which candidates to allow, or none. Without a config file the feature is off, and "none" with no file leaves it that way. Merge approved entries into the existing file, keep its other entries and keys, write the file as JSON, and parse it back to validate (`/usr/bin/python3 -m json.tool <file>`). If validation fails, restore the previous content and report the error.

Done when the human has answered for every candidate and the file on disk parses and matches their answer.

## 5. Verify and summarize

1. `launchctl list | grep iterm-restore` shows three lines.
2. `tail ~/.local/state/iterm-restore/snapshot.log` shows `written:N-agents[,M-commands]`. A new allowlist entry applies from the next snapshot, so wait up to a minute and read the log again before judging `M-commands`.
3. `iterm-restore --dry-run --ignore-running --from ~/.local/state/iterm-restore/snapshot.json` lists what a restore would open. Plain `--dry-run` reads `previous-session.json` when it exists, so name the file.

Close with a summary for the human: what was installed or already in place, the manual steps confirmed, the final allowlist (or that the feature is off), and the dry-run result. Point to README **Troubleshooting** for anything unresolved.
