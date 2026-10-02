#!/usr/bin/env bash
# R2/discone dead-stream watchdog for the on-demand modes (scanner-compute / .83).
# platform-managed — terraform re-apply rewrites it; tune via env.
#
# When the Pi's sdr-source@airspy-r2 resets (reboot, bounce), SoapyRemote
# clients can spin INSIDE the C++ client library on recv()==0 and never return
# (seen: noaa_stream 2026-07-05, rtltcp-bridge 2026-09-29 -> P25 silent ~2 days).
# No in-process guard can catch that, and these modes have no output signal to
# watch either: /scanner-atc.mp3 is mksafe-padded, ACARS/VDL2 emit UDP.
#
# The signature every one of them shares: the client holds a TCP connection to
# the source port in CLOSE-WAIT (the Pi closed it; the wedged client never
# will). A healthy client never does. STRIKES consecutive hits on the active
# mode's unit -> `r2-mode.sh <mode>` (fresh source bounce + restart). A FAILED
# mode unit is recovered too, but only when no other R2 unit is running (a
# stale failure from an earlier mode must not hijack the discone).
#
# P25 is excluded: rtltcp-bridge self-exits on a stall and op25-watch (tsbks)
# backs it up. Not covered: a Pi that vanishes without a FIN (power cut) leaves
# ESTABLISHED sockets — those clients see read timeouts instead.
set -uo pipefail

STATE_DIR="${R2_WATCH_STATE_DIR:-/run/r2-watch}"
SRC_PORT="${R2_WATCH_SRC_PORT:-55003}"
R2_MODE="${R2_WATCH_R2_MODE:-/opt/scanner-compute/r2-mode.sh}"
CG_ROOT="${R2_WATCH_CGROUP_ROOT:-/sys/fs/cgroup}"
STRIKES="${R2_WATCH_STRIKES:-2}"
COOLDOWN="${R2_WATCH_COOLDOWN:-300}"
NTFY_URL="${R2_WATCH_NTFY_URL:-https://ntfy.bobgardner.org}"
NTFY_TOPIC="${R2_WATCH_NTFY_TOPIC:-}"   # empty = journal-only (never ntfy.sh)
MODES="atc:monitor.service acars:acars-on-r2.service vdl2:vdl2-on-r2.service"
ALL_R2="op25-ems.service rtltcp-bridge.service monitor.service acars-on-r2.service vdl2-on-r2.service"

log() { echo "r2-watch: $*"; }
mkdir -p "$STATE_DIR"

recover() {
  local mode="$1" reason="$2" now last
  now="$(date +%s)"
  last="$(cat "$STATE_DIR/last_recover" 2>/dev/null || echo 0)"
  if [ $((now - last)) -lt "$COOLDOWN" ]; then
    log "$mode stall ($reason) but inside ${COOLDOWN}s cooldown — waiting"
    exit 0
  fi
  echo "$now" > "$STATE_DIR/last_recover"
  rm -f "$STATE_DIR/strikes"
  log "STALL: $mode — $reason — r2-mode.sh $mode"
  "$R2_MODE" "$mode"
  if [ -n "$NTFY_TOPIC" ]; then
    curl -fsS -m 8 -H "Title: discone $mode auto-recovered" -H "Tags: satellite,arrows_counterclockwise" \
      -d "$mode stall: $reason — r2-mode.sh $mode" "$NTFY_URL/$NTFY_TOPIC" >/dev/null 2>&1 || true
  fi
  exit 0
}

# PIDs holding a CLOSE-WAIT TCP connection to the source port.
closewait_pids() {
  ss -Htnp state close-wait "( dport = :$SRC_PORT )" 2>/dev/null \
    | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u
}

active_mode="" active_unit=""
for mu in $MODES; do
  m="${mu%%:*}" u="${mu#*:}"
  if systemctl is-active --quiet "$u"; then active_mode="$m" active_unit="$u"; break; fi
done

if [ -z "$active_mode" ]; then
  rm -f "$STATE_DIR/strikes"
  any_running=0
  for u in $ALL_R2; do systemctl is-active --quiet "$u" && any_running=1; done
  if [ "$any_running" = 0 ]; then
    for mu in $MODES; do
      m="${mu%%:*}" u="${mu#*:}"
      if systemctl is-failed --quiet "$u"; then recover "$m" "$u failed"; fi
    done
  fi
  exit 0
fi

cg="$(systemctl show -p ControlGroup --value "$active_unit" 2>/dev/null)"
unit_pids="$(cat "$CG_ROOT$cg/cgroup.procs" 2>/dev/null | sort -u)"
hit="$(comm -12 <(echo "$unit_pids") <(closewait_pids) | grep . | tr '\n' ' ')"

if [ -z "$hit" ]; then
  rm -f "$STATE_DIR/strikes"
  exit 0
fi

n=$(( $(cat "$STATE_DIR/strikes" 2>/dev/null || echo 0) + 1 ))
if [ "$n" -ge "$STRIKES" ]; then
  recover "$active_mode" "pid ${hit% } stuck in CLOSE-WAIT to :$SRC_PORT for $n checks"
fi
echo "$n" > "$STATE_DIR/strikes"
log "$active_mode: pid ${hit% } in CLOSE-WAIT to :$SRC_PORT, strike $n/$STRIKES"
