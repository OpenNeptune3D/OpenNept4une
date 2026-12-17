#!/usr/bin/env bash
# Purpose: Robust power-loss monitor with correct v1/v2 semantics and debounce.

set -euo pipefail

# ===== Configuration =====
DEBUG="${DEBUG:-false}"
CHIP="${CHIP:-gpiochip1}"
LINE_SUPERCAP="${LINE_SUPERCAP:-21}"
LINE_PWRLOSS="${LINE_PWRLOSS:-10}"   # rising = loss
LINE_PWRGOOD="${LINE_PWRGOOD:-19}"   # falling = loss
# GPIO1_C3 (line 19) is HOST-PW_DET on the ZNP K1 schematic: the MT_DET1 filament-sensor
# signal (via R379), not a supply rail. It drops on power loss only because the sensor
# pull-up loses power, and it also drops on filament runout/unload. Line 10
# (HOST-BREAK_SAVE_DET) is the optocoupler on the 24 V input and is the real detector.
WATCH_PWRGOOD="${WATCH_PWRGOOD:-false}"
LOG_TAG="${LOG_TAG:-power_monitor}"
VERIFY_SAMPLES="${VERIFY_SAMPLES:-5}"
VERIFY_INTERVAL_MS="${VERIFY_INTERVAL_MS:-40}"
DEBOUNCE="${DEBOUNCE:-20ms}"          # v2 gpiomon only; empty disables
GLITCH_BACKOFF_MAX="${GLITCH_BACKOFF_MAX:-10}"  # seconds between re-arms after repeated glitches

# ===== Helpers =====
log() { echo "$1" | systemd-cat -t "$LOG_TAG" -p info; echo "$1" >&2; }
die() { log "ERROR: $*"; exit 1; }
need_cmd() { command -v "$1" >/dev/null 2>&1 || die "Required command '$1' not found"; }
ms_sleep() { python3 - <<PY || sleep 0
import time; time.sleep(${1}/1000.0)
PY
}

# ===== Pre-flight =====
need_cmd gpioinfo; need_cmd gpioget; need_cmd gpioset; need_cmd gpiomon; need_cmd systemctl
[ "$(id -u)" -eq 0 ] || die "This script must be run as root"

log "Detected libgpiod: $(gpioinfo --version 2>&1 | head -n1)"
$DEBUG && log "===== DEBUG MODE (no destructive ops) ====="

# Detect v2 tool syntax
USE_V2=false
if gpioget --help 2>&1 | grep -q -- '-c, --chip'; then
  USE_V2=true; log "Using libgpiod v2 tool syntax"
else
  USE_V2=false; log "Using libgpiod v1 tool syntax"
fi

# Debounce filters sub-${DEBOUNCE} pulses that otherwise trigger a verify cycle (v2 only)
DEBOUNCE_ARGS=()
if $USE_V2 && [ -n "$DEBOUNCE" ] && gpiomon --help 2>&1 | grep -q -- '--debounce-period'; then
  DEBOUNCE_ARGS=(--debounce-period "$DEBOUNCE")
fi

# Track background processes for cleanup
MON_PIDS=()
EARLY_EVENT=false
SUPERCAP_PID=""

cleanup() {
  # Kill monitors on exit
  for p in "${MON_PIDS[@]:-}"; do 
    kill "$p" >/dev/null 2>&1 || true
  done
  # Kill supercap holder if it exists
  if [ -n "${SUPERCAP_PID}" ] && kill -0 "$SUPERCAP_PID" >/dev/null 2>&1; then
    kill "$SUPERCAP_PID" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# ===== Supercap enable =====
enable_supercap() {
  if $DEBUG; then
    log "[DEBUG] gpioset ${CHIP} ${LINE_SUPERCAP}=1 (no-op)"
    return
  fi
  
  if $USE_V2; then
    # v2: daemonize mode keeps the line held
    gpioset -c "$CHIP" --daemonize "${LINE_SUPERCAP}=1"
    sleep 0.2  # Give daemon time to fork
    # Try to find PID (best-effort for cleanup)
    SUPERCAP_PID="$(pgrep -n -x gpioset || true)"
    log "Super-capacitor charging enabled (GPIO ${LINE_SUPERCAP} HIGH) [v2 daemonized]"
  else
    # v1: Run gpioset in background to HOLD the line (like your working script)
    gpioset "$CHIP" "${LINE_SUPERCAP}=1" &
    SUPERCAP_PID=$!
    log "Super-capacitor charging enabled (GPIO ${LINE_SUPERCAP} HIGH) [v1, pid=${SUPERCAP_PID}]"
  fi
}

# ===== Read states =====
read_states() {
  local out
  if $DEBUG; then
    if $USE_V2; then out="\"${LINE_PWRLOSS}\"=inactive \"${LINE_PWRGOOD}\"=active"
    else out="0 1"; fi
  else
    # A failed read must not abort the script (set -e) or yield an empty result
    if $USE_V2; then out="$(gpioget -c "$CHIP" "$LINE_PWRLOSS" "$LINE_PWRGOOD" 2>&1)" || true
    else out="$(gpioget "$CHIP" "$LINE_PWRLOSS" "$LINE_PWRGOOD" 2>&1)" || true; fi
  fi

  local pl pg
  if $USE_V2; then
    # Handle both "LINE"=state and chip LINE=state formats
    if echo "$out" | grep -Eq "(\"${LINE_PWRLOSS}\"|${CHIP}[[:space:]]+${LINE_PWRLOSS})=active"; then pl=1
    elif echo "$out" | grep -Eq "(\"${LINE_PWRLOSS}\"|${CHIP}[[:space:]]+${LINE_PWRLOSS})=inactive"; then pl=0
    else 
      log "WARNING: Could not parse PWRLOSS from: $out"
      pl=2
    fi
    
    if echo "$out" | grep -Eq "(\"${LINE_PWRGOOD}\"|${CHIP}[[:space:]]+${LINE_PWRGOOD})=active"; then pg=1
    elif echo "$out" | grep -Eq "(\"${LINE_PWRGOOD}\"|${CHIP}[[:space:]]+${LINE_PWRGOOD})=inactive"; then pg=0
    else 
      log "WARNING: Could not parse PWRGOOD from: $out"
      pg=2
    fi
  else
    read -r pl pg <<<"$out" || true
    if ! [[ "$pl" =~ ^[01]$ && "$pg" =~ ^[01]$ ]]; then
      log "WARNING: Could not parse pin states from: $out"
      pl=2; pg=2
    fi
  fi

  echo "$pl $pg"
}

# ===== Monitors (per-line, correct polarity) =====
start_monitors() {
  MON_PIDS=()
  EARLY_EVENT=false
  if $DEBUG; then
    log "[DEBUG] would start: gpiomon PWRLOSS(rising)$($PG_OK && echo ', PWRGOOD(falling)')"
    return
  fi

  if $USE_V2; then
    # v2: separate invocations for different edge directions
    local pid1=""
    if $PL_OK; then
      gpiomon -c "$CHIP" --edges=rising -n 1 "${DEBOUNCE_ARGS[@]}" "$LINE_PWRLOSS" &
      pid1=$!
      MON_PIDS+=("$pid1")
    fi

    local pid2=""
    if $PG_OK; then
      gpiomon -c "$CHIP" --edges=falling -n 1 "${DEBOUNCE_ARGS[@]}" "$LINE_PWRGOOD" &
      pid2=$!
      MON_PIDS+=("$pid2")
    fi

    # Verify monitors started; if a monitor already exited cleanly with 0, it
    # caught an edge immediately during startup — flag EARLY_EVENT so
    # wait_any_event returns immediately and stop_monitors/verify_loss runs.
    sleep 0.1
    local p rc failed_pid="" failed_rc=0
    local remaining=()
    for p in "${MON_PIDS[@]:-}"; do
      [ -z "$p" ] && continue
      if kill -0 "$p" 2>/dev/null; then
        remaining+=("$p")
      else
        rc=0
        wait "$p" 2>/dev/null || rc=$?
        if [ "$rc" -ne 0 ]; then
          failed_pid="$p"
          failed_rc="$rc"
        else
          log "Monitor pid=$p already captured an edge during arming; proceeding to verify."
          EARLY_EVENT=true
        fi
      fi
    done

    if [ "${#remaining[@]}" -gt 0 ]; then
      MON_PIDS=("${remaining[@]}")
    else
      MON_PIDS=()
    fi

    if [ "$EARLY_EVENT" = true ]; then
      if [ -n "$failed_pid" ]; then
        log "WARNING: Sibling v2 monitor pid=$failed_pid exited $failed_rc during arming."
      fi
      return 0
    fi
    if [ -n "$failed_pid" ]; then
      die "Failed to start v2 monitors (pid=$failed_pid exited $failed_rc)"
    fi

    log "Monitors started:$([ -n "$pid1" ] && echo " PWRLOSS(${LINE_PWRLOSS}↑ pid=$pid1)")$([ -n "$pid2" ] && echo " PWRGOOD(${LINE_PWRGOOD}↓ pid=$pid2)")"
  else
    # v1: classic syntax (like your working script)
    if $PL_OK; then
      gpiomon --num-events=1 --rising-edge "$CHIP" "$LINE_PWRLOSS" & MON_PIDS+=("$!")
    fi
    if $PG_OK; then
      gpiomon --num-events=1 --falling-edge "$CHIP" "$LINE_PWRGOOD" & MON_PIDS+=("$!")
    fi
    log "Monitors started:$($PL_OK && echo " PWRLOSS(${LINE_PWRLOSS}↑)")$($PG_OK && echo " PWRGOOD(${LINE_PWRGOOD}↓)"), PIDs: ${MON_PIDS[*]}"
  fi
}

wait_any_event() {
  if $DEBUG; then
    log "[DEBUG] simulate waiting 30s"; sleep 30; return 0
  fi

  if [ "$EARLY_EVENT" = true ]; then
    EARLY_EVENT=false
    return 0
  fi

  # Wait for ANY monitor to finish
  if [ "${BASH_VERSINFO[0]}" -ge 5 ] || { [ "${BASH_VERSINFO[0]}" -eq 4 ] && [ "${BASH_VERSINFO[1]}" -ge 3 ]; }; then
    wait -n "${MON_PIDS[@]}"
  else
    wait
  fi
}

# The monitor that did not fire still holds its line, and gpioget on it fails with
# "Device or resource busy". Stop and reap both before sampling the pins.
stop_monitors() {
  local p
  for p in "${MON_PIDS[@]:-}"; do
    if [ -n "$p" ]; then kill "$p" >/dev/null 2>&1 || true; fi
  done
  for p in "${MON_PIDS[@]:-}"; do
    if [ -n "$p" ]; then wait "$p" 2>/dev/null || true; fi
  done
  MON_PIDS=()
}

# A line that was not in its normal state at startup is ignored, so a board that idles
# that way (or a line that cannot be read) is never taken as a power cut.
PL_OK=true
PG_OK=$WATCH_PWRGOOD
is_loss() { { $PL_OK && [ "$1" = "1" ]; } || { $PG_OK && [ "$2" = "0" ]; }; }

# ===== Verify event (simple debounce/confirm) =====
verify_loss() {
  local ok=0 cnt=0
  log "Verifying power loss condition..."
  
  while [ "$cnt" -lt "$VERIFY_SAMPLES" ]; do
    read -r pl pg < <(read_states)
    # Loss if PWRLOSS==1 or PWRGOOD==0
    if is_loss "$pl" "$pg"; then
      ok=$((ok+1))
    fi
    cnt=$((cnt+1))
    [ "$cnt" -lt "$VERIFY_SAMPLES" ] && ms_sleep "$VERIFY_INTERVAL_MS"
  done
  
  log "Verification: ${ok}/${VERIFY_SAMPLES} samples confirmed loss"
  # Require majority true
  [ "$ok" -ge $(( (VERIFY_SAMPLES+1)/2 )) ]
}

handle_power_cut() {
  log "Power loss verified. Initiating safe shutdown..."
  if $DEBUG; then
    log "[DEBUG] Would execute: systemctl poweroff"
  else
    systemctl poweroff
  fi
  # Don't exit in real mode - let systemd handle it
  $DEBUG && exit 0
}

# ===== Main =====
enable_supercap

# Give supercap a moment to stabilize
sleep 0.5

read -r pl pg < <(read_states)
log "Initial states — PowerLoss(${LINE_PWRLOSS})=${pl}, PowerGood(${LINE_PWRGOOD})=${pg}"

$PG_OK || log "PWRGOOD(${LINE_PWRGOOD}) not watched (WATCH_PWRGOOD=false); using PWRLOSS(${LINE_PWRLOSS}) only."

if [ "$pl" = "0" ] && { ! $PG_OK || [ "$pg" = "1" ]; }; then
  log "Pins in expected stable state. Starting monitors."
else
  log "WARNING: Unexpected initial state (PWRLOSS=${pl}, PWRGOOD=${pg}). Continuing anyway."
  [ "$pl" = "0" ] || { PL_OK=false; log "WARNING: Ignoring PWRLOSS(${LINE_PWRLOSS}) for power-loss detection."; }
  if $PG_OK && [ "$pg" != "1" ]; then PG_OK=false; log "WARNING: Ignoring PWRGOOD(${LINE_PWRGOOD}) for power-loss detection."; fi
  if ! $PL_OK && ! $PG_OK; then
    log "WARNING: No power-loss line is being watched; safe shutdown is disabled. Exiting cleanly."
    exit 0
  fi
fi

# Re-arm in this process after a glitch. Re-executing would skip the EXIT trap and
# leave the supercap holder and a monitor holding lines the new instance needs.
backoff=0
last_glitch=-1000
while true; do
  # An edge between verification and re-arming would be missed; check the level instead
  read -r pl pg < <(read_states)
  if ! is_loss "$pl" "$pg"; then
    start_monitors
    wait_any_event || true
    stop_monitors
  fi

  if verify_loss; then
    handle_power_cut
    break
  fi

  # Back off if glitches repeat (e.g. a noisy line firing on every re-arm); the level
  # check above still catches a real loss that starts during the pause. An isolated
  # glitch re-arms immediately.
  [ $(( SECONDS - last_glitch )) -gt 60 ] && backoff=0
  last_glitch=$SECONDS
  if [ "$backoff" -gt 0 ]; then
    log "Glitch detected and ignored. Re-arming monitors in ${backoff}s."
    sleep "$backoff"
  else
    log "Glitch detected and ignored. Re-arming monitors."
  fi
  backoff=$(( backoff == 0 ? 1 : backoff * 2 ))
  [ "$backoff" -gt "$GLITCH_BACKOFF_MAX" ] && backoff=$GLITCH_BACKOFF_MAX
done
