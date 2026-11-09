#!/bin/bash
# Uninstall iterm-restore: unload LaunchAgents, remove plists and our symlinks.
# State in ~/.local/state/iterm-restore is removed only with --purge. Idempotent.
set -euo pipefail

DRY_RUN=0
PURGE=0
for arg in "$@"; do
  case "$arg" in
    --dry-run|-n) DRY_RUN=1 ;;
    --purge) PURGE=1 ;;
    -h|--help)
      echo "Usage: $0 [--dry-run] [--purge]"
      exit 0 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BIN_DIR="$HOME/.local/bin"
STATE_DIR="$HOME/.local/state/iterm-restore"
AGENTS_DIR="$HOME/Library/LaunchAgents"
LABEL_PREFIX="local.iterm-restore"
GUI_DOMAIN="gui/$(id -u)"

say() { printf '%s\n' "$*"; }
run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    say "  [dry-run] $*"
  else
    say "  + $*"
    "$@"
  fi
}

if [ "$DRY_RUN" -eq 1 ]; then say "(dry-run: nothing will be changed)"; fi

say "1) LaunchAgents"
for kind in snapshot restore menubar; do
  label="$LABEL_PREFIX.$kind"
  run launchctl enable "$GUI_DOMAIN/$label" || true  # clear a Turn Off override
  if launchctl print "$GUI_DOMAIN/$label" >/dev/null 2>&1; then
    run launchctl bootout "$GUI_DOMAIN/$label" || true
  else
    say "  = $label is not loaded"
  fi
  plist="$AGENTS_DIR/$label.plist"
  if [ -f "$plist" ]; then
    run rm -f "$plist"
  else
    say "  = $plist does not exist"
  fi
done

APP_DIR="$HOME/Applications/iTerm Restore.app"
if [ -d "$APP_DIR" ]; then
  if [ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$APP_DIR/Contents/Info.plist" 2>/dev/null)" = "local.iterm-restore.menubar" ]; then
    run rm -rf "$APP_DIR"
  else
    say "  ! $APP_DIR is not ours, leaving it"
  fi
fi

say "2) Symlinks"
for name in iterm-snapshot iterm-restore; do
  dst="$BIN_DIR/$name"
  if [ -L "$dst" ]; then
    target="$(readlink "$dst")"
    if [ "$target" = "$PROJECT_DIR/bin/$name" ]; then
      run rm -f "$dst"
    else
      say "  ! $dst points elsewhere ($target), leaving it"
    fi
  elif [ -e "$dst" ]; then
    say "  ! $dst is a regular file (not installed by us), leaving it"
  else
    say "  = $dst does not exist"
  fi
  for bak in "$dst".bak-*; do
    if [ -e "$bak" ]; then say "  i backup of the previous file remains: $bak"; fi
  done
done

say "3) State ($STATE_DIR)"
if [ "$PURGE" -eq 1 ]; then
  if [ -d "$STATE_DIR" ]; then
    run rm -rf "$STATE_DIR"
  else
    say "  = does not exist"
  fi
else
  say "  = kept (use --purge to delete snapshots and logs)"
fi

say ""
say "Manual steps:"
say "  - iTerm2 -> Settings -> General -> Startup -> Window restoration policy: set it back"
say "    (e.g. \"Use System Window Restoration Setting\")."
say "  - Optionally remove the Automation permission in System Settings -> Privacy & Security -> Automation."
