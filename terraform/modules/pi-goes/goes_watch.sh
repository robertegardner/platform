#!/usr/bin/env bash
# platform-managed (pi-goes): goes-watch — GOES product-freshness watchdog.
#
# 1) Self-heal a SILENT SatDump stall: the process stays 'active' (Restart=always
#    never fires) while the RTL sample stream is dead (seen 2026-06-29, dark
#    ~50 min). No new product in STALE_MIN -> restart goes.service. A GRACE_MIN
#    window after each (re)start prevents restart loops.
#
# 2) ALERT when a restart can't fix it (2026-09-28/29: the SMArTee wedged -71 at
#    ~17:30 CDT and goes.service crash-looped "Could not find a handler for
#    source type : rtlsdr" for ~14.5 h with NO notification — the old
#    is-active=active gate skipped the crash loop entirely, and the watchdog
#    never pushed anything anyway). Newest product older than ALERT_MIN with
#    goes.service active/activating/failed -> push the hardware-needs-hands
#    sdr-critical topic (self-hosted ntfy.bobgardner.org ONLY — never ntfy.sh),
#    remind every REMIND_MIN (high, urgent once dark URGENT_MIN), push once more
#    on recovery. A cleanly stopped/disabled goes.service is maintenance: silent.
#    Pushes are best-effort and can never fail the watchdog.
set -uo pipefail

# Optional overrides (keep-if-absent, bash-sourced — QUOTE every value).
ENVF="${GOES_WATCH_ENV:-/etc/goes-watch.env}"
[ -f "$ENVF" ] && . "$ENVF"

OUT="${GOES_WATCH_OUT:-/home/rgardner/goes_output}"
STALE_MIN="${GOES_WATCH_STALE_MIN:-10}"          # no product -> restart
GRACE_MIN="${GOES_WATCH_GRACE_MIN:-5}"           # no restart this soon after a start
ALERT_MIN="${GOES_WATCH_ALERT_MIN:-30}"          # no product -> push sdr-critical
REMIND_MIN="${GOES_WATCH_REMIND_MIN:-360}"       # between reminders (6 h)
URGENT_MIN="${GOES_WATCH_URGENT_MIN:-1440}"      # dark this long -> urgent (24 h)
NTFY_URL="${GOES_WATCH_NTFY_URL:-https://ntfy.bobgardner.org}"
CRIT_TOPIC="${GOES_WATCH_CRIT_TOPIC-sdr-critical}"   # empty = journal-only
# /var/lib, NOT /run: a reboot is a common cure for a wedge, and a tmpfs state
# dir lost the "notified" marker -> no recovery push (2026-09-29).
STATE_DIR="${GOES_WATCH_STATE_DIR:-/var/lib/goes-watch}"
mkdir -p "$STATE_DIR"
NFILE="$STATE_DIR/notified"      # epoch of the last alert/reminder push
SFILE="$STATE_DIR/dark-since"    # newest-product epoch when the alert fired

push() { # <title> <tags> <priority> <body>
  [ -n "$CRIT_TOPIC" ] || return 0
  curl -fsS -m 8 -H "Title: $1" -H "Tags: $2" -H "Priority: $3" \
    -d "$4" "$NTFY_URL/$CRIT_TOPIC" >/dev/null 2>&1 || true
}
human() { local m=$(( $1 / 60 )); [ "$m" -ge 60 ] && echo "~$(( m / 60 ))h$(( m % 60 ))m" || echo "~${m}m"; }

# Product = any non-dot file under OUT. Dotfiles are excluded: the rack's pull
# touches $OUT/.last-pull-ok every minute, which is NOT evidence SatDump is
# alive (it blinded the watchdog through the 2026-07-03 dongle-wedge stall).
fresh_within() { [ -n "$(find "$OUT" -type f ! -name '.*' -mmin -"$1" -print -quit 2>/dev/null)" ]; }
# Full walk — only reached while stale, so the ~9k-file tree is walked rarely.
newest_epoch() { find "$OUT" -type f ! -name '.*' -printf '%T@\n' 2>/dev/null | sort -n | tail -1 | cut -d. -f1; }

state="$(systemctl is-active goes.service 2>/dev/null || true)"
case "$state" in
  active|activating|failed) ;;
  # Cleanly stopped/disabled = maintenance: nothing to heal or alert.
  *) rm -f "$NFILE" "$SFILE"; exit 0 ;;
esac

now=$(date +%s)

if fresh_within "$STALE_MIN"; then
  if [ -f "$NFILE" ]; then
    dark=""
    [ -f "$SFILE" ] && dark=" after $(human $(( now - $(cat "$SFILE") ))) dark"
    echo "GOES-WATCH: products resumed$dark"
    push "GOES recovered" "white_check_mark,satellite" "default" \
      "goes.srvr is producing GOES-19 HRIT products again$dark."
  fi
  rm -f "$NFILE" "$SFILE"
  exit 0
fi

# --- stale: self-heal (only a running unit, outside the grace window) --------
if [ "$state" = active ]; then
  in_grace=0
  ae=$(systemctl show goes.service -p ActiveEnterTimestamp --value 2>/dev/null)
  if [ -n "$ae" ]; then
    st=$(date -d "$ae" +%s 2>/dev/null || echo 0)
    [ "$st" -gt 0 ] && [ $(( now - st )) -lt $(( GRACE_MIN * 60 )) ] && in_grace=1
  fi
  if [ "$in_grace" = 0 ]; then
    echo "goes-watch: no new products in $STALE_MIN min — SatDump stalled; restarting goes.service"
    systemctl restart goes.service
  fi
fi

# --- alert once the outage outlives what a restart should fix ----------------
fresh_within "$ALERT_MIN" && exit 0

newest="$(newest_epoch)"
if [ -n "$newest" ]; then
  since=$(( now - newest ))
  age="$(human "$since")"
  last="last product $(date -d "@$newest" '+%a %H:%M %Z')"
else
  newest="$now"; since=0; age="unknown"; last="no products on disk"
fi
err="$(journalctl -u goes.service -n 300 --no-pager 2>/dev/null | grep -F '(E)' | tail -1 | sed 's/.*(E) //')"
[ -n "$err" ] && err=" Last SatDump error: $err"
hint="Likely a dongle wedge: 'rtl_test -d 99' showing a blank SN confirms it; soft USB resets don't clear -71 — reseat the SMArTee (try another port) or pull mains."

if [ ! -f "$NFILE" ]; then
  echo "GOES-WATCH: ALERT — no GOES products for $age ($last), goes.service $state"
  push "GOES DOWN — no products for $age" "rotating_light,satellite" "high" \
    "goes.srvr has produced no GOES-19 products for $age ($last); goes.service is $state.$err $hint"
  echo "$now" > "$NFILE"
  echo "$newest" > "$SFILE"
elif [ $(( now - $(cat "$NFILE") )) -ge $(( REMIND_MIN * 60 )) ]; then
  prio=high
  [ "$since" -ge $(( URGENT_MIN * 60 )) ] && prio=urgent
  echo "GOES-WATCH: reminder ($prio) — still no GOES products ($age dark, goes.service $state)"
  push "GOES still DOWN ($age)" "rotating_light,satellite" "$prio" \
    "goes.srvr still has no GOES-19 products ($age dark, $last); goes.service is $state.$err $hint"
  echo "$now" > "$NFILE"
fi
exit 0
