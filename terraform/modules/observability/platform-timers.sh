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
#                                                service is running right now
#                                            0 = active but nothing scheduled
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

    # NEXT is "n/a" (older systemd) or "-" (newer) when nothing is scheduled.
    scheduled=1
    case "${f[0]}" in
      n/a | -)
        case "$("$SYSTEMCTL" is-active "$service" 2>/dev/null)" in
          active | activating) scheduled=1 ;;   # OnUnitInactiveSec re-arms when it exits
          *) scheduled=0 ;;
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
