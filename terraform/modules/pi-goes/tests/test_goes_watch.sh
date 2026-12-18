#!/usr/bin/env bash
# Harness for goes_watch.sh: fakes systemctl/curl/journalctl via PATH shims and
# drives the script through healthy / stall / crash-loop / alert / reminder /
# recovery cycles by back-dating product mtimes.
# Run: bash tests/test_goes_watch.sh   (from the pi-goes module dir)
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../goes_watch.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"
  mkdir -p "$T/bin" "$T/state" "$T/calls" "$T/out/IMAGES" "$T/sysfs"
  # No dongle on the fake bus and no pin file unless a case calls dongle_on_bus.
  export GOES_WATCH_SYSFS="$T/sysfs" GOES_WATCH_PIN_ENV="$T/pin.env"
  export GOES_WATCH_RESET_COOLDOWN_MIN=30
  unset GOES_WATCH_USB_RESET FAKE_JOURNAL FAKE_NO_USBRESET
  export GOES_WATCH_STATE_DIR="$T/state"
  export GOES_WATCH_ENV="$T/absent.env"
  export GOES_WATCH_OUT="$T/out"
  export GOES_WATCH_STALE_MIN=10 GOES_WATCH_GRACE_MIN=5 GOES_WATCH_ALERT_MIN=30
  export GOES_WATCH_REMIND_MIN=360 GOES_WATCH_URGENT_MIN=1440
  export FAKE_DIR="$T"
  export FAKE_STATE=active
  # Started long ago -> outside the grace window.
  export FAKE_ACTIVE_ENTER="$(date -d '-2 hours' '+%a %Y-%m-%d %H:%M:%S %Z')"

  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
case "$1" in
  is-active)
    shift; [ "$1" = "--quiet" ] && shift
    echo "${FAKE_STATE}"
    [ "${FAKE_STATE}" = active ] && exit 0 || exit 3;;
  show) echo "${FAKE_ACTIVE_ENTER}";;
  restart) echo "$2" >> "$FAKE_DIR/calls/restarts.log";;
esac
exit 0
SHIM
  cat > "$T/bin/curl" <<'SHIM'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/calls/ntfy.log"
exit 0
SHIM
  cat > "$T/bin/journalctl" <<'SHIM'
#!/usr/bin/env bash
echo "${FAKE_JOURNAL:-Sep 29 07:08:19 goes goes-satdump.sh[1]: [12:08:19 - 29/09/2026] (E) Could not find a handler for source type : rtlsdr!}"
SHIM
  cat > "$T/bin/usbreset" <<'SHIM'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/calls/usbreset.log"
exit 0
SHIM
  chmod +x "$T/bin/systemctl" "$T/bin/curl" "$T/bin/journalctl" "$T/bin/usbreset"
}

run_watch() { PATH="$T/bin:$PATH" bash "$SCRIPT" >> "$T/calls/out.log" 2>&1; }

restarts() { if [ -f "$T/calls/restarts.log" ]; then wc -l < "$T/calls/restarts.log" | tr -d ' '; else echo 0; fi; }
pushes()   { if [ -f "$T/calls/ntfy.log" ]; then wc -l < "$T/calls/ntfy.log" | tr -d ' '; else echo 0; fi; }
last_push() { tail -1 "$T/calls/ntfy.log" 2>/dev/null; }

check() { # check <desc> <expr...>
  local desc="$1"; shift
  if eval "$@"; then PASS=$((PASS+1)); echo "ok   - $desc"
  else FAIL=$((FAIL+1)); echo "FAIL - $desc  [$*]"; fi
}

resets()   { if [ -f "$T/calls/usbreset.log" ]; then wc -l < "$T/calls/usbreset.log" | tr -d ' '; else echo 0; fi; }
# Put the pinned GOES dongle on the fake bus as bus 3 device 2 (plus a stranger).
dongle_on_bus() {
  echo 'GOES_SERIAL=47360874' > "$T/pin.env"
  mkdir -p "$T/sysfs/3-2" "$T/sysfs/1-1"
  echo 47360874 > "$T/sysfs/3-2/serial"; echo 3 > "$T/sysfs/3-2/busnum"; echo 2 > "$T/sysfs/3-2/devnum"
  echo 22012952 > "$T/sysfs/1-1/serial"; echo 1 > "$T/sysfs/1-1/busnum"; echo 7 > "$T/sysfs/1-1/devnum"
}
reset_ago() { date -d "$1" +%s > "$T/state/reset-at"; }

product_at() { touch -d "$1" "$T/out/IMAGES/product.png"; }   # newest product mtime
# Pretend the last alert/reminder went out <ago> (reminder cadence is wall-clock).
notified_ago() { date -d "$1" +%s > "$T/state/notified"; }

echo "# healthy: fresh product -> no restart, no push"
setup; product_at '-2 min'; run_watch
check "no restart" '[ "$(restarts)" = 0 ]'
check "no push" '[ "$(pushes)" = 0 ]'

echo "# rack pull dotfile does not count as a product"
setup; product_at '-3 hours'; touch "$T/out/.last-pull-ok"; FAKE_STATE=activating run_watch
check "alerts despite fresh dotfile" '[ "$(pushes)" = 1 ]'

echo "# silent stall (active, 15 min stale): restart, no alert yet"
setup; product_at '-15 min'; run_watch
check "restarted" '[ "$(restarts)" = 1 ]'
check "no push under ALERT_MIN" '[ "$(pushes)" = 0 ]'

echo "# stall inside grace window: no restart"
setup; product_at '-15 min'; FAKE_ACTIVE_ENTER="$(date -d '-1 min' '+%a %Y-%m-%d %H:%M:%S %Z')" run_watch
check "grace suppresses restart" '[ "$(restarts)" = 0 ]'

echo "# crash loop (activating, 3 h stale): ALERT to sdr-critical, no restart"
setup; product_at '-3 hours'; FAKE_STATE=activating run_watch
check "one push" '[ "$(pushes)" = 1 ]'
check "to sdr-critical" 'last_push | grep -F "ntfy.bobgardner.org/sdr-critical" >/dev/null'
check "priority high" 'last_push | grep -F "Priority: high" >/dev/null'
check "names the unit state" 'last_push | grep -F "activating" >/dev/null'
check "carries last SatDump error" 'last_push | grep -F "Could not find a handler" >/dev/null'
check "no restart of a crash-looping unit" '[ "$(restarts)" = 0 ]'
check "notified state written" '[ -f "$T/state/notified" ]'

echo "# failed (start-limited) unit also alerts"
setup; product_at '-3 hours'; FAKE_STATE=failed run_watch
check "failed -> push" '[ "$(pushes)" = 1 ]'

echo "# cleanly stopped = maintenance: no alert, state cleared"
setup; product_at '-3 hours'; echo 123 > "$T/state/notified"; FAKE_STATE=inactive run_watch
check "no push" '[ "$(pushes)" = 0 ]'
check "state cleared" '[ ! -f "$T/state/notified" ]'

echo "# already alerted, 1 h ago: no repeat"
setup; product_at '-3 hours'; FAKE_STATE=activating run_watch; notified_ago '-1 hour'; FAKE_STATE=activating run_watch
check "still one push" '[ "$(pushes)" = 1 ]'

echo "# reminder after REMIND_MIN"
setup; product_at '-8 hours'; FAKE_STATE=activating run_watch; notified_ago '-7 hours'; FAKE_STATE=activating run_watch
check "two pushes" '[ "$(pushes)" = 2 ]'
check "reminder is high (<24 h dark)" 'last_push | grep -F "Priority: high" >/dev/null'
check "reminder logged to journal" 'grep -F "reminder" "$T/calls/out.log" >/dev/null'

echo "# reminder after 24 h dark escalates to urgent"
setup; product_at '-30 hours'; FAKE_STATE=activating run_watch; notified_ago '-7 hours'; FAKE_STATE=activating run_watch
check "urgent" 'last_push | grep -F "Priority: urgent" >/dev/null'

echo "# recovery: products resume after an alert -> recovery push, state cleared"
setup; product_at '-3 hours'; FAKE_STATE=activating run_watch; product_at '-1 min'; run_watch
check "two pushes" '[ "$(pushes)" = 2 ]'
check "recovery message" 'last_push | grep -F "recovered" >/dev/null'
check "state cleared" '[ ! -f "$T/state/notified" ]'

echo "# recovery without a prior alert: silent"
setup; product_at '-1 min'; run_watch
check "no push" '[ "$(pushes)" = 0 ]'

echo "# empty output tree (no products ever) still alerts"
setup; FAKE_STATE=activating run_watch
check "push" '[ "$(pushes)" = 1 ]'

echo "# empty CRIT_TOPIC disables pushes but still logs"
setup; product_at '-3 hours'; GOES_WATCH_CRIT_TOPIC= FAKE_STATE=activating run_watch
check "no push" '[ "$(pushes)" = 0 ]'
check "logged" 'grep -F "GOES-WATCH" "$T/calls/out.log" >/dev/null'

echo "# crash loop on the unopenable-dongle error, dongle on the bus: USB reset"
setup; dongle_on_bus; product_at '-15 min'; FAKE_STATE=activating run_watch
check "one usbreset" '[ "$(resets)" = 1 ]'
check "of the pinned dongle only (bus/dev)" 'grep -x "003/002" "$T/calls/usbreset.log" >/dev/null'
check "logged" 'grep -F "USB reset" "$T/calls/out.log" >/dev/null'
check "no alert under ALERT_MIN" '[ "$(pushes)" = 0 ]'
check "activating unit left to its own restart loop" '[ "$(restarts)" = 0 ]'

echo "# 'Could not open RTL-SDR device' is the same fault"
setup; dongle_on_bus; product_at '-15 min'
FAKE_JOURNAL="x (E) Fatal error running pipeline/device : Could not open RTL-SDR device! => rtlsdr_sdr.cpp:214" FAKE_STATE=activating run_watch
check "usbreset" '[ "$(resets)" = 1 ]'

echo "# start-limited (failed) unit: reset, then start it again"
setup; dongle_on_bus; product_at '-15 min'; FAKE_STATE=failed run_watch
check "usbreset" '[ "$(resets)" = 1 ]'
check "restarted" '[ "$(restarts)" = 1 ]'

echo "# cooldown: no second reset 10 min after the first"
setup; dongle_on_bus; product_at '-15 min'; reset_ago '-10 min'; FAKE_STATE=activating run_watch
check "no usbreset" '[ "$(resets)" = 0 ]'

echo "# an earlier reset that did not help is named in the alert"
setup; dongle_on_bus; product_at '-45 min'; reset_ago '-20 min'; FAKE_STATE=activating run_watch
check "no second reset yet" '[ "$(resets)" = 0 ]'
check "alert: reset did not cure it" 'last_push | grep -F "did not cure it" >/dev/null'

echo "# cooldown over: reset again"
setup; dongle_on_bus; product_at '-50 min'; reset_ago '-40 min'; FAKE_STATE=activating run_watch
check "usbreset" '[ "$(resets)" = 1 ]'
check "alert says a reset was tried" 'last_push | grep -F "automatic USB reset" >/dev/null'

echo "# a different SatDump error is not a dongle fault: no reset"
setup; dongle_on_bus; product_at '-15 min'; FAKE_JOURNAL="x (E) LRIT CRC is invalid... Skipping." FAKE_STATE=activating run_watch
check "no usbreset" '[ "$(resets)" = 0 ]'

echo "# silent stall of a RUNNING unit keeps the restart path, no reset"
setup; dongle_on_bus; product_at '-15 min'; run_watch
check "no usbreset" '[ "$(resets)" = 0 ]'
check "restarted" '[ "$(restarts)" = 1 ]'

echo "# dongle off the bus: nothing to reset"
setup; echo 'GOES_SERIAL=47360874' > "$T/pin.env"; product_at '-15 min'; FAKE_STATE=activating run_watch
check "no usbreset" '[ "$(resets)" = 0 ]'

echo "# GOES_WATCH_USB_RESET=0 turns the step off"
setup; dongle_on_bus; product_at '-15 min'; GOES_WATCH_USB_RESET=0 FAKE_STATE=activating run_watch
check "no usbreset" '[ "$(resets)" = 0 ]'

echo "# healed by the reset before any alert: one default-priority note"
setup; dongle_on_bus; product_at '-15 min'; FAKE_STATE=activating run_watch; product_at '-1 min'; run_watch
check "one push" '[ "$(pushes)" = 1 ]'
check "says self-healed" 'last_push | grep -F "self-healed" >/dev/null'
check "default priority" 'last_push | grep -F "Priority: default" >/dev/null'
check "reset state cleared" '[ ! -f "$T/state/reset-at" ]'

echo "# healed after an alert: the recovery push names the reset"
setup; dongle_on_bus; product_at '-3 hours'; FAKE_STATE=activating run_watch; product_at '-1 min'; run_watch
check "alert + recovery" '[ "$(pushes)" = 2 ]'
check "recovery names the reset" 'last_push | grep -F "automatic USB reset" >/dev/null'

echo
echo "passed $PASS, failed $FAIL"
[ "$FAIL" = 0 ]
