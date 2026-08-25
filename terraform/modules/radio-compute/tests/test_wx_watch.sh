#!/usr/bin/env bash
# Harness for wx_watch.sh: fakes systemctl/curl via PATH shims, drives the
# script through healthy / stall / crash-loop / escalation / recovery cycles.
# Run: bash tests/test_wx_watch.sh   (from the radio-compute module dir)
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../wx_watch.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"
  mkdir -p "$T/bin" "$T/state" "$T/calls"
  export WX_WATCH_STATE_DIR="$T/state"
  export WX_WATCH_ENV="$T/absent.env"
  export FAKE_DIR="$T"
  export FAKE_STATE=active FAKE_ENABLED=0 FAKE_ICECAST_DOWN=0
  export FAKE_JSON='{"icestats":{"source":[{"listenurl":"http://icecast.rg2.io:8000/wx.mp3"}]}}'

  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
case "$1" in
  is-enabled) exit "${FAKE_ENABLED}";;
  is-active)
    shift; [ "$1" = "--quiet" ] && shift
    echo "${FAKE_STATE}"
    [ "${FAKE_STATE}" = active ] && exit 0 || exit 3;;
  restart) echo "$2" >> "$FAKE_DIR/calls/restarts.log";;
esac
exit 0
SHIM
  cat > "$T/bin/curl" <<'SHIM'
#!/usr/bin/env bash
url="${@: -1}"
if [[ "$url" == *status-json* ]]; then
  [ "${FAKE_ICECAST_DOWN}" = 1 ] && exit 22
  printf '%s' "${FAKE_JSON}"
else
  echo "$*" >> "$FAKE_DIR/calls/ntfy.log"
fi
exit 0
SHIM
  chmod +x "$T/bin/systemctl" "$T/bin/curl"
}

run_watch() { PATH="$T/bin:$PATH" bash "$SCRIPT" >> "$T/calls/out.log" 2>&1; }

restarts() { if [ -f "$T/calls/restarts.log" ]; then wc -l < "$T/calls/restarts.log" | tr -d ' '; else echo 0; fi; }
pushes()   { if [ -f "$T/calls/ntfy.log" ]; then wc -l < "$T/calls/ntfy.log" | tr -d ' '; else echo 0; fi; }

check() { # check <desc> <expr...>
  local desc="$1"; shift
  if eval "$@"; then PASS=$((PASS+1)); echo "ok   - $desc"
  else FAIL=$((FAIL+1)); echo "FAIL - $desc  [$*]"; fi
}

mount_absent() { export FAKE_JSON='{"icestats":{"source":[{"listenurl":"http://icecast.rg2.io:8000/fm.mp3"}]}}'; }
mount_present() { export FAKE_JSON='{"icestats":{"source":[{"listenurl":"http://icecast.rg2.io:8000/wx.mp3"}]}}'; }

echo "# healthy chain: no restart, no push, no state"
setup
run_watch
check "no restart when mount present" '[ "$(restarts)" = 0 ]'
check "no push when mount present"    '[ "$(pushes)" = 0 ]'
rm -rf "$T"

echo "# stall: unit active, mount absent 3 checks -> one restart"
setup; mount_absent
run_watch; run_watch
check "no restart before threshold" '[ "$(restarts)" = 0 ]'
run_watch
check "restart on 3rd miss" '[ "$(restarts)" = 1 ]'
check "no push on first restart" '[ "$(pushes)" = 0 ]'
rm -rf "$T"

echo "# crash-loop: unit 'activating' must still count misses (16-day blind spot)"
setup; mount_absent; export FAKE_STATE=activating
run_watch; run_watch; run_watch
check "activating unit accumulates misses -> restart fires" '[ "$(restarts)" = 1 ]'
rm -rf "$T"

echo "# failed unit also counts"
setup; mount_absent; export FAKE_STATE=failed
run_watch; run_watch; run_watch
check "failed unit -> restart fires" '[ "$(restarts)" = 1 ]'
rm -rf "$T"

echo "# cleanly stopped unit is maintenance: skipped"
setup; mount_absent; export FAKE_STATE=inactive
run_watch; run_watch; run_watch
check "inactive unit never restarted" '[ "$(restarts)" = 0 ]'
rm -rf "$T"

echo "# escalation: 3 failed restart cycles -> one push to BOTH topics"
setup; mount_absent
for i in 1 2 3 4 5 6 7 8 9; do run_watch; done   # 3 restart cycles
check "3 restarts happened" '[ "$(restarts)" = 3 ]'
check "escalation pushed to both topics" '[ "$(pushes)" = 2 ]'
check "push mentions the mount" 'grep -q "wx.mp3" "$T/calls/ntfy.log"'
check "domain topic got it" 'grep -q "weather-cape" "$T/calls/ntfy.log"'
check "sdr-critical got it" 'grep -q "sdr-critical" "$T/calls/ntfy.log"'
for i in 1 2 3; do run_watch; done               # 4th cycle: no re-push yet
check "no duplicate push next cycle" '[ "$(pushes)" = 2 ]'
rm -rf "$T"

echo "# reminder: after WX_WATCH_REMIND_RESTARTS more cycles, push again (both topics)"
setup; mount_absent; export WX_WATCH_REMIND_RESTARTS=2
for i in 1 2 3 4 5 6 7 8 9; do run_watch; done   # escalate at 3rd restart
for i in 1 2 3 4 5 6; do run_watch; done         # 2 more restart cycles
check "reminder push fired to both topics" '[ "$(pushes)" = 4 ]'
check "reminder is high priority before the urgent threshold" \
  'grep "still DOWN" "$T/calls/ntfy.log" | grep -q "Priority: high"'
check "reminder logged to journal" 'grep -q "reminder (high)" "$T/calls/out.log"'
rm -rf "$T"

echo "# priority ladder: reminders past URGENT_AFTER cycles go max priority"
setup; mount_absent; export WX_WATCH_REMIND_RESTARTS=2 WX_WATCH_URGENT_AFTER_RESTARTS=5
for i in 1 2 3 4 5 6 7 8 9; do run_watch; done   # escalate at restarts=3 (high)
for i in 1 2 3 4 5 6; do run_watch; done         # restarts=5 -> urgent reminder
check "urgent reminder fired" 'grep "still DOWN" "$T/calls/ntfy.log" | grep -q "Priority: urgent"'
check "escalation itself stayed high" 'grep "not helping" "$T/calls/ntfy.log" | grep -q "Priority: high"'
rm -rf "$T"

echo "# recovery: mount returns after escalation -> recovery push (both) + clean state"
setup; mount_absent
for i in 1 2 3 4 5 6 7 8 9; do run_watch; done
mount_present
run_watch
check "recovery pushed to both topics" '[ "$(pushes)" = 4 ]'
check "recovery push says recovered" 'grep -qi "recover" "$T/calls/ntfy.log"'
check "recovery reached sdr-critical" 'grep "recovered" "$T/calls/ntfy.log" | grep -q "sdr-critical"'
check "state dir cleared" '[ -z "$(ls "$T/state")" ]'
run_watch
check "no further pushes when healthy" '[ "$(pushes)" = 4 ]'
rm -rf "$T"

echo "# empty CRIT topic: critical pushes degrade to the domain topic only"
setup; mount_absent; export WX_WATCH_CRIT_TOPIC=""
for i in 1 2 3 4 5 6 7 8 9; do run_watch; done
check "single push without crit topic" '[ "$(pushes)" = 1 ]'
unset WX_WATCH_CRIT_TOPIC
rm -rf "$T"

echo "# recovery without escalation: silent (no push ever)"
setup; mount_absent
run_watch; run_watch; run_watch    # one restart, below escalation
mount_present; run_watch
check "no push for quietly-recovered stall" '[ "$(pushes)" = 0 ]'
rm -rf "$T"

echo "# icecast unreachable: not the chain's fault, no action, state kept"
setup; mount_absent
run_watch; run_watch               # 2 misses banked
export FAKE_ICECAST_DOWN=1
run_watch
check "no restart while icecast down" '[ "$(restarts)" = 0 ]'
export FAKE_ICECAST_DOWN=0
run_watch
check "banked misses survive icecast blip -> restart on next real miss" '[ "$(restarts)" = 1 ]'
rm -rf "$T"

echo "# disabled unit: fully skipped"
setup; mount_absent; export FAKE_ENABLED=1
run_watch; run_watch; run_watch
check "disabled unit untouched" '[ "$(restarts)" = 0 ] && [ "$(pushes)" = 0 ]'
rm -rf "$T"

echo
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" = 0 ]
