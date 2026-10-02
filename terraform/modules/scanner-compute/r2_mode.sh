#!/usr/bin/env bash
# Single authority for the R2/discone source (scanner-compute / .83).
# platform-managed — terraform re-apply rewrites it (was keep-if-absent until
# 2026-10-02; the live copy then matched this minus the state/lock additions).
#
# Stops all R2 users, bounces the Pi source fresh (forced-command key; it
# degrades on client switches), then starts the mode. Also records
#   r2-state.json     {mode, since}  — r2-return's 30-min clock + cooldown
#   r2-history.jsonl  {ts, mode}     — the P25 archive's coverage bands
# and clears r2-latch.json (written by scanner-api) when P25 is chosen.
# Switches are serialized with flock so r2-return / the watchdogs / the UI
# can never interleave a stop-bounce-start.
set -uo pipefail
MODE="${1:-}"
STATE_DIR="${R2_MODE_STATE_DIR:-/var/lib/scanner-compute}"
LOCK="${R2_MODE_LOCK:-/run/r2-mode.lock}"
SETTLE_STOP="${R2_MODE_SETTLE_STOP:-2}"
SETTLE_BOUNCE="${R2_MODE_SETTLE_BOUNCE:-5}"
ALL="wx-on-r2.service vdl2-on-r2.service acars-on-r2.service monitor.service op25-watch.timer op25-ems.service rtltcp-bridge.service"

case "$MODE" in
  noaa|p25|ais|atc|acars|vdl2) ;;
  *) echo "usage: r2-mode.sh {noaa|p25|ais|atc|acars|vdl2}" >&2; exit 2 ;;
esac

exec 9>"$LOCK"
flock -w 90 9 || { echo "r2-mode: another switch is still running" >&2; exit 1; }

now="$(date +%s)"
mkdir -p "$STATE_DIR"
printf '{"mode": "%s", "since": %s}\n' "$MODE" "$now" > "$STATE_DIR/r2-state.json.tmp" \
  && mv "$STATE_DIR/r2-state.json.tmp" "$STATE_DIR/r2-state.json"
printf '{"ts": %s, "mode": "%s"}\n' "$now" "$MODE" >> "$STATE_DIR/r2-history.jsonl"
if [ "$(wc -l < "$STATE_DIR/r2-history.jsonl")" -gt 3000 ]; then
  tail -n 2000 "$STATE_DIR/r2-history.jsonl" > "$STATE_DIR/r2-history.jsonl.tmp" \
    && mv "$STATE_DIR/r2-history.jsonl.tmp" "$STATE_DIR/r2-history.jsonl"
fi
chmod 0644 "$STATE_DIR/r2-state.json" "$STATE_DIR/r2-history.jsonl" 2>/dev/null || true
[ "$MODE" = p25 ] && rm -f "$STATE_DIR/r2-latch.json"

systemctl stop $ALL 2>/dev/null || true
sleep "$SETTLE_STOP"
if timeout 12 ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -i /root/.ssh/id_ed25519 rgardner@radio.srvr bounce 2>/dev/null; then
  echo "r2-mode: R2 source bounced fresh"
else
  echo "r2-mode: WARN source bounce failed (op25 may run deaf)" >&2
fi
sleep "$SETTLE_BOUNCE"
case "$MODE" in
  noaa) systemctl reset-failed wx-on-r2.service 2>/dev/null || true; systemctl start wx-on-r2.service ;;
  p25)  systemctl reset-failed rtltcp-bridge.service op25-ems.service 2>/dev/null || true
        systemctl start rtltcp-bridge.service op25-ems.service op25-watch.timer ;;
  ais)  systemctl reset-failed rtltcp-bridge.service 2>/dev/null || true
        systemctl start rtltcp-bridge.service ;;
  vdl2) systemctl reset-failed vdl2-on-r2.service 2>/dev/null || true
        systemctl start vdl2-on-r2.service ;;
  acars) systemctl reset-failed acars-on-r2.service 2>/dev/null || true
        systemctl start acars-on-r2.service ;;
  atc)  systemctl reset-failed monitor.service 2>/dev/null || true; systemctl start monitor.service ;;
esac
echo "r2-mode -> $MODE"
