#!/bin/sh
# Install (or remove) the bell's user LaunchAgent. Run as the owner, not with sudo:
#   sh deploy/bell/install.sh            # install or update, start now
#   sh deploy/bell/install.sh --remove   # stop and remove
# Runbook: deploy/bell/README.md. Spec: docs/superpowers/specs/2026-12-19-huly-bell-design.md §8.
set -eu
LABEL=com.darkfactory.bell
HERE=$(cd "$(dirname "$0")" && pwd)
DEVTOOLS=$(cd "$HERE/../.." && pwd)
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
[ "$(id -u)" -ne 0 ] || { echo "run as the owner, not root" >&2; exit 1; }

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if [ "${1:-}" = "--remove" ]; then
    rm -f "$PLIST"
    echo "removed $LABEL"
    exit 0
fi

PYTHON=${BELL_PYTHON:-$(command -v python3)}
TRACKER_CMD=${BELL_TRACKER_CMD:-$HOME/.config/huly/huly-mcp-bell.sh}
LOG="$HOME/.local/state/darkfactory/bell/bell.log"
for f in "$PYTHON" "$TRACKER_CMD"; do
    [ -x "$f" ] || { echo "not executable: $f" >&2; exit 1; }
done
[ -r "$HOME/.config/darkfactory/bell/bell.toml" ] || {
    echo "missing ~/.config/darkfactory/bell/bell.toml" >&2; exit 1; }
mkdir -p "$(dirname "$LOG")" "$(dirname "$PLIST")"
sed -e "s#@PYTHON@#$PYTHON#g" -e "s#@DEVTOOLS@#$DEVTOOLS#g" \
    -e "s#@TRACKER_CMD@#$TRACKER_CMD#g" -e "s#@LOG@#$LOG#g" \
    "$HERE/$LABEL.plist.in" > "$PLIST"
plutil -lint -s "$PLIST"
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "installed $LABEL: every 5 min, log $LOG"
