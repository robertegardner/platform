#!/usr/bin/env bash
# fm-watch - mount-presence watchdog for /fm.mp3 on radio-compute (.84).
# platform-managed - do not hand-edit; terraform re-apply rewrites.
#
# ffmpeg can zombie in CLOSE-WAIT when icecast drops the source during a
# restart race (mount 404 while the unit looks active, observed 2026-06-10).
# Two consecutive missing-mount checks -> restart sdr-fm@active.
#
# 2026-10-01 incident: the attic USB hub on radio.srvr re-enumerated and the
# Pi's SDRplay API service (sdrplay.service) kept a stale handle. Every
# SoapyRemote open of the dx-R2 failed with "RemoteError: no available RSP
# devices found"; sdr-fm@active crash-looped 162 times and /fm.mp3 was gone
# ~30 min. Two blind spots, both fixed here:
#  - A crash-looping unit reports "activating", not "active"; the old
#    is-active gate treated that as maintenance and did nothing. Now active
#    and activating both count; anything else (inactive/failed) is skipped.
#  - Restarting sdr-fm@active cannot cure a Pi-side stale driver. When the
#    journal shows the RSP error, first bounce the Pi (sdrplay, then
#    sdr-source@dx-r2) over SSH, then restart sdr-fm@active as usual.
#
# SECURITY: the SSH key ($FM_WATCH_KEY) is a forced-command key on the Pi
# (rgardner@radio.srvr authorized_keys: command="/usr/local/sbin/fm-source-bounce"),
# so it can only run that one helper. The provisioner generates the key and
# prints the authorized_keys line once.
set -u

URL="${FM_WATCH_ICECAST_URL:-http://192.168.6.82:8000}"
STATE_DIR="${FM_WATCH_STATE_DIR:-/run}"
KEY="${FM_WATCH_KEY:-/root/.ssh/id_fm_bounce}"
PI="${FM_WATCH_PI:-rgardner@radio.srvr}"
WINDOW="${FM_WATCH_WINDOW:-3 min ago}"
COOLDOWN="${FM_WATCH_COOLDOWN:-300}"

STRIKES="$STATE_DIR/fm-watch.strikes"
STAMP="$STATE_DIR/fm-watch.last-bounce"

state=$(systemctl is-active sdr-fm@active 2>/dev/null)
case "$state" in
  active|activating) ;;
  *) rm -f "$STRIKES"; exit 0 ;;
esac

# NB: no `|| echo` - fetching an endless stream ALWAYS exits 28 (timeout)
# after -w already printed 200; appending a fallback made "200000" and the
# watchdog restart-looped a healthy stream (bit us 2026-06-10). curl's -w
# prints 000 by itself when the connection truly fails.
code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$URL/fm.mp3")
if [ "$code" = "200" ]; then rm -f "$STRIKES"; exit 0; fi

n=$(($(cat "$STRIKES" 2>/dev/null || echo 0) + 1))
if [ "$n" -lt 2 ]; then
  echo "$n" > "$STRIKES"
  exit 0
fi
rm -f "$STRIKES"

if journalctl -u sdr-fm@active --since "$WINDOW" --no-pager 2>/dev/null | grep 'no available RSP devices' >/dev/null; then
  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  if [ $((now - last)) -ge "$COOLDOWN" ]; then
    echo "fm-watch: dx-R2 driver stale on Pi (no available RSP devices) - bouncing Pi sdrplay + source"
    timeout 40 ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -i "$KEY" "$PI" bounce
    rc=$?
    echo "$now" > "$STAMP"
    [ "$rc" -ne 0 ] && echo "fm-watch: WARN Pi bounce failed (rc=$rc)"
  fi
fi

echo "fm-watch: mount missing twice (last code $code) - restarting sdr-fm@active"
systemctl restart sdr-fm@active
exit 0
