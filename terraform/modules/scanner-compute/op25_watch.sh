#!/usr/bin/env bash
# op25 P25 decode watchdog (scanner-compute / .83). platform-managed — terraform
# re-apply rewrites it; tune via env (op25-watch.service / systemctl edit).
#
# The P25 chain is: Pi sdr-source@airspy-r2 -> rtltcp-bridge (SoapyRemote ->
# rtl_tcp) -> op25-ems -> ems-stream (/ems.mp3, mksafe). When any link starves,
# every unit stays systemd-"active" and /ems.mp3 stays published (mksafe
# silence), so nothing LOOKS down. 2026-09-29: a Pi reboot reset the remote
# stream, the bridge spun on readStream=-2 and P25 was silent ~2 days while the
# old watchdog — keyed on scanner-api's `current`, which reads a static
# "monitoring control channel" placeholder — saw healthy every minute.
#
# Truth signal: op25's own control-channel TSBK counter (`tsbks` in its HTTP
# trunk_update). It climbs every second on a healthy control channel; it pauses
# only while op25 follows a voice call, so STRIKES consecutive frozen checks
# (default 3 ≈ 3 min, far longer than any call) = starved.
#
# Recovery: `r2-mode.sh p25` — the ordered stop-all -> fresh Pi source bounce ->
# start (restarting op25 alone can't fix a dead bridge or a degraded source).
# Also fires when op25-ems/rtltcp-bridge is in the `failed` state (crash, or the
# bridge's own stall-exit exhausted). Plain `inactive` = a deliberate switch to
# another discone mode — not ours to touch. Cooldown-guarded.
set -uo pipefail

STATE_DIR="${OP25_WATCH_STATE_DIR:-/run/op25-watch}"
OP25_URL="${OP25_WATCH_URL:-http://127.0.0.1:8080/}"
R2_MODE="${OP25_WATCH_R2_MODE:-/opt/scanner-compute/r2-mode.sh}"
STRIKES="${OP25_WATCH_STRIKES:-3}"
COOLDOWN="${OP25_WATCH_COOLDOWN:-300}"
NTFY_URL="${OP25_WATCH_NTFY_URL:-https://ntfy.bobgardner.org}"
NTFY_TOPIC="${OP25_WATCH_NTFY_TOPIC:-}"   # empty = journal-only (never ntfy.sh)

log() { echo "op25-watch: $*"; }
mkdir -p "$STATE_DIR"
reset_state() { rm -f "$STATE_DIR/tsbks" "$STATE_DIR/strikes"; }

recover() {
  local reason="$1" now last
  now="$(date +%s)"
  last="$(cat "$STATE_DIR/last_recover" 2>/dev/null || echo 0)"
  if [ $((now - last)) -lt "$COOLDOWN" ]; then
    log "stall ($reason) but inside ${COOLDOWN}s cooldown — waiting"
    exit 0
  fi
  echo "$now" > "$STATE_DIR/last_recover"
  reset_state
  log "STALL: $reason — r2-mode.sh p25 (fresh source bounce + chain restart)"
  "$R2_MODE" p25
  if [ -n "$NTFY_TOPIC" ]; then
    curl -fsS -m 8 -H "Title: P25 auto-recovered" -H "Tags: rotating_light,arrows_counterclockwise" \
      -d "op25 stall: $reason — r2-mode.sh p25" "$NTFY_URL/$NTFY_TOPIC" >/dev/null 2>&1 || true
  fi
  exit 0
}

for u in op25-ems rtltcp-bridge; do
  if systemctl is-failed --quiet "$u.service"; then
    recover "$u.service failed"
  fi
done

if ! systemctl is-active --quiet op25-ems.service; then
  reset_state   # discone is in another mode (or idle) — nothing to watch
  exit 0
fi

# Sum tsbks across NACs; empty on any query/parse failure (counts as a strike).
cur="$(curl -s -m 5 -X POST -H 'Content-Type: application/json' \
         -d '[{"command":"update","arg1":0,"arg2":0}]' "$OP25_URL" 2>/dev/null \
       | python3 -c '
import json, sys
n = None
for m in json.load(sys.stdin):
    if m.get("json_type") == "trunk_update":
        for v in m.values():
            if isinstance(v, dict) and "tsbks" in v:
                n = (n or 0) + int(v["tsbks"])
print("" if n is None else n)' 2>/dev/null)"

prev="$(cat "$STATE_DIR/tsbks" 2>/dev/null || true)"
if [ -n "$cur" ] && [ "$cur" != "$prev" ]; then
  echo "$cur" > "$STATE_DIR/tsbks"
  rm -f "$STATE_DIR/strikes"
  exit 0
fi

n=$(( $(cat "$STATE_DIR/strikes" 2>/dev/null || echo 0) + 1 ))
if [ "$n" -ge "$STRIKES" ]; then
  recover "tsbks frozen at '${cur:-unreadable}' for $n checks"
fi
echo "$n" > "$STATE_DIR/strikes"
log "tsbks not advancing ('${cur:-unreadable}'), strike $n/$STRIKES"
