#!/usr/bin/env bash
# platform-timers.sh against a fake systemctl.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PASS=0 FAIL=0

cat > "$WORK/systemctl" << 'EOF'
#!/usr/bin/env bash
case "$1" in
  list-timers)
    cat << 'T'
Fri 2026-11-20 12:00:00 CST 30s left Fri 2026-11-20 11:59:00 CST 29s ago fm-watch.timer fm-watch.service
n/a n/a Sun 2026-09-13 02:10:11 CDT 2 months 7 days ago wxsat-sync.timer wxsat-sync.service
- - Fri 2026-11-20 11:40:00 CST 20min ago atc-rec.timer atc-rec.service
n/a n/a n/a n/a paused.timer paused.service
Sat 2026-11-21 00:00:00 CST 12h left Fri 2026-11-20 00:00:00 CST 12h ago logrotate.timer logrotate.service
- - - - we\x2dird@a.timer we\x2dird@a.service
n/a n/a Sun 2026-11-22 06:56:52 CST 1s ago wx-watch.timer wx-watch.service
- - Sun 2026-11-22 06:56:52 CST 1s ago op25-watch.timer op25-watch.service
n/a n/a Sun 2026-11-22 06:00:00 CST 56min ago gone.timer gone.service
T
    ;;
  show)
    if [ "$3 $4 $5" = "-p SubState --value" ]; then
      case "$2" in
        wx-watch.timer)   echo waiting ;;   # listed mid-fire, re-armed since
        op25-watch.timer) echo running ;;   # still mid-fire
        gone.timer)       ;;                # state unreadable
        *)                echo elapsed ;;
      esac
      exit 0
    fi
    case "$2" in
      logrotate.timer) echo "FragmentPath=/usr/lib/systemd/system/logrotate.timer"; echo "ActiveState=active" ;;
      paused.timer)    echo "FragmentPath=/etc/systemd/system/paused.timer"; echo "ActiveState=inactive" ;;
      *)               echo "FragmentPath=/etc/systemd/system/$2"; echo "ActiveState=active" ;;
    esac
    ;;
  is-active)
    case "$2" in atc-rec.service) echo activating ;; *) echo inactive; exit 3 ;; esac
    ;;
esac
EOF
chmod +x "$WORK/systemctl"

SYSTEMCTL="$WORK/systemctl" TEXTFILE_DIR="$WORK" bash "$HERE/../platform-timers.sh"
OUT="$WORK/platform-timers.prom"

expect() {  # expect <description> <fixed string that must be present>
  if grep -F -- "$2" "$OUT" > /dev/null; then PASS=$((PASS + 1)); else FAIL=$((FAIL + 1)); echo "FAIL: $1"; fi
}
refute() {
  if grep -F -- "$2" "$OUT" > /dev/null; then FAIL=$((FAIL + 1)); echo "FAIL: $1"; else PASS=$((PASS + 1)); fi
}

expect "scheduled timer = 1" 'platform_timer_scheduled{timer="fm-watch.timer",service="fm-watch.service"} 1'
expect "elapsed-forever timer = 0" 'platform_timer_scheduled{timer="wxsat-sync.timer",service="wxsat-sync.service"} 0'
expect "no next elapse but service running = 1" 'platform_timer_scheduled{timer="atc-rec.timer",service="atc-rec.service"} 1'
expect "listed mid-fire, service already finished, timer re-armed = 1" 'platform_timer_scheduled{timer="wx-watch.timer",service="wx-watch.service"} 1'
expect "listed mid-fire, timer still running = 1" 'platform_timer_scheduled{timer="op25-watch.timer",service="op25-watch.service"} 1'
expect "no next elapse and unreadable state = 0" 'platform_timer_scheduled{timer="gone.timer",service="gone.service"} 0'
refute "stopped timer is not reported" 'paused.timer'
refute "distro timer is not reported" 'logrotate.timer'
expect "backslash in a unit name is escaped" 'timer="we\\x2dird@a.timer"'
expect "TYPE line present" '# TYPE platform_timer_scheduled gauge'
[ "$(stat -c %a "$OUT")" = "644" ] && PASS=$((PASS + 1)) || { FAIL=$((FAIL + 1)); echo "FAIL: mode 644"; }
[ -z "$(find "$WORK" -name 'platform-timers.prom.*')" ] && PASS=$((PASS + 1)) || { FAIL=$((FAIL + 1)); echo "FAIL: temp file left behind"; }

echo "platform-timers: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
