#!/usr/bin/env bash
# platform-timers — timer health for node_exporter's textfile collector.
#
# node_exporter's systemd collector already exports every unit's state and each
# timer's last trigger. What it cannot see is a timer that is "active" but will
# NEVER FIRE AGAIN — the failure that cost two days of Meteor passes in 2026-09
# (wxsat-sync.timer went elapsed-forever after a host reboot: active, enabled,
# NEXT = n/a). This writes one gauge per admin-installed timer:
#
#   platform_timer_scheduled{timer,service}  1 = has a next elapse, or its
#                                                service is running right now, or
#                                                it is in the middle of firing
#                                            0 = active but nothing scheduled
#                                                (timer state "elapsed")
#
# Only timers whose unit file lives under /etc/systemd/system are reported (the
# ones this platform installs); distro timers are left alone. A stopped/disabled
# timer is not reported at all — pausing a service must not raise an alert.
#
# Run every minute by platform-timers.timer. The file's own mtime
# (node_textfile_mtime_seconds) is the heartbeat for this script.
set -u

SYSTEMCTL="${SYSTEMCTL:-systemctl}"
OUT_DIR="${TEXTFILE_DIR:-/var/lib/prometheus/node-exporter}"
OUT="$OUT_DIR/platform-timers.prom"
UNIT_DIR_RE="${PLATFORM_UNIT_DIR_RE:-^/etc/systemd/system/}"

esc() { local s="${1//\\/\\\\}"; printf '%s' "${s//\"/\\\"}"; }

tmp="$(mktemp "$OUT.XXXXXX")" || exit 1
trap 'rm -f "$tmp"' EXIT

{
  echo "# HELP platform_timer_scheduled 1 if the timer will fire again (or its service is running now), 0 if it is active with nothing scheduled."
  echo "# TYPE platform_timer_scheduled gauge"
  "$SYSTEMCTL" list-timers --all --no-legend --no-pager 2>/dev/null | while read -r -a f; do
    n="${#f[@]}"
    [ "$n" -ge 2 ] || continue
    timer="${f[$((n - 2))]}"
    service="${f[$((n - 1))]}"
    case "$timer" in *.timer) ;; *) continue ;; esac

    fragment="" state=""
    while IFS='=' read -r key value; do
      case "$key" in
        FragmentPath) fragment="$value" ;;
        ActiveState) state="$value" ;;
      esac
    done < <("$SYSTEMCTL" show "$timer" -p FragmentPath -p ActiveState 2>/dev/null)
    [ "$state" = "active" ] || continue
    [[ "$fragment" =~ $UNIT_DIR_RE ]] || continue

    # NEXT is "n/a" (older systemd) or "-" (newer) when nothing is scheduled. That is
    # ALSO what every healthy timer shows for ~150 ms each time it fires (timer
    # "running", service starting), and this script fires in the same systemd wake-up
    # as the 1-minute watchdog timers - so the list above catches them mid-fire every
    # single run. By the time we look at the service, a short oneshot has already
    # finished, which read as "nothing scheduled, nothing running" = 0 for the whole
    # minute (2026-11-21: wx-watch read 0 for 99% of 12 h and the alert flapped all
    # day). So the list is only a hint: a timer is called unscheduled only when its
    # CURRENT state is "elapsed" - active, nothing left to fire - which is the real
    # failure, and which a firing timer never passes through.
    scheduled=1
    case "${f[0]}" in
      n/a | -)
        case "$("$SYSTEMCTL" is-active "$service" 2>/dev/null)" in
          active | activating) scheduled=1 ;;   # OnUnitInactiveSec re-arms when it exits
          *)
            case "$("$SYSTEMCTL" show "$timer" -p SubState --value 2>/dev/null)" in
              waiting | running) scheduled=1 ;; # it was mid-fire when listed
              *) scheduled=0 ;;                 # elapsed (or unreadable): nothing will fire
            esac
            ;;
        esac
        ;;
    esac
    printf 'platform_timer_scheduled{timer="%s",service="%s"} %d\n' \
      "$(esc "$timer")" "$(esc "$service")" "$scheduled"
  done
} > "$tmp"

chmod 0644 "$tmp"
mv -f "$tmp" "$OUT"
trap - EXIT
