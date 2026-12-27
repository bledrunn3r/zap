#!/bin/bash
# ZAP hardware diagnostic for DDC/CI input switching via m1ddc.
#
# Default mode is READ-ONLY: it enumerates displays and reads the current input.
# The switch test (--switch-to) CHANGES THE MONITOR INPUT: the Mac screen will
# disappear until the script switches back. Keep the monitor OSD within reach to
# recover manually if the return command does not reach the display.
#
# Usage:
#   scripts/diagnose.sh --display serial=XXXXXXX
#   scripts/diagnose.sh --display serial=XXXXXXX --switch-to 27 [--return-to 15] \
#       [--return-after 5] [--yes]
#
# Every m1ddc call is recorded with exit status, stdout, stderr and duration.
# A successful exit status does NOT prove a physical switch: note what the
# screen actually shows.

set -u

M1DDC="${M1DDC:-}"
DISPLAY_SEL=""
SWITCH_TO=""
RETURN_TO=""
RETURN_AFTER=5
ASSUME_YES=0
LOG_DIR="${ZAP_LOG_DIR:-$HOME/Library/Logs/zap}"

usage() { sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; }

die() { echo "error: $*" >&2; exit 2; }

is_uint16() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && [ "$1" -le 65535 ]; }

while [ $# -gt 0 ]; do
  case "$1" in
    --display) DISPLAY_SEL="${2:-}"; shift 2 ;;
    --switch-to) SWITCH_TO="${2:-}"; shift 2 ;;
    --return-to) RETURN_TO="${2:-}"; shift 2 ;;
    --return-after) RETURN_AFTER="${2:-}"; shift 2 ;;
    --yes) ASSUME_YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1 (see --help)" ;;
  esac
done

# Resolve m1ddc explicitly (launchd/ssh PATH may be minimal).
if [ -z "$M1DDC" ]; then
  for c in "$(command -v m1ddc 2>/dev/null)" /opt/homebrew/bin/m1ddc /usr/local/bin/m1ddc; do
    if [ -n "$c" ] && [ -x "$c" ]; then M1DDC="$c"; break; fi
  done
fi
[ -n "$M1DDC" ] && [ -x "$M1DDC" ] || die "m1ddc not found. Install with: brew install m1ddc"

[ -n "$SWITCH_TO" ] && { is_uint16 "$SWITCH_TO" || die "--switch-to must be an integer 0..65535"; }
[ -n "$RETURN_TO" ] && { is_uint16 "$RETURN_TO" || die "--return-to must be an integer 0..65535"; }
[[ "$RETURN_AFTER" =~ ^[0-9]{1,3}$ ]] && [ "$RETURN_AFTER" -ge 1 ] && [ "$RETURN_AFTER" -le 120 ] \
  || die "--return-after must be 1..120 seconds"
if [ -n "$DISPLAY_SEL" ]; then
  [[ "$DISPLAY_SEL" =~ ^[A-Za-z]+=[A-Za-z0-9:._-]+$|^[0-9]$ ]] || die "invalid --display selector"
fi

mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/diagnose-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1

now_ms() { perl -MTime::HiRes=time -e 'printf "%d\n", time*1000'; }
ts() { date +%Y-%m-%dT%H:%M:%S%z; }

LAST_RC=0
LAST_OUT=""
# run <label> <m1ddc args...>  -- records exit, stdout, stderr, duration
run() {
  local label="$1"; shift
  local errf; errf="$(mktemp)"
  local t0 t1
  t0=$(now_ms)
  LAST_OUT="$("$M1DDC" "$@" 2>"$errf")"
  LAST_RC=$?
  t1=$(now_ms)
  printf '[%s] %-22s rc=%d dur=%dms cmd=m1ddc %s\n' "$(ts)" "$label" "$LAST_RC" "$((t1 - t0))" "$*"
  [ -n "$LAST_OUT" ] && printf '    stdout: %s\n' "$LAST_OUT" | sed '2,$s/^/            /'
  [ -s "$errf" ] && sed 's/^/    stderr: /' "$errf"
  rm -f "$errf"
  return "$LAST_RC"
}

sel_args() { [ -n "$DISPLAY_SEL" ] && printf 'display\n%s\n' "$DISPLAY_SEL"; }

# read_input -> prints raw value and low byte, sets READ_VALUE (low byte) or empty
READ_VALUE=""
read_input() {
  READ_VALUE=""
  # shellcheck disable=SC2046
  if run "$1" $(sel_args) get input && [[ "$LAST_OUT" =~ ^[0-9]+$ ]]; then
    READ_VALUE=$((LAST_OUT & 0xFF))
    printf '    input raw=%s (0x%04X) low-byte=%d (0x%02X)\n' "$LAST_OUT" "$LAST_OUT" "$READ_VALUE" "$READ_VALUE"
  fi
}

echo "== ZAP diagnostic $(ts)"
echo "log:    $LOG"
echo "host:   $(sw_vers -productName) $(sw_vers -productVersion) ($(sw_vers -buildVersion)) $(uname -m)"
echo "m1ddc:  $M1DDC ($(command -v brew >/dev/null && brew list --versions m1ddc 2>/dev/null || echo 'version unknown'))"
echo "select: ${DISPLAY_SEL:-<none>}"
echo

echo "== Enumeration"
run "display list detailed" display list detailed
run "display list all" display list all detailed
echo

if [ -z "$DISPLAY_SEL" ]; then
  echo "No --display selector given. Pick a stable identifier above (e.g. serial=...)"
  echo "and re-run with --display. Refusing to guess the target display."
  exit 1
fi

echo "== Read-only checks"
read_input "get input #1"
read_input "get input #2"
ORIGINAL="$READ_VALUE"
# shellcheck disable=SC2046
run "get luminance" $(sel_args) get luminance
echo

if [ -z "$SWITCH_TO" ]; then
  echo "Read-only diagnostic complete. Readback: $([ -n "$ORIGINAL" ] && echo "supported (low byte $ORIGINAL)" || echo 'FAILED')"
  exit 0
fi

# ---- Switch test ----
TARGET_RETURN="${RETURN_TO:-$ORIGINAL}"
[ -n "$TARGET_RETURN" ] || die "could not read current input; pass --return-to explicitly"

echo "== SWITCH TEST"
echo "!! This will switch the monitor to input $SWITCH_TO, wait ${RETURN_AFTER}s, then"
echo "!! command a return to input $TARGET_RETURN. The Mac screen will go away meanwhile."
echo "!! If it does not come back, use the monitor's OSD (Input Source) to recover."
if [ "$ASSUME_YES" -ne 1 ]; then
  printf 'Type YES to continue: '
  read -r answer
  [ "$answer" = "YES" ] || { echo "aborted"; exit 1; }
fi

# shellcheck disable=SC2046
run "set input (go)" $(sel_args) set input "$SWITCH_TO"
GO_RC=$LAST_RC
sleep 1
read_input "readback after go"
AFTER_GO="$READ_VALUE"
run "enumeration after go" display list
sleep "$RETURN_AFTER"

RET_RC=1
for attempt in 1 2 3; do
  # shellcheck disable=SC2046
  run "set input (return #$attempt)" $(sel_args) set input "$TARGET_RETURN" && { RET_RC=0; break; }
  echo "    return attempt $attempt failed; retrying in 2s (diagnostic recovery only)"
  sleep 2
done
sleep 1
read_input "readback after return"
AFTER_RET="$READ_VALUE"
run "enumeration after return" display list
echo

echo "== Summary"
echo "go:     set $SWITCH_TO rc=$GO_RC, readback low-byte=${AFTER_GO:-<failed>}"
echo "return: set $TARGET_RETURN rc=$RET_RC, readback low-byte=${AFTER_RET:-<failed>}"
echo "Exit codes only show what m1ddc accepted. Record what the screen ACTUALLY showed"
echo "in docs/hardware-validation.md."
