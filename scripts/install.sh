#!/bin/bash
# Install ZAP as a per-user LaunchAgent (no root).
#
#   scripts/install.sh [--display serial=XXXXXXX] [--python /path/to/python3.x] [--no-start]
#
# Re-runnable: keeps an existing config and token, refreshes the venv and plist.
#   venv:    ~/.local/share/zap/venv
#   config:  ~/.config/zap/zap.toml      token: ~/.config/zap/token (chmod 600)
#   logs:    ~/Library/Logs/zap/
#   agent:   ~/Library/LaunchAgents/com.zap.server.plist
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX="$HOME/.local/share/zap"
VENV="$PREFIX/venv"
CONF_DIR="$HOME/.config/zap"
CONF="$CONF_DIR/zap.toml"
TOKEN_FILE="$CONF_DIR/token"
LOG_DIR="$HOME/Library/Logs/zap"
LABEL="com.zap.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

DISPLAY_SEL=""
PYTHON=""
START=1

while [ $# -gt 0 ]; do
  case "$1" in
    --display) DISPLAY_SEL="${2:-}"; shift 2 ;;
    --python) PYTHON="${2:-}"; shift 2 ;;
    --no-start) START=0; shift ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

say() { printf '==> %s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

# --- prerequisites -----------------------------------------------------------
[ "$(uname -s)" = "Darwin" ] || fail "macOS only"
[ "$(uname -m)" = "arm64" ] || echo "warning: m1ddc targets Apple Silicon; this Mac is $(uname -m)"
[ "$(id -u)" -ne 0 ] || fail "do not run as root: ZAP is a per-user LaunchAgent"

py_ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; }
if [ -z "$PYTHON" ]; then
  for c in /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.11 \
           "$(command -v python3 || true)"; do
    if [ -n "$c" ] && [ -x "$c" ] && py_ok "$c"; then PYTHON="$c"; break; fi
  done
fi
[ -n "$PYTHON" ] && py_ok "$PYTHON" || fail "Python >= 3.11 not found. Install: brew install python@3.12"
say "Python: $PYTHON ($("$PYTHON" --version 2>&1))"

M1DDC=""
for c in /opt/homebrew/bin/m1ddc /usr/local/bin/m1ddc "$(command -v m1ddc || true)"; do
  if [ -n "$c" ] && [ -x "$c" ]; then M1DDC="$c"; break; fi
done
if [ -z "$M1DDC" ]; then
  cat >&2 <<'EOF'
error: m1ddc not found.
  Install Homebrew (https://brew.sh) if needed, then:  brew install m1ddc
  Then re-run this script.
EOF
  exit 1
fi
say "m1ddc: $M1DDC"

if [ -n "$DISPLAY_SEL" ] && ! [[ "$DISPLAY_SEL" =~ ^(serial|uuid|edid|id)=[A-Za-z0-9._:-]+$ ]]; then
  fail "--display must look like serial=XXXXXXX"
fi

# --- venv --------------------------------------------------------------------
say "virtual environment: $VENV"
mkdir -p "$PREFIX"
[ -x "$VENV/bin/python" ] || "$PYTHON" -m venv "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pip
"$VENV/bin/python" -m pip install --quiet -r "$REPO/requirements.lock"
"$VENV/bin/python" -m pip install --quiet --no-deps --force-reinstall "$REPO"

# --- config & token ----------------------------------------------------------
mkdir -p "$CONF_DIR" "$LOG_DIR"
chmod 700 "$CONF_DIR"
if [ ! -f "$CONF" ]; then
  say "creating $CONF from example"
  "$VENV/bin/python" - "$REPO/config/zap.example.toml" "$CONF" "$M1DDC" <<'EOF'
import sys
src, dst, m1ddc = sys.argv[1:]
text = open(src, encoding="utf-8").read()
text = text.replace('m1ddc_path = "/opt/homebrew/bin/m1ddc"', f'm1ddc_path = "{m1ddc}"')
open(dst, "w", encoding="utf-8").write(text)
EOF
  chmod 600 "$CONF"
else
  say "keeping existing $CONF"
fi
if [ -n "$DISPLAY_SEL" ]; then
  if grep -q 'REPLACE_WITH_DISCOVERED_ID' "$CONF"; then
    say "setting display identifier: $DISPLAY_SEL"
    /usr/bin/sed -i '' "s|REPLACE_WITH_DISCOVERED_ID|$DISPLAY_SEL|" "$CONF"
  else
    echo "note: $CONF already has an identifier; --display ignored (edit the file to change it)"
  fi
fi
if [ ! -f "$TOKEN_FILE" ]; then
  say "generating token in $TOKEN_FILE"
  (umask 077; "$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))' > "$TOKEN_FILE")
fi
chmod 600 "$TOKEN_FILE"

if ! "$VENV/bin/zap" --config "$CONF" check-config; then
  echo
  echo "Configuration is not valid yet; the LaunchAgent was NOT started."
  echo "Displays seen by m1ddc:"
  "$M1DDC" display list detailed | grep -E '^\[|AN Serial|System UUID' || true
  echo
  echo "Edit $CONF (or re-run with --display serial=...), then re-run this script."
  exit 1
fi

# --- LaunchAgent -------------------------------------------------------------
mkdir -p "$(dirname "$PLIST")"
"$VENV/bin/python" - "$REPO/launchd/com.zap.server.plist.template" "$PLIST" \
  "$VENV/bin/zap" "$CONF" "$LOG_DIR" "$PREFIX" <<'EOF'
import sys
from xml.sax.saxutils import escape
tpl, out, zap_bin, conf, log_dir, workdir = sys.argv[1:]
text = open(tpl, encoding="utf-8").read()
for k, v in {"@ZAP_BIN@": zap_bin, "@CONFIG@": conf, "@LOG_DIR@": log_dir,
             "@WORKDIR@": workdir}.items():
    text = text.replace(k, escape(v))
assert "@" not in text.split("-->")[-1], "unreplaced placeholder"
open(out, "w", encoding="utf-8").write(text)
EOF
/usr/bin/plutil -lint "$PLIST" >/dev/null
say "LaunchAgent: $PLIST"

if [ "$START" -eq 1 ]; then
  if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    # bootout is asynchronous: wait until the job is gone before bootstrapping.
    for _ in $(seq 1 20); do
      launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
      sleep 0.5
    done
  fi
  launchctl bootstrap "$DOMAIN" "$PLIST"
  launchctl kickstart -k "$DOMAIN/$LABEL"
  sleep 2
  if "$VENV/bin/zap" --config "$CONF" status >/dev/null 2>&1; then
    say "service running"
  else
    echo "warning: service not answering yet; check $LOG_DIR/launchd.err.log and zap.log"
  fi
fi

cat <<EOF

Done. Next steps:
  $VENV/bin/zap --config $CONF doctor
  $VENV/bin/zap --config $CONF status
  Optional: add $VENV/bin to your PATH to type just "zap".
  Token (for the Flic/curl): cat $TOKEN_FILE
EOF
