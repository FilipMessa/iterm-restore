# iterm-restore

**Restart your Mac and get every iTerm2 window, tab and AI coding session back, exactly where it was.**

iterm-restore saves the layout of your iTerm2 windows every minute. After a restart (or after
quitting iTerm2) it reopens the windows and tabs, `cd`s each one into its directory, and resumes the
exact **Claude Code** (`claude --resume <id>`) or **Codex** (`codex resume <id>`) conversation that
was running there. It matches sessions by ID, not by "the last session in this directory", so it
works when several sessions run in the same directory.

- Automatic: a LaunchAgent takes a snapshot every 60 s and another restores at login.
- Safe: restore is idempotent, skips sessions that are still running, and never guesses an ID it is
  not sure about (it opens the session picker instead).
- Keeps your flags: `--model`, `--permission-mode`, Codex `-c key=value`, `-p profile` and others
  survive a restore.
- Menu bar app to turn it on or off and to restore on demand.
- No dependencies: the system Python 3.9+ (`/usr/bin/python3`), plain AppleScript, and `swiftc` for
  the optional menu bar app.

## Quick install

On a Mac with iTerm2 and the Xcode Command Line Tools (`xcode-select --install`):

```sh
git clone https://github.com/FilipMessa/iterm-restore.git ~/projects/iterm-restore && ~/projects/iterm-restore/install.sh
```

Then do the two one-time steps the script cannot do for you:

1. iTerm2 → Settings → General → Startup → **Window restoration policy** → **"Don't Open Any
   Windows"**.
2. Allow Automation: run `launchctl kickstart -k gui/$(id -u)/local.iterm-restore.snapshot` and
   click **OK** in the "python3 wants to control iTerm" dialog.

Check it with `iterm-restore --dry-run --ignore-running`. Details for each step are below.

With Claude Code you can instead open this repo and type `/setup`. It walks through the install and
both one-time steps, skips the checks that already pass, checks the restoration policy, asks
about your `restore_commands`, and can repair a broken config, so you can run it again later to add
a command.
It offers to turn the tool back on if it was turned off. If you decline a step that is still
needed, it ends the run, except for an allowlist edit you asked for.

1. Checks the [requirements](#requirements) and that `~/.local/bin` is on your `PATH`.
2. Runs `./install.sh --dry-run`, shows you the output, and installs after you confirm.
3. Walks you through the two one-time steps above. It never changes iTerm2 settings itself: it reads
   the restoration policy (`OpenNoWindowsAtStartup`), asks you to set it if it is not set, and
   checks the Automation permission in `snapshot.log`.
4. Explains [`restore_commands`](#configuration) and its risks, suggests commands you actually run
   (from current and past snapshots), and adds only the ones you approve to your config.
5. Verifies the result and shows what a restore would open.

The skill loads only when you type `/setup`, so it takes no context in other sessions.

## Requirements

| | |
|---|---|
| OS | macOS |
| Terminal | iTerm2 in `/Applications/iTerm.app` |
| Python | `/usr/bin/python3` 3.9+ (comes with the Xcode Command Line Tools), no pip packages |
| Menu bar app | `swiftc` from the Xcode Command Line Tools (optional, skipped if missing) |
| Agents | `claude` and/or `codex` on the login shell's `PATH` |

## What it does

- **`iterm-snapshot`** (LaunchAgent, every 60 s) uses AppleScript to read iTerm2 windows, tabs, and
  panes, including `bounds`, the current tab, custom tab titles, and profiles. For each pane it
  finds the processes on the tty (`ps`), the working directory (`lsof`), and the session ID:
  - Claude: `~/.claude/sessions/<pid>.json` for each process on the tty. `procStart` is checked
    against `ps -o lstart` to guard against recycled PIDs, and only `kind == "interactive"` counts,
    so background and daemon processes are ignored.
  - Codex, in this order:
    1. argv `codex resume <uuid>`.
    2. `~/.codex/logs_2.sqlite`, by process PID.
    3. The `threads` table in `~/.codex/state_5.sqlite`: TUI, not a subagent, not archived, same
       directory, `created_at` within 10 s of process start.
    4. Otherwise the latest thread in the directory, marked `confidence: low`. Restore then opens
       the picker (`codex resume` without an ID).

    The databases are opened read-only.
  - The original argv is saved so that flags survive a restore (`--model`, `--permission-mode`,
    Codex `-c key=value`, `-p profile`, and others). Only session arguments are removed.
  - `fg_command` keeps the first 200 characters of the command line of another foreground program,
    for reference. If the program is on the allowlist (see [Configuration](#configuration)), the
    full argv (`fg_argv`) and working directory (`fg_cwd`) are saved too. Without a config nothing
    extra is saved.
  - The result goes to `~/.local/state/iterm-restore/snapshot.json`.
- **`iterm-restore`** (CLI, and a LaunchAgent at login) opens windows back to front so the frontmost
  window ends up on top. In each tab it uses `write text` to type
  `cd -- '<directory>' && claude … --resume <id>` into the login shell, waiting 1.5 s between tabs.

## Limitations

- **Panes (splits) are restored as side-by-side vertical splits.** The exact layout (horizontal or
  nested splits, sizes) is not preserved.
- Only the directory and the Claude or Codex session are restored. Other programs (vim, ssh,
  `npm run dev`, and so on) are not started unless you list them in the config file (see
  [Configuration](#configuration)). By default the pane only gets a `cd`.
- The hotkey window is skipped.
- A tab title is restored only if it was custom (different from the session name). Programs set
  dynamic titles themselves.
- If a Codex ID cannot be determined with confidence (`low` heuristic only), the session picker
  opens instead of guessing. If a Claude pane has no ID, `claude --resume` (the picker) opens.
- `claude -c` and `codex resume --last` are never used, because they would create duplicates.
- If `--resume <id>` fails, the shell in the tab stays open and shows the error.
- Windows are created with the profile the pane had. If that profile no longer exists, Default is
  used.
- When you quit and reopen iTerm without a restart, restore **does not run automatically**. A
  notification asks whether to restore the previous sessions, and you run `iterm-restore` yourself.
- macOS shows `osascript` notifications under the "Script Editor" app. If you do not see them,
  enable them in System Settings → Notifications → Script Editor.

## Installation step by step

1. **Get the code:**

   ```sh
   git clone https://github.com/FilipMessa/iterm-restore.git ~/projects/iterm-restore
   cd ~/projects/iterm-restore
   ```

   Any directory works, but pick a permanent one: the installed commands are symlinks into it.

2. **Configure iTerm2 manually (the tool does not touch its settings):**
   iTerm2 → Settings → General → Startup → **Window restoration policy** →
   **"Don't Open Any Windows"**. Otherwise iTerm opens its own restored windows and you get
   duplicate tabs.

   iTerm's own restoration brings back only the skeleton after a restart: windows, tabs and each
   tab's directory, with a fresh empty shell. Programs that were running (Claude, Codex, `npm run
   dev`) do not come back, because the restart ended them. That is the part iterm-restore adds, so
   with both turned on you get every window twice.

   To check the setting from a terminal (`1` means "Don't Open Any Windows"; an error or `0` means
   it is not set):

   ```sh
   defaults read com.googlecode.iterm2 OpenNoWindowsAtStartup
   ```

   You can also set it from a terminal. Back up the preferences first:

   ```sh
   defaults export com.googlecode.iterm2 ~/iterm2-prefs-backup.plist
   defaults write com.googlecode.iterm2 OpenNoWindowsAtStartup -bool true
   defaults write com.googlecode.iterm2 OpenArrangementAtStartup -bool false
   ```

   If iTerm is running, open Settings → General → Startup afterwards and confirm that the menu
   shows "Don't Open Any Windows"; if not, pick it there. To undo, quit iTerm and run
   `defaults import com.googlecode.iterm2 ~/iterm2-prefs-backup.plist`.

3. **Preview what the install will do:**

   ```sh
   ./install.sh --dry-run
   ```

4. **Install:**

   ```sh
   ./install.sh
   ```

   The script is idempotent and can be run repeatedly. It:
   - creates symlinks `~/.local/bin/iterm-snapshot` and `~/.local/bin/iterm-restore` pointing to
     `bin/` in this project. An existing different file with the same name is moved to
     `*.bak-<date>`. Do not move the project directory, or the symlinks break. If you do move it,
     run `install.sh` again.
     Make sure `~/.local/bin` is on your `PATH`.
   - generates `~/Library/LaunchAgents/local.iterm-restore.snapshot.plist` (every 60 s) and
     `local.iterm-restore.restore.plist` (at login), with paths based on `$HOME`.
   - loads them with `launchctl bootstrap gui/$(id -u) …`. The restore agent runs on load, but it
     opens nothing unless there has been a restart since the last snapshot, and it skips running
     sessions.
   - builds `~/Applications/iTerm Restore.app` and starts it at login (see [Menu bar](#menu-bar)).

5. **Grant Automation permission once.** The LaunchAgent controls iTerm through Apple Events, and
   macOS asks for permission one time. Trigger the prompt manually:

   ```sh
   launchctl kickstart -k gui/$(id -u)/local.iterm-restore.snapshot
   ```

   A dialog like "python3 wants to control iTerm" appears. Click **Allow / OK**. If you missed it or
   clicked Don't Allow, go to System Settings → **Privacy & Security → Automation**, find `python3`
   (or `osascript`), and enable **iTerm**. Then repeat the kickstart. If you run `iterm-restore`
   manually from iTerm, the permission applies to iTerm itself.

6. **Verify that it runs:**

   ```sh
   launchctl list | grep iterm-restore              # snapshot, restore, menubar (if built)
   tail ~/.local/state/iterm-restore/snapshot.log   # "snapshot: N windows, written:K-agents"
   iterm-restore --list                             # saved snapshots
   iterm-restore --dry-run                          # what would be restored
   iterm-restore --dry-run --ignore-running         # what a restore would look like after a restart
   ```

## Updating

```sh
cd ~/projects/iterm-restore
git pull
./install.sh
```

`install.sh` only changes what is out of date: it reloads LaunchAgents whose plist changed and
rebuilds the menu bar app when its source is newer than the installed binary.

## Usage

```sh
iterm-restore                 # show the plan and ask for confirmation
iterm-restore --yes           # skip the question (also -y)
iterm-restore --dry-run       # only print, open NOTHING (-v also shows the AppleScript)
iterm-restore --list          # snapshot.json, previous-session.json, history
iterm-restore --from ~/.local/state/iterm-restore/history/previous-20261109-181500.json
iterm-restore --tab-delay 2   # longer pause between tabs, in seconds (default 1.5)
iterm-restore --pane-delay 2  # longer pause between splits, in seconds (default 1.0)
iterm-snapshot --print        # current state as JSON, saves nothing
```

`iterm-restore --auto` is the LaunchAgent mode. `--startup-delay` sets its pause before restoring
(default 5 s).

`iterm-restore --turn-off` stops saving and automatic restore, also after a restart.
`iterm-restore --turn-on` starts them again. Sessions saved before turning on do not reopen
automatically, but a manual restore can still open them.

Restore is idempotent. A session that is already running is skipped (Claude by
`~/.claude/sessions/*.json` with a live PID, Codex by its processes). A tab or window whose agents
are all still running, with nothing to restore, is not opened. An ID that appears several times in
a snapshot is restored once, and the other occurrences only get a `cd`.

## Configuration

Optional. By default restore starts only Claude Code and Codex sessions. To also restart other
programs (a dev server, an `ssh` session, a watcher), allowlist them in
`~/.config/iterm-restore/config.json`. The path can be changed with the `ITERM_RESTORE_CONFIG`
environment variable.

```json
{
  "restore_commands": [
    ["npm", "run", "dev"],
    ["make", "watch"],
    ["ssh"]
  ]
}
```

- Each entry is an argv prefix. A program matches when the basename of its `argv[0]` equals the
  first token and the next tokens equal the rest of the entry exactly. Extra arguments are allowed
  and restored: `["ssh"]` matches `ssh -p 2222 host`, and `["npm", "run", "dev"]` matches
  `npm run dev -- --port 3000` but not `npm run devtools` or `npm run`. The first token must be a
  bare name, not a path. `ssh` and `/usr/bin/ssh` both match `["ssh"]`.
- Nothing runs unless it is on the list. The snapshot saves the argv of allowlisted programs only,
  so a new entry applies from the next snapshot (within a minute) and programs that were already
  saved without it cannot be restored. The list is checked again at restore time, so removing an
  entry takes effect even for snapshots that were saved earlier.
- Agent panes always win. A pane that has a Claude or Codex session is restored as before, and a
  shell prompt is never "restarted".
- The command is typed into the pane's login shell as `cd -- '<dir>' && <command>`, with every token
  quoted for the shell. It runs in the directory where the program was started. Arguments with
  control characters (newlines and similar) are refused. The pane then only gets a `cd`.
- A program is skipped when a process with the same argv and the same working directory is already
  running on any terminal. This keeps a repeated restore from starting a second dev server. Two
  identical panes in one snapshot are both started, because two `ssh host` panes are legitimate.
- `iterm-restore --dry-run` lists these commands with the label `ALLOWLISTED COMMAND`.
- No file means the feature is off, and everything behaves as described above. A file that is not
  valid JSON, or does not have the shape above (for example a typo such as `"restore_command"`),
  is ignored with a warning in `restore.log`. Unknown keys also get a warning. A single invalid
  entry is dropped and the rest are kept.
- Programs that rename themselves (npm shows as `npm run dev`) are matched by their title words, so
  arguments that contain spaces cannot be restored for those.
- Allowlisted programs count as sessions for rotation, the empty-snapshot guard, the menu bar and
  automatic restore, so a snapshot that holds only allowlisted commands is restored after a login
  just like one with Claude or Codex sessions. Automatic restore checks the current config first:
  if the entries were removed, the snapshot no longer counts and nothing is opened.
- The argv of an allowlisted program is stored in the snapshot files, which are written with mode
  `0600`. Do not allowlist commands that have secrets on the command line.

## Menu bar

`install.sh` builds a small native app, `~/Applications/iTerm Restore.app`, and starts it at login.
It needs `swiftc` from the Xcode Command Line Tools. Without it, the install skips only the app.

| Icon | Meaning |
|---|---|
| Stack of windows | On, sessions are being saved |
| Stack with a slash | Off, nothing is saved and nothing reopens automatically |
| Warning triangle | Needs attention, the menu says why and how to fix it |

- **Turn Off / Turn On** applies immediately and stays that way after a restart. Turning off keeps
  existing snapshots.
- **Restore N Sessions…** asks for confirmation and opens only sessions that are not running. The
  first use asks once for permission to control iTerm, this time for the app itself.
- **Quit Menu Bar App** only removes the icon. Saving continues. To get the icon back, open
  iTerm Restore from Spotlight or log in again.

## How it works

State lives in `~/.local/state/iterm-restore/`:

| File | Purpose |
|---|---|
| `snapshot.json` | Current state of the running iTerm instance (iTerm PID and start time) |
| `previous-session.json` | Last snapshot with sessions or commands from the previous iTerm instance |
| `history/` | Ring of the last 10 distinct snapshots (`snapshot-*`) and 10 rotated ones (`previous-*`) |
| `codex-cache.json` | Cache of Codex IDs by (PID, process start time) |
| `restored.json` | Which snapshot was already restored, so automatic restore does not run twice |
| `guard.json` | State of the protection against overwriting with an empty snapshot |
| `health.json` | Result of the last snapshot run, read by the menu bar app |
| `snapshot.log`, `restore.log`, `launchd-*.log` | Logs |

- **Rotation:** when a snapshot detects a different iTerm instance (different PID or start time) and
  the old `snapshot.json` had at least one agent or allowlisted command, it moves that file to
  `previous-session.json`. If there was no restart in between and the snapshot has not been
  restored, it sends a notification.
- **Automatic restore (login):** `iterm-restore --auto` restores only if the source snapshot is
  older than boot (`sysctl kern.boottime`), has agents or allowlisted commands that the current
  config still allows, and has not been restored yet. The source is `previous-session.json`, or
  `snapshot.json` if it has not been rotated yet (for example right after login). If the snapshot
  is more than about 1 h older than boot, a warning is printed and logged.
- **Snapshot protections:**
  - On an AppleScript error (for example -1743, missing permission) nothing is overwritten and the
    error is logged.
  - A snapshot never launches iTerm (the AppleScript is wrapped in `if application id … is running`).
  - "Sticky" IDs: if a pane had an agent ID (or an allowlisted command that the config still
    allows) within the last 2 minutes and now only shows a shell (same pane by iTerm unique ID),
    the ID is kept. This typically happens during shutdown, when the system kills agents before
    iTerm.
  - Within one iTerm instance, a snapshot with agents (or allowlisted commands) is not replaced by
    one without any until that state has lasted at least 10 minutes. After you close all agents on
    purpose, days-old sessions therefore do not come back.
  - Writes use a temp file, `fsync`, and `os.replace`. Every external command has a 20 s timeout.
  - Snapshot and restore exclude each other with `flock`. Snapshots are skipped during a restore.
- **Window restore:** `open -b com.googlecode.iterm2`, then wait up to about 30 s for iTerm to answer
  `count windows`. For each window: `create window with profile …`, `set bounds`, `write text` into
  the session, `split vertically` for more panes, `create tab` for more tabs, then `select` the
  original tab and apply `bounds` again.

## Troubleshooting

- **`snapshot.log` reports `-1743` or "Not authorized to send Apple events":** see step 5 of the
  installation (Automation). The old snapshot is kept in the meantime.
- **Nothing is being saved:** run `cat ~/.local/state/iterm-restore/launchd-snapshot.err.log` and
  `launchctl print gui/$(id -u)/local.iterm-restore.snapshot | grep -E 'state|last exit'`.
- **Nothing opened after a restart:** run `tail ~/.local/state/iterm-restore/restore.log`. The reason
  is logged (for example "snapshot is newer than boot"). Restore manually with `iterm-restore`.
- **Duplicate windows opened:** iTerm restored its own windows next to the ones iterm-restore
  opened. You recognize them by plain shells in the same directories as your restored tabs, often
  in smaller windows. `restore.log` then lists only the tabs from the snapshot, while the next
  `snapshot.log` line reports more windows. Check the Window restoration policy with
  `defaults read com.googlecode.iterm2 OpenNoWindowsAtStartup` and set it as in step 2 of the
  installation. `NoSyncIgnoreSystemWindowRestoration = 1` in iTerm's preferences means iTerm
  restores windows even when macOS window restoration is off, so the macOS setting does not help.
  The extra windows run nothing and can be closed.
- **Codex opened the picker instead of the conversation:** the ID could not be determined with
  confidence (`confidence: low` in the snapshot). To make it reliable, start Codex as
  `codex resume <id>`, or wait until Codex writes its logs.
- **`claude` or `codex` command not found:** commands are typed into a login shell, so `~/.zshrc` is
  loaded. Check `PATH` there.
- **See the exact AppleScript without running it:** `iterm-restore --dry-run -v`.

## Uninstall

```sh
cd ~/projects/iterm-restore
./uninstall.sh --dry-run     # show what would happen
./uninstall.sh               # boot out the agents, delete plists, the app, and our symlinks, keep state
./uninstall.sh --purge       # also delete ~/.local/state/iterm-restore (snapshots, logs)
```

The script is idempotent. Files that do not belong to the tool (for example a different
`~/.local/bin/iterm-snapshot` or `*.bak-*` backups) are left in place and listed.

Then, manually:

1. iTerm2 → Settings → General → Startup → Window restoration policy → set it back to the original
   value (for example "Use System Window Restoration Setting").
2. Optionally remove the permission in System Settings → Privacy & Security → Automation
   (`python3` → iTerm).

## Development and tests

[![CI](https://github.com/FilipMessa/iterm-restore/actions/workflows/ci.yml/badge.svg)](https://github.com/FilipMessa/iterm-restore/actions/workflows/ci.yml)

```sh
python3 -m unittest discover -s tests -v
bash -n install.sh && bash -n uninstall.sh
```

The tests do not touch iTerm, `~/.claude`, `~/.codex`, or LaunchAgents. They cover `ps` and argv
parsing, flag removal, the Codex heuristic on temporary SQLite fixtures, rotation, sticky IDs and
the guard, history, plan deduplication and idempotency, config loading and allowlisted command
restore (matching, quoting, idempotency, dry-run output), and AppleScript escaping.

For manual experiments away from real state, set `ITERM_RESTORE_STATE_DIR=/some/tmp/dir`. The
`CLAUDE_CONFIG_DIR` and `CODEX_HOME` environment variables change where Claude and Codex data is
read from.

## License

[MIT](LICENSE)
