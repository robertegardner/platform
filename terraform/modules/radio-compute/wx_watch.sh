#!/usr/bin/env bash
# wx-watch — mount-presence watchdog for the NWR chains on radio-compute.
#
# Failure shapes seen 2026-07-05: noaa_stream can stall with the unit "active"
# — including a spin INSIDE the SoapyRemote client library (state R, 100% CPU,
# sockets CLOSE-WAIT) that no in-process guard can catch, because readStream
# never returns. The one signal that covers every shape: the Icecast mount
# disappears. Absent for 3 consecutive checks (minutes) with the unit running
# -> log loudly + restart the unit. Chains that are stopped/disabled are
# skipped (retired or maintenance), and an unreachable Icecast is not the
# chain's fault.
#
# The fm-watch.timer precedent, applied to weather.
set -uo pipefail

STATE_DIR=/run/wx-watch
mkdir -p "$STATE_DIR"
ICECAST_STATUS="http://192.168.6.82:8000/status-json.xsl"   # matches wx.env
THRESHOLD=3

json="$(curl -sf -m 8 "$ICECAST_STATUS")" || exit 0

check() {
  local mount="$1" unit="$2"
  local cfile="$STATE_DIR/$unit.misses"
  systemctl is-enabled --quiet "$unit" 2>/dev/null || { rm -f "$cfile"; return; }
  systemctl is-active --quiet "$unit" || { rm -f "$cfile"; return; }
  # Anchor with the closing quote so /wx.mp3 can't match /wx-test.mp3's URL.
  # grep without -q (pipefail SIGPIPE gotcha — see provision-pi.sh.tpl).
  if echo "$json" | grep -F "$mount\"" >/dev/null; then
    rm -f "$cfile"
    return
  fi
  local misses=0
  [ -f "$cfile" ] && misses="$(cat "$cfile")"
  misses=$((misses + 1))
  if [ "$misses" -ge "$THRESHOLD" ]; then
    echo "WX-WATCH: $mount missing from Icecast for $misses checks with $unit active — restarting $unit"
    systemctl restart "$unit"
    rm -f "$cfile"
  else
    echo "wx-watch: $mount absent ($misses/$THRESHOLD) — watching"
    echo "$misses" > "$cfile"
  fi
}

# 2026-07-11: NOAA source is the indoor whip via wx-test-stream on the canonical
# /wx.mp3 (HF+ wx-stream retired). One chain, one mount.
check "/wx.mp3" "wx-test-stream"
