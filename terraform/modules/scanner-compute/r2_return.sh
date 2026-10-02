#!/usr/bin/env bash
# Discone auto-return to P25 (scanner-compute / .83). platform-managed —
# terraform re-apply rewrites it; tune via env (r2-return.service).
#
# P25 is the discone default (2026-10-02): any other mode returns to P25 after
# R2_RETURN_AFTER_SEC (30 min) unless the switch was LATCHED, or a scheduled
# job asked to hold it until `hold_until` (atc-rec). An idle discone (fresh
# boot, ATC stopped) returns at the next tick. A latch only counts while its
# mode matches the running mode. COOLDOWN after any switch keeps it from
# firing while r2-mode.sh is mid stop->bounce->start (all units briefly
# inactive). A FAILED mode unit is left to op25-watch / r2-watch.
set -uo pipefail

STATE_DIR="${R2_RETURN_STATE_DIR:-/var/lib/scanner-compute}"
R2_MODE="${R2_RETURN_R2_MODE:-/opt/scanner-compute/r2-mode.sh}"
AFTER="${R2_RETURN_AFTER_SEC:-1800}"
COOLDOWN="${R2_RETURN_COOLDOWN:-120}"
MODES="p25:op25-ems.service atc:monitor.service acars:acars-on-r2.service vdl2:vdl2-on-r2.service noaa:wx-on-r2.service ais:rtltcp-bridge.service"

log() { echo "r2-return: $*"; }

# jget <file> <key> -> value ("" if missing/unreadable; numbers as ints, bools lower-case)
jget() {
  python3 - "$1" "$2" <<'PY'
import json, sys
try:
    v = json.load(open(sys.argv[1])).get(sys.argv[2])
except Exception:
    v = None
if isinstance(v, bool):
    print(str(v).lower())
elif isinstance(v, (int, float)):
    print(int(v))
elif v is None:
    print("")
else:
    print(v)
PY
}

# running <unit>: true while the unit is up OR on its way up. `is-active --quiet`
# is false during `activating (auto-restart)`, which would make a unit in its
# restart window read as idle and force P25 over a latch/hold.
running() {
  case "$(systemctl is-active "$1" 2>/dev/null)" in
    active|activating|reloading) return 0;;
  esac
  return 1
}

now="$(date +%s)"
active=""
for mu in $MODES; do
  if running "${mu#*:}"; then active="${mu%%:*}"; break; fi
done
[ "$active" = p25 ] && exit 0

st_mode="$(jget "$STATE_DIR/r2-state.json" mode)"
since="$(jget "$STATE_DIR/r2-state.json" since)"

# rtltcp-bridge alone while the state says p25 = op25-ems is between restarts
# (it Requires= the bridge); don't adopt that as ais mode.
[ "$active" = ais ] && [ "$st_mode" = p25 ] && exit 0

if [ -n "$active" ] && { [ -z "$since" ] || [ "$st_mode" != "$active" ]; }; then
  # Started outside r2-mode.sh (or first run): adopt it, start its clock now.
  printf '{"mode": "%s", "since": %s}\n' "$active" "$now" > "$STATE_DIR/r2-state.json"
  log "adopted running mode $active"
  exit 0
fi
since="${since:-0}"
[ $((now - since)) -lt "$COOLDOWN" ] && exit 0

if [ -z "$active" ]; then
  for mu in $MODES; do
    systemctl is-failed --quiet "${mu#*:}" && exit 0
  done
  log "discone idle — returning to P25"
  "$R2_MODE" p25
  exit 0
fi

l_mode="$(jget "$STATE_DIR/r2-latch.json" mode)"
if [ "$l_mode" = "$active" ]; then
  [ "$(jget "$STATE_DIR/r2-latch.json" latched)" = true ] && exit 0
  hold="$(jget "$STATE_DIR/r2-latch.json" hold_until)"
  [ -n "$hold" ] && [ "$now" -lt "$hold" ] && exit 0
fi

if [ $((now - since)) -ge "$AFTER" ]; then
  log "$active for $(( (now - since) / 60 )) min, unlatched — returning to P25"
  "$R2_MODE" p25
fi
