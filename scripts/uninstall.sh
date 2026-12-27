#!/bin/bash
# Remove the ZAP LaunchAgent and virtual environment.
#
#   scripts/uninstall.sh            keep config, token and logs
#   scripts/uninstall.sh --purge    also delete ~/.config/zap and ~/Library/Logs/zap
#
# Never touches m1ddc, Homebrew or the monitor settings.
set -euo pipefail

LABEL="com.zap.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PREFIX="$HOME/.local/share/zap"
CONF_DIR="$HOME/.config/zap"
LOG_DIR="$HOME/Library/Logs/zap"
PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null && echo "==> service stopped" || true
[ -f "$PLIST" ] && rm -f "$PLIST" && echo "==> removed $PLIST"
[ -d "$PREFIX" ] && rm -rf "$PREFIX" && echo "==> removed $PREFIX"

if [ "$PURGE" -eq 1 ]; then
  rm -rf "$CONF_DIR" "$LOG_DIR"
  echo "==> removed $CONF_DIR and $LOG_DIR"
else
  echo "kept: $CONF_DIR (config + token) and $LOG_DIR. Use --purge to delete them."
fi
