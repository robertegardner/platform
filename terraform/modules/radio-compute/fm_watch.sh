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
# 2026-10-05 incident (content check, below): a ~1 min network blip between
# .84 and radio.srvr left the Pi's long-running sdr-source@dx-r2 degraded
# (sdrplay_api_Update(Tuner_Gr) OutOfRange on every reopen). sdr-fm@active
# reconnected and published /fm.mp3 happily - but it was demodulated NOISE.
# The mount-presence check saw a 200 and FM was static for ~3.5 days. A
# client restart can't cure it; only the ordered bounce (stop client -> Pi
# source bounce -> start client) does. So when the mount is up we also check
# the CONTENT: noise never decodes RDS. If a frequency known to carry RDS
# (learned the first time RDS is seen on it, so RDS-less stations are never
# judged) has decoded no RDS for FM_WATCH_RDS_STALE seconds - past a
# startup grace - do the ordered bounce, at most once per
# FM_WATCH_CONTENT_COOLDOWN. A 2nd consecutive bounce that didn't cure it
# pushes ntfy sdr-critical (self-hosted ntfy.bobgardner.org - NEVER ntfy.sh);
# recovery after an escalation pushes an all-clear.
# RDS evidence: now_playing.json (rds_watcher.py). `rds_seen` is a heartbeat
# refreshed while groups decode; older rds_watchers lack it, so then fall
# back to "pi still null since this stream started" (catches the incident:
# every reconnect resets pi to null).
#
# 2026-10-11 incident: the Pi's SoapySDRServer for the dx-R2 hung mid-stream
# (a thread spinning, accept queue full, ~100 CLOSE-WAIT sockets) while
# systemd still reported it active. Every reconnect from .84 failed with
# "connect FAIL ... Connection timed out" / "SoapyRPCUnpacker::recv() TIMEOUT",
# never "no available RSP devices", so the Pi bounce never fired and this
# script restarted the client every 2 min for ~35 h. Fixed: those errors now
# trigger the Pi bounce too, and a mount that stays missing across
# FM_WATCH_ESCALATE_RESTARTS restarts pushes ntfy sdr-critical (re-pushed every
# FM_WATCH_REMIND_RESTARTS), with an all-clear when it returns.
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
ENV_FILE="${FM_WATCH_ENV_FILE:-/etc/sdr-streams/active.env}"
NOW_PLAYING="${FM_WATCH_NOW_PLAYING:-/run/sdr-streams/now_playing.json}"
LEARN_FILE="${FM_WATCH_LEARN_FILE:-/var/lib/radio-compute/fm-rds-freqs}"
RDS_STALE="${FM_WATCH_RDS_STALE:-300}"                    # no RDS this long -> unhealthy
CONTENT_COOLDOWN="${FM_WATCH_CONTENT_COOLDOWN:-1800}"     # between content bounces
ESCALATE_BOUNCES="${FM_WATCH_ESCALATE_BOUNCES:-2}"        # consecutive bounces -> ntfy
REMIND_BOUNCES="${FM_WATCH_REMIND_BOUNCES:-12}"           # then re-push every N (~6 h)
ESCALATE_RESTARTS="${FM_WATCH_ESCALATE_RESTARTS:-5}"      # mount-missing restarts -> ntfy (~10 min)
REMIND_RESTARTS="${FM_WATCH_REMIND_RESTARTS:-180}"        # then re-push every N (~6 h)
NTFY_URL="${FM_WATCH_NTFY_URL:-https://ntfy.bobgardner.org}"
CRIT_TOPIC="${FM_WATCH_CRIT_TOPIC-sdr-critical}"          # empty = journal-only
NOW="${FM_WATCH_NOW:-$(date +%s)}"

STRIKES="$STATE_DIR/fm-watch.strikes"
STAMP="$STATE_DIR/fm-watch.last-bounce"
CSTAMP="$STATE_DIR/fm-watch.last-content-bounce"
CBOUNCES="$STATE_DIR/fm-watch.content-bounces"
MRESTARTS="$STATE_DIR/fm-watch.mount-restarts"

push_crit() { # <title> <tags> <priority> <body>
  [ -n "$CRIT_TOPIC" ] || return 0
  curl -fsS -m 8 -H "Title: $1" -H "Tags: $2" -H "Priority: $3" \
    -d "$4" "$NTFY_URL/$CRIT_TOPIC" >/dev/null 2>&1 || true
}

num() { case "$1" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac; }

pi_bounce() {
  timeout 40 ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -i "$KEY" "$PI" bounce
  rc=$?
  [ "$rc" -ne 0 ] && echo "fm-watch: WARN Pi bounce failed (rc=$rc)"
  return 0
}

# Content check - only reached when the unit is active and the mount is up.
content_check() {
  [ "$state" = active ] || return 0
  [ -r "$ENV_FILE" ] && [ -r "$NOW_PLAYING" ] || return 0
  local mode freq
  mode=$(sed -n 's/^MODE=//p' "$ENV_FILE" | tail -1 | tr -d '"')
  case "$mode" in wbfm|fm) ;; *) return 0 ;; esac
  freq=$(sed -n 's/^FREQ=//p' "$ENV_FILE" | tail -1 | tr -d '"' | sed 's/[Mm]$//')
  [ -n "$freq" ] || return 0

  # -> "<freq_mhz> <started_at> <pi:0|1> <rds_seen|->"
  local np npfreq started pi seen
  np=$(python3 - "$NOW_PLAYING" <<'PYEOF' 2>/dev/null
import json, sys
d = json.load(open(sys.argv[1]))
s = d.get("rds_seen")
print(str(d.get("freq_mhz") or "-").rstrip("Mm"), int(float(d.get("started_at") or 0)),
      1 if d.get("pi") else 0, int(float(s)) if s else "-")
PYEOF
) || return 0
  read -r npfreq started pi seen <<< "$np"
  # now_playing.json belongs to another tune (e.g. AM left it behind) - can't judge
  awk -v a="$npfreq" -v b="$freq" 'BEGIN{exit !(a+0==b+0 && a!="-")}' || return 0

  local last
  if [ "$seen" != "-" ]; then last="$seen"
  elif [ "$pi" = 1 ]; then last="$NOW"          # old rds_watcher: PI decoded this session
  else last=""; fi

  if [ -n "$last" ] && [ $((NOW - last)) -lt "$RDS_STALE" ]; then
    mkdir -p "$(dirname "$LEARN_FILE")"
    grep -qx "$freq" "$LEARN_FILE" 2>/dev/null || echo "$freq" >> "$LEARN_FILE"
    if [ -f "$CBOUNCES" ]; then
      local n; n=$(num "$(cat "$CBOUNCES")")
      rm -f "$CBOUNCES"
      echo "fm-watch: RDS back on $freq MHz after $n content bounce(s)"
      [ "$n" -ge "$ESCALATE_BOUNCES" ] && push_crit "FM recovered" "radio,white_check_mark" default \
        "RDS decoding again on $freq MHz after $n source bounces."
    fi
    return 0
  fi

  # No (fresh) RDS. Judge only frequencies known to carry RDS, past the grace.
  grep -qx "$freq" "$LEARN_FILE" 2>/dev/null || return 0
  started=$(num "$started")
  [ $((NOW - started)) -ge "$RDS_STALE" ] || return 0
  local lastb; lastb=$(num "$(cat "$CSTAMP" 2>/dev/null)")
  [ $((NOW - lastb)) -ge "$CONTENT_COOLDOWN" ] || return 0

  local age="never this session"
  [ -n "$last" ] && age="$((NOW - last))s ago"
  echo "fm-watch: no RDS on $freq MHz (last: $age) - stream is likely noise; ordered bounce (stop FM, bounce Pi source, start FM)"
  echo "$NOW" > "$CSTAMP"
  local n; n=$(( $(num "$(cat "$CBOUNCES" 2>/dev/null)") + 1 ))
  echo "$n" > "$CBOUNCES"
  systemctl stop sdr-fm@active
  pi_bounce
  systemctl start sdr-fm@active
  if [ "$n" -ge "$ESCALATE_BOUNCES" ] && [ $(( (n - ESCALATE_BOUNCES) % REMIND_BOUNCES )) -eq 0 ]; then
    push_crit "FM is noise - bounces not curing it" "radio,warning" high \
      "/fm.mp3 on $freq MHz has decoded no RDS ($age); $n ordered source bounces have not fixed it. Check the dx-R2 / Antenna A / radio.srvr."
  fi
}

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
if [ "$code" = "200" ]; then
  rm -f "$STRIKES"
  if [ -f "$MRESTARTS" ]; then
    m=$(num "$(cat "$MRESTARTS")")
    rm -f "$MRESTARTS"
    if [ "$m" -ge "$ESCALATE_RESTARTS" ]; then
      echo "fm-watch: /fm.mp3 back after $m restart(s)"
      push_crit "FM recovered" "radio,white_check_mark" default \
        "/fm.mp3 is back after $m watchdog restarts."
    fi
  fi
  content_check
  exit 0
fi

n=$(($(cat "$STRIKES" 2>/dev/null || echo 0) + 1))
if [ "$n" -lt 2 ]; then
  echo "$n" > "$STRIKES"
  exit 0
fi
rm -f "$STRIKES"

# Pi-side faults a client restart can't cure: a stale SDRplay driver, or a
# hung SoapySDRServer that no longer accepts / answers connections.
recent=$(journalctl -u sdr-fm@active --since "$WINDOW" --no-pager 2>/dev/null)
pi_fault=""
if printf '%s\n' "$recent" | grep 'no available RSP devices' >/dev/null; then
  pi_fault="dx-R2 driver stale on Pi (no available RSP devices)"
elif printf '%s\n' "$recent" | grep -E 'connect FAIL|SoapyRPCUnpacker::recv\(\) TIMEOUT' >/dev/null; then
  pi_fault="Pi source not answering (connect/RPC timeout - SoapySDRServer wedged)"
fi
if [ -n "$pi_fault" ]; then
  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  if [ $((now - last)) -ge "$COOLDOWN" ]; then
    echo "fm-watch: $pi_fault - bouncing Pi sdrplay + source"
    pi_bounce
    echo "$now" > "$STAMP"
  fi
fi

echo "fm-watch: mount missing twice (last code $code) - restarting sdr-fm@active"
systemctl restart sdr-fm@active
m=$(( $(num "$(cat "$MRESTARTS" 2>/dev/null)") + 1 ))
echo "$m" > "$MRESTARTS"
if [ "$m" -ge "$ESCALATE_RESTARTS" ] && [ $(( (m - ESCALATE_RESTARTS) % REMIND_RESTARTS )) -eq 0 ]; then
  push_crit "FM stream down" "radio,warning" high \
    "/fm.mp3 has been missing through $m watchdog restarts (last code $code)${pi_fault:+; $pi_fault}. Check radio.srvr sdr-source@dx-r2 and .84 sdr-fm@active."
fi
exit 0
