#!/usr/bin/env bash
# wx-watch — mount-presence watchdog for the NWR chains on radio-compute.
#
# Failure shapes seen 2026-07-05: noaa_stream can stall with the unit "active"
# — including a spin INSIDE the SoapyRemote client library (state R, 100% CPU,
# sockets CLOSE-WAIT) that no in-process guard can catch, because readStream
# never returns. The one signal that covers every shape: the Icecast mount
# disappears. Absent for 3 consecutive checks (minutes) with the unit running
# -> log loudly + restart the unit. Chains that are cleanly stopped/disabled
# are skipped (retired or maintenance), and an unreachable Icecast is not the
# chain's fault.
#
# 2026-08-20 hardening, after /wx.mp3 sat dark 16 DAYS unnoticed (NWR001 USB
# wedge, Aug 4 -> Aug 20):
#  - A crash-looping unit reports "activating", not "active" — the old
#    is-active gate treated that exact shape as maintenance and reset the
#    counters every minute. Now active/activating/failed all count; only a
#    cleanly inactive (stopped/disabled) unit is maintenance.
#  - Restarts that don't cure the outage ESCALATE: after ESCALATE_RESTARTS
#    consecutive failed restart cycles, push ntfy (self-hosted
#    ntfy.bobgardner.org ONLY — never ntfy.sh), remind every REMIND_RESTARTS
#    further cycles, and push once more on recovery. Pushes are best-effort
#    and can never fail the watchdog.
#
# The fm-watch.timer precedent, applied to weather, plus the ais-watch
# escalation lesson: a watchdog whose remedy isn't working must say so.
set -uo pipefail

# Optional overrides (keep-if-absent, bash-sourced — QUOTE every value).
ENVF="${WX_WATCH_ENV:-/etc/radio-compute/wx-watch.env}"
[ -f "$ENVF" ] && . "$ENVF"

STATE_DIR="${WX_WATCH_STATE_DIR:-/run/wx-watch}"
mkdir -p "$STATE_DIR"
ICECAST_STATUS="${WX_WATCH_ICECAST_STATUS:-http://192.168.6.82:8000/status-json.xsl}"   # matches wx.env
THRESHOLD="${WX_WATCH_THRESHOLD:-3}"                       # missed checks -> restart
ESCALATE_RESTARTS="${WX_WATCH_ESCALATE_RESTARTS:-3}"       # failed restart cycles -> ntfy
REMIND_RESTARTS="${WX_WATCH_REMIND_RESTARTS:-120}"         # cycles between reminders (~6 h)
NTFY_URL="${WX_WATCH_NTFY_URL:-https://ntfy.bobgardner.org}"
NTFY_TOPIC="${WX_WATCH_NTFY_TOPIC:-weather-cape}"          # empty = journal-only

json="$(curl -sf -m 8 "$ICECAST_STATUS")" || exit 0

push() { # <title> <tags> <priority> <body>
  [ -n "$NTFY_TOPIC" ] || return 0
  curl -fsS -m 8 -H "Title: $1" -H "Tags: $2" -H "Priority: $3" \
    -d "$4" "$NTFY_URL/$NTFY_TOPIC" >/dev/null 2>&1 || true
}

check() {
  local mount="$1" unit="$2"
  local cfile="$STATE_DIR/$unit.misses"
  local rfile="$STATE_DIR/$unit.restarts"
  local nfile="$STATE_DIR/$unit.notified"
  systemctl is-enabled --quiet "$unit" 2>/dev/null || { rm -f "$cfile" "$rfile" "$nfile"; return; }
  # Capture the state, don't gate on --quiet: a crash-looping unit is
  # "activating" and a start-limited one "failed" — both mean the chain
  # SHOULD be serving and isn't. Only a clean stop is maintenance.
  local state
  state="$(systemctl is-active "$unit" 2>/dev/null || true)"
  case "$state" in
    active|activating|failed) ;;
    *) rm -f "$cfile" "$rfile" "$nfile"; return ;;
  esac
  # Anchor with the closing quote so /wx.mp3 can't match /wx-test.mp3's URL.
  # grep without -q (pipefail SIGPIPE gotcha — see provision-pi.sh.tpl).
  if echo "$json" | grep -F "$mount\"" >/dev/null; then
    if [ -f "$nfile" ]; then
      local failed=0
      [ -f "$rfile" ] && failed="$(cat "$rfile")"
      echo "WX-WATCH: $mount recovered after $failed failed restart cycles"
      push "NWR $mount recovered" "white_check_mark,radio" "default" \
        "$mount is back on Icecast after $failed failed restart cycles of $unit."
    fi
    rm -f "$cfile" "$rfile" "$nfile"
    return
  fi
  local misses=0
  [ -f "$cfile" ] && misses="$(cat "$cfile")"
  misses=$((misses + 1))
  if [ "$misses" -lt "$THRESHOLD" ]; then
    echo "wx-watch: $mount absent ($misses/$THRESHOLD, unit $state) — watching"
    echo "$misses" > "$cfile"
    return
  fi
  echo "WX-WATCH: $mount missing from Icecast for $misses checks with $unit $state — restarting $unit"
  systemctl restart "$unit"
  rm -f "$cfile"
  local restarts=0
  [ -f "$rfile" ] && restarts="$(cat "$rfile")"
  restarts=$((restarts + 1))
  echo "$restarts" > "$rfile"
  if [ ! -f "$nfile" ]; then
    if [ "$restarts" -ge "$ESCALATE_RESTARTS" ]; then
      echo "WX-WATCH: ESCALATING — $restarts restart cycles have not restored $mount"
      push "NWR $mount DOWN — restarts not helping" "rotating_light,radio" "high" \
        "$mount has been missing from Icecast through $restarts restart cycles of $unit (unit state: $state). SAME/EAS house alerting is blind until this recovers. Check the NWR001 dongle on the beelink (USB wedge -> physical replug)."
      echo "$restarts" > "$nfile"
    fi
  else
    local last_notified
    last_notified="$(cat "$nfile")"
    if [ $((restarts - last_notified)) -ge "$REMIND_RESTARTS" ]; then
      push "NWR $mount still DOWN" "rotating_light,radio" "high" \
        "$mount is still missing after $restarts failed restart cycles of $unit. SAME/EAS house alerting remains blind."
      echo "$restarts" > "$nfile"
    fi
  fi
}

# 2026-07-11: NOAA source is the indoor whip via wx-test-stream on the canonical
# /wx.mp3 (HF+ wx-stream retired). One chain, one mount.
check "/wx.mp3" "wx-test-stream"
