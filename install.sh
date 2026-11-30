#!/bin/bash
# Install iterm-restore: symlink CLIs into ~/.local/bin, generate LaunchAgents, load them.
# Idempotent: safe to run repeatedly. Use --dry-run to only print what would happen.
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run|-n) DRY_RUN=1 ;;
    -h|--help)
      echo "Usage: $0 [--dry-run]"
      exit 0 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BIN_DIR="$HOME/.local/bin"
STATE_DIR="$HOME/.local/state/iterm-restore"
AGENTS_DIR="$HOME/Library/LaunchAgents"
LABEL_PREFIX="local.iterm-restore"
PYTHON="/usr/bin/python3"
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

# --- checks -----------------------------------------------------------------
[ "$(uname -s)" = "Darwin" ] || { say "Only macOS is supported." >&2; exit 1; }
[ -x "$PYTHON" ] || { say "Missing $PYTHON (install Xcode Command Line Tools)." >&2; exit 1; }
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || { say "Python 3.9+ is required." >&2; exit 1; }
[ -d /Applications/iTerm.app ] || say "Warning: /Applications/iTerm.app not found."
case "$HOME" in
  *'&'*|*'<'*|*'>'*|*'|'*) say "Unsupported characters in \$HOME: $HOME" >&2; exit 1 ;;
esac

say "Project:   $PROJECT_DIR"
say "Binaries:  $BIN_DIR"
say "State:     $STATE_DIR"
say "Agents:    $AGENTS_DIR/$LABEL_PREFIX.{snapshot,restore,menubar}.plist"
if [ "$DRY_RUN" -eq 1 ]; then say "(dry-run: nothing will be changed)"; fi

# --- directories --------------------------------------------------------------
say "1) Directories"
for d in "$BIN_DIR" "$STATE_DIR" "$AGENTS_DIR"; do
  [ -d "$d" ] || run mkdir -p "$d"
done

# --- binaries ---------------------------------------------------------------------
say "2) Symlinks in $BIN_DIR"
for name in iterm-snapshot iterm-restore; do
  src="$PROJECT_DIR/bin/$name"
  dst="$BIN_DIR/$name"
  [ -x "$src" ] || run chmod +x "$src"
  if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$src" ]; then
    say "  = $dst already points to $src"
    continue
  fi
  if [ -e "$dst" ] || [ -L "$dst" ]; then
    backup="$dst.bak-$(date +%Y%m%d-%H%M%S)"
    say "  ! $dst exists and is not our symlink -> backing it up to $backup"
    run mv "$dst" "$backup"
  fi
  run ln -s "$src" "$dst"
done

# --- LaunchAgents -----------------------------------------------------------------
say "3) LaunchAgents"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
for kind in snapshot restore; do
  label="$LABEL_PREFIX.$kind"
  tmpl="$PROJECT_DIR/launchd/$kind.plist.template"
  out="$TMP_DIR/$label.plist"
  dst="$AGENTS_DIR/$label.plist"
  sed -e "s|@LABEL_PREFIX@|$LABEL_PREFIX|g" \
      -e "s|@PYTHON@|$PYTHON|g" \
      -e "s|@BIN_DIR@|$BIN_DIR|g" \
      -e "s|@STATE_DIR@|$STATE_DIR|g" "$tmpl" > "$out"
  plutil -lint "$out" >/dev/null || { say "Generated plist is invalid: $out" >&2; exit 1; }

  loaded=0
  launchctl print "$GUI_DOMAIN/$label" >/dev/null 2>&1 && loaded=1
  if [ -f "$dst" ] && cmp -s "$out" "$dst" && [ "$loaded" -eq 1 ]; then
    say "  = $label is up to date and loaded"
    continue
  fi
  if [ "$loaded" -eq 1 ]; then
    run launchctl bootout "$GUI_DOMAIN/$label" || true
  fi
  run cp "$out" "$dst"
  run chmod 644 "$dst"
  if grep -Eq "\"$label\" => (disabled|true)" <<<"$(launchctl print-disabled "$GUI_DOMAIN" 2>/dev/null || true)"; then
    say "  = $label is turned off, not loading it"
    continue
  fi
  # RunAtLoad of the restore agent is safe: it only acts after a reboot, once per snapshot,
  # and skips sessions that are already running.
  run launchctl bootstrap "$GUI_DOMAIN" "$dst"
done

# --- menu bar app -----------------------------------------------------------------
say "4) Menu bar app"
APP_DIR="$HOME/Applications/iTerm Restore.app"
APP_EXECUTABLE="$APP_DIR/Contents/MacOS/iterm-restore-menubar"
APP_ID="local.iterm-restore.menubar"
MENUBAR_LABEL="$LABEL_PREFIX.menubar"

ours_or_absent() {
  [ ! -e "$APP_DIR" ] || [ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$APP_DIR/Contents/Info.plist" 2>/dev/null)" = "$APP_ID" ]
}

build_app() {
  local stage="$TMP_DIR/iTerm Restore.app"
  run mkdir -p "$stage/Contents/MacOS" "$HOME/Applications" &&
    run cp "$PROJECT_DIR/menubar/Info.plist" "$stage/Contents/Info.plist" &&
    run xcrun swiftc -O -framework AppKit "$PROJECT_DIR/menubar/main.swift" -o "$stage/Contents/MacOS/iterm-restore-menubar" &&
    run codesign --force --sign - "$stage" &&
    run rm -rf "$APP_DIR" &&
    run mv "$stage" "$APP_DIR"
}

if ! xcrun --find swiftc >/dev/null 2>&1; then
  say "  ! swiftc not found, skipping the menu bar app (install Xcode Command Line Tools and run this again)"
elif ! ours_or_absent; then
  say "  ! $APP_DIR exists and is not ours, leaving it and skipping the menu bar app"
else
  needs_build=0
  if [ ! -x "$APP_EXECUTABLE" ] || [ "$PROJECT_DIR/menubar/main.swift" -nt "$APP_EXECUTABLE" ] \
     || [ "$PROJECT_DIR/menubar/Info.plist" -nt "$APP_EXECUTABLE" ]; then
    needs_build=1
  fi
  dst="$AGENTS_DIR/$MENUBAR_LABEL.plist"
  out="$TMP_DIR/$MENUBAR_LABEL.plist"
  sed -e "s|@LABEL_PREFIX@|$LABEL_PREFIX|g" \
      -e "s|@APP_EXECUTABLE@|$APP_EXECUTABLE|g" \
      -e "s|@STATE_DIR@|$STATE_DIR|g" "$PROJECT_DIR/launchd/menubar.plist.template" > "$out"
  plutil -lint "$out" >/dev/null || { say "Generated plist is invalid: $out" >&2; exit 1; }
  loaded=0
  launchctl print "$GUI_DOMAIN/$MENUBAR_LABEL" >/dev/null 2>&1 && loaded=1
  if [ "$needs_build" -eq 0 ] && [ -f "$dst" ] && cmp -s "$out" "$dst" && [ "$loaded" -eq 1 ]; then
    say "  = menu bar app is up to date and loaded"
  else
    if [ "$loaded" -eq 1 ]; then
      run launchctl bootout "$GUI_DOMAIN/$MENUBAR_LABEL" || true
    fi
    if [ "$needs_build" -eq 0 ] || build_app; then
      run cp "$out" "$dst"
      run chmod 644 "$dst"
      run launchctl bootstrap "$GUI_DOMAIN" "$dst"
    else
      say "  ! could not build the menu bar app, continuing without it"
    fi
  fi
fi

say ""
say "Done. Next steps (see README.md):"
say "  - iTerm2 -> Settings -> General -> Startup -> Window restoration policy: \"Don't Open Any Windows\""
say "  - Approve Automation for iTerm: launchctl kickstart -k $GUI_DOMAIN/$LABEL_PREFIX.snapshot"
say "    then check: tail $STATE_DIR/snapshot.log"
say "  - Check agents: launchctl list | grep iterm-restore"
say "  - Preview a restore: iterm-restore --dry-run"
