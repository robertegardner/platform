#!/usr/bin/env bash
# AIS stall watchdog (scanner-compute / .83).
#
# AIS-catcher (ais.service) reads a REMOTE rtl_tcp SDR on radio.srvr
# (rtltcp@rtl-v4-ais-attic, the attic RTL v4). When that dongle re-enumerates
# — a USB hub reseat/power-cycle, a bus glitch, or a pi-acquisition re-apply —
# the rtl_tcp server keeps its now-STALE USB handle: it stays systemd-"active"
# but delivers 0 samples. AIS-catcher then connects but receives nothing and
# loops "RTLTCP timeout" / "receive error 110 ... Reconnecting" forever; it does
# NOT self-recover, because the fix is on the SOURCE side (bounce rtltcp@ so it
# re-grabs the dongle at its new index). On 2026-07-11 this left AIS dark for ~5h
# after an attic hub reseat before it was fixed by hand. This watchdog automates
# the documented recovery.
#
# Detection, TWO stall shapes:
#   1) Error storm: sustained rtl_tcp connection errors in the ais.service
#      journal. Unambiguous — a healthy-but-QUIET decoder (no vessels on the
#      water) logs nothing, so error lines only appear when the feed is broken.
#   2) CPU spin (found 2026-07-12): a connection-reset storm during attic
#      antenna work left AIS-catcher busy-spinning at ~99% CPU with zero
#      decode and NO further journal errors — invisible to shape 1 (the
#      watchdog checked twice during the spin and saw nothing). Healthy decode
#      at 1536k is ~10% of a core, so sustained CPU far above that is a stall.
# Recovery (both shapes): bounce the Pi source via a scoped forced-command SSH
# key, then restart ais.service (AIS-catcher won't reconnect a bounced source
# on its own). Idempotent, cooldown-guarded, self-limiting.
set -uo pipefail

ENVF=/etc/scanner-compute/ais.env
STAMP=/run/ais-watch.last
BOUNCE_KEY="${AIS_WATCH_KEY:-/root/.ssh/id_ais_bounce}"
PI_USER="${AIS_WATCH_PI_USER:-rgardner}"
PI_HOST="${AIS_WATCH_PI_HOST:-radio.srvr}"
WINDOW="${AIS_WATCH_WINDOW:-3 min ago}"   # journal lookback for the error count
THRESH="${AIS_WATCH_THRESH:-4}"           # >= this many error lines = stalled
COOLDOWN="${AIS_WATCH_COOLDOWN:-300}"     # seconds; don't re-act within this
SPIN_PCT="${AIS_WATCH_SPIN_PCT:-60}"      # sustained %CPU >= this = spinning
SPIN_SAMPLE="${AIS_WATCH_SPIN_SAMPLE:-6}" # seconds to sample CPU over
NTFY_URL="${AIS_WATCH_NTFY_URL:-https://ntfy.bobgardner.org}"
NTFY_TOPIC="${AIS_WATCH_NTFY_TOPIC:-}"    # empty = journal-only (no push)

log() { echo "ais-watch: $*"; }

# Only meaningful when AIS-catcher reads a remote rtl_tcp source. In udp mode it
# ingests already-decoded NMEA (decode is upstream) — nothing here to bounce.
mode="$( . "$ENVF" 2>/dev/null; echo "${AIS_INPUT_MODE:-rtltcp}" )"
if [ "$mode" != "rtltcp" ]; then
  log "input mode=$mode (not rtltcp) — nothing to watch"
  exit 0
fi

# If AIS-catcher itself is down, systemd Restart=always owns that. Don't meddle.
if ! systemctl is-active --quiet ais.service; then
  log "ais.service not active — leaving recovery to systemd"
  exit 0
fi

reason=""
errs="$( journalctl -u ais.service --since "$WINDOW" --no-pager 2>/dev/null \
         | grep -cE 'receive error|Reconnecting|RTLTCP .*timeout' || true )"
if [ "${errs:-0}" -ge "$THRESH" ]; then
  reason="error storm ($errs rtl_tcp errors since '$WINDOW')"
fi

# Shape 2: silent CPU spin. utime+stime from /proc aggregates all threads, so
# a multi-threaded spin can exceed 100 — the threshold still catches it.
if [ -z "$reason" ]; then
  pid="$( pidof AIS-catcher 2>/dev/null | awk '{print $1}' )"
  if [ -n "$pid" ]; then
    hz="$( getconf CLK_TCK 2>/dev/null || echo 100 )"
    t1="$( awk '{print $14+$15}' "/proc/$pid/stat" 2>/dev/null || true )"
    sleep "$SPIN_SAMPLE"
    t2="$( awk '{print $14+$15}' "/proc/$pid/stat" 2>/dev/null || true )"
    if [ -n "$t1" ] && [ -n "$t2" ]; then   # same pid alive across the sample
      pct=$(( (t2 - t1) * 100 / (hz * SPIN_SAMPLE) ))
      if [ "$pct" -ge "$SPIN_PCT" ]; then
        reason="cpu spin (${pct}% over ${SPIN_SAMPLE}s; healthy decode ~10%)"
      fi
    fi
  fi
fi

if [ -z "$reason" ]; then
  exit 0   # healthy or merely quiet
fi

# Source NOT SERVING (found 2026-09-30): "Connection refused" = rtltcp@ on the
# Pi is restart-looping because the dongle is OFF THE USB BUS (a -110/-62
# wedge). A bounce can't fix hardware — it just thrashed ais.service 2,218
# times over 9.5 silent days. Stand down; the Pi's error-priority "no dongle
# with serial" line drives the Loki SdrDongleMissing alert → ops-bot.
refused="$( journalctl -u ais.service --since "$WINDOW" --no-pager 2>/dev/null \
            | grep -c 'Connection refused' || true )"
if [ "${refused:-0}" -ge 1 ]; then
  log "stall ($reason) but source refuses connections — dongle likely off the bus; not bouncing (SdrDongleMissing owns this)"
  exit 0
fi

# Cooldown: let a just-performed recovery settle (a fresh reconnect emits a small
# transient error burst) before acting again, so we never thrash.
now="$( date +%s )"
if [ -f "$STAMP" ]; then
  last="$( cat "$STAMP" 2>/dev/null || echo 0 )"
  if [ $(( now - last )) -lt "$COOLDOWN" ]; then
    log "stall signalled ($reason) but inside ${COOLDOWN}s cooldown — waiting"
    exit 0
  fi
fi
echo "$now" > "$STAMP"

log "STALL: $reason — bouncing source + restarting AIS-catcher"

# 1) Bounce the Pi rtl_tcp source. The key is a forced command on radio.srvr
#    locked to `systemctl restart rtltcp@rtl-v4-ais-attic`, so the arg is ignored.
if timeout 15 ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
     -o ConnectTimeout=8 -i "$BOUNCE_KEY" "$PI_USER@$PI_HOST" ais-bounce 2>/dev/null; then
  log "source bounced (rtltcp@rtl-v4-ais-attic on $PI_HOST)"
  bounced=1
else
  log "WARN source bounce failed (key/host/sudo?) — restarting AIS-catcher anyway"
  bounced=0
fi

# 2) AIS-catcher does not re-init a bounced rtl_tcp source — restart it.
sleep 4
systemctl restart ais.service
log "ais.service restarted"

# 3) Best-effort visibility (self-hosted ntfy ONLY — never ntfy.sh; empty=skip).
if [ -n "$NTFY_TOPIC" ]; then
  curl -fsS -m 8 \
    -H "Title: AIS auto-recovered" -H "Tags: anchor,arrows_counterclockwise" \
    -d "AIS stall: $reason — source bounce=$bounced + AIS-catcher restart" \
    "$NTFY_URL/$NTFY_TOPIC" >/dev/null 2>&1 || true
fi
