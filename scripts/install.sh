#!/bin/bash
# Install ZAP as a per-user LaunchAgent (no root).
#
#   scripts/install.sh [--display serial=XXXXXXX] [--python /path/to/python3.x] [--flic] [--no-start]
#
#   --flic  also build the ZapFlic.app launcher and the com.zap.flic bridge agent
#
# Re-runnable: keeps an existing config and token, refreshes the venv and plist.
#   venv:    ~/.local/share/zap/venv
#   config:  ~/.config/zap/zap.toml      token: ~/.config/zap/token (chmod 600)
#   logs:    ~/Library/Logs/zap/
#   agents:  ~/Library/LaunchAgents/com.zap.server.plist (+ com.zap.flic.plist)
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
FLIC_LABEL="com.zap.flic"
FLIC_PLIST="$HOME/Library/LaunchAgents/$FLIC_LABEL.plist"

DISPLAY_SEL=""
PYTHON=""
START=1
FLIC=0

while [ $# -gt 0 ]; do
  case "$1" in
    --display) DISPLAY_SEL="${2:-}"; shift 2 ;;
    --python) PYTHON="${2:-}"; shift 2 ;;
    --no-start) START=0; shift ;;
    --flic) FLIC=1; shift ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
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

# --- LaunchAgents ------------------------------------------------------------
render_plist() {  # template output then KEY=VALUE pairs
  local tpl="$1" out="$2"; shift 2
  "$VENV/bin/python" - "$tpl" "$out" "$@" <<'EOF'
import sys
from xml.sax.saxutils import escape
tpl, out, *pairs = sys.argv[1:]
text = open(tpl, encoding="utf-8").read()
for pair in pairs:
    key, _, value = pair.partition("=")
    text = text.replace(f"@{key}@", escape(value))
assert "@" not in text.split("-->")[-1], "unreplaced placeholder"
open(out, "w", encoding="utf-8").write(text)
EOF
  /usr/bin/plutil -lint "$out" >/dev/null
}

restart_agent() {  # label plist
  local label="$1" plist="$2"
  if launchctl print "$DOMAIN/$label" >/dev/null 2>&1; then
    launchctl bootout "$DOMAIN/$label" 2>/dev/null || true
    # bootout is asynchronous: wait until the job is gone before bootstrapping.
    for _ in $(seq 1 20); do
      launchctl print "$DOMAIN/$label" >/dev/null 2>&1 || break
      sleep 0.5
    done
  fi
  launchctl bootstrap "$DOMAIN" "$plist"
  launchctl kickstart -k "$DOMAIN/$label"
}

# --- zap-display helper (Mac resolution while PBP is on) -----------------------
HELPER="$PREFIX/bin/zap-display"
HELPER_SRC="$REPO/helpers/zap-display/main.swift"
HELPER_HASH="$(shasum -a 256 "$HELPER_SRC" | cut -d' ' -f1)"
if [ -x "$HELPER" ] && [ "$(cat "$PREFIX/bin/.zap-display.sha256" 2>/dev/null)" = "$HELPER_HASH" ]; then
  say "zap-display helper up to date"
elif command -v swiftc >/dev/null; then
  mkdir -p "$PREFIX/bin"
  swiftc -O -o "$HELPER" "$HELPER_SRC"
  codesign --force --sign - "$HELPER" >/dev/null 2>&1 || echo "warning: ad-hoc codesign failed"
  echo "$HELPER_HASH" > "$PREFIX/bin/.zap-display.sha256"
  say "built $HELPER"
else
  echo "warning: swiftc not found; PBP will not change the Mac resolution (xcode-select --install)"
fi

mkdir -p "$(dirname "$PLIST")"
render_plist "$REPO/launchd/com.zap.server.plist.template" "$PLIST" \
  "ZAP_BIN=$VENV/bin/zap" "CONFIG=$CONF" "LOG_DIR=$LOG_DIR" "WORKDIR=$PREFIX"
say "LaunchAgent: $PLIST"

if [ "$START" -eq 1 ]; then
  restart_agent "$LABEL" "$PLIST"
  sleep 2
  if "$VENV/bin/zap" --config "$CONF" status >/dev/null 2>&1; then
    say "service running"
  else
    echo "warning: service not answering yet; check $LOG_DIR/launchd.err.log and zap.log"
  fi
fi

# --- Flic 2 bridge (optional) --------------------------------------------------
if [ "$FLIC" -eq 1 ]; then
  APP="$PREFIX/ZapFlic.app"
  SRC_HASH="$(cat "$REPO/launchd/ZapFlic/main.swift" "$REPO/launchd/ZapFlic/Info.plist" \
    | shasum -a 256 | cut -d' ' -f1)"
  # Rebuild only when the launcher changed: a new binary makes macOS ask for Bluetooth again.
  if [ "$(cat "$APP/Contents/Resources/source.sha256" 2>/dev/null || true)" != "$SRC_HASH" ]; then
    command -v swiftc >/dev/null || fail "swiftc not found. Install the Command Line Tools: xcode-select --install"
    say "building $APP"
    rm -rf "$APP"
    mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
    cp "$REPO/launchd/ZapFlic/Info.plist" "$APP/Contents/Info.plist"
    swiftc -O -o "$APP/Contents/MacOS/ZapFlic" "$REPO/launchd/ZapFlic/main.swift"
    echo "$SRC_HASH" > "$APP/Contents/Resources/source.sha256"
    codesign --force --sign - "$APP" >/dev/null 2>&1 || echo "warning: ad-hoc codesign failed"
  else
    say "launcher up to date: $APP"
  fi
  render_plist "$REPO/launchd/com.zap.flic.plist.template" "$FLIC_PLIST" \
    "LAUNCHER=$APP/Contents/MacOS/ZapFlic" "ZAP_BIN=$VENV/bin/zap" "CONFIG=$CONF" \
    "LOG_DIR=$LOG_DIR" "WORKDIR=$PREFIX"
  say "LaunchAgent: $FLIC_PLIST"
  if ! "$VENV/bin/zap" --config "$CONF" flic status >/dev/null 2>&1; then
    echo "No Flic pairing yet. Hold the button 6+ s and run:"
    echo "  $VENV/bin/zap --config $CONF flic pair"
    echo "then re-run: scripts/install.sh --flic"
  elif [ "$START" -eq 1 ]; then
    restart_agent "$FLIC_LABEL" "$FLIC_PLIST"
    say "Flic bridge started (macOS may ask once to allow Bluetooth for \"ZAP Flic\")"
  fi
fi

cat <<EOF

Done. Next steps:
  $VENV/bin/zap --config $CONF doctor
  $VENV/bin/zap --config $CONF status
  Optional: add $VENV/bin to your PATH to type just "zap".
EOF
