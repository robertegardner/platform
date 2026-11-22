#!/usr/bin/env bash
# wxsat_retire.sh against a fake systemctl.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../wxsat_retire.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PASS=0 FAIL=0

# Fake systemctl: state lives in files. `disable --now` flips a unit to
# inactive/disabled unless its name is listed in state/stuck.
mkdir -p "$WORK/units" "$WORK/state"
cat > "$WORK/systemctl" << 'EOF'
#!/usr/bin/env bash
S="$FAKE_STATE"
echo "$*" >> "$S/calls"
case "$1" in
  disable)
    u="$3"
    grep -qx "$u" "$S/stuck" 2>/dev/null && exit 1
    echo inactive > "$S/$u.active"
    [ "$(cat "$S/$u.enabled" 2>/dev/null)" = static ] || echo disabled > "$S/$u.enabled"
    ;;
  is-active)  a="$(cat "$S/$2.active" 2>/dev/null || echo inactive)"; echo "$a"; [ "$a" = active ] ;;
  is-enabled) e="$(cat "$S/$2.enabled" 2>/dev/null || echo disabled)"; echo "$e"; [ "$e" = enabled ] ;;
esac
EOF
chmod +x "$WORK/systemctl"

unit() {  # unit <name> <active-state> <enabled-state>
  : > "$WORK/units/$1"
  echo "$2" > "$WORK/state/$1.active"
  echo "$3" > "$WORK/state/$1.enabled"
}
run() {
  FAKE_STATE="$WORK/state" SYSTEMCTL="$WORK/systemctl" UNIT_DIR="$WORK/units" \
    bash "$SCRIPT" "$@" > "$WORK/out" 2>&1
}
check() {  # check <description> <command...>
  local d="$1"
  shift
  if "$@"; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    echo "FAIL: $d"
    cat "$WORK/out"
  fi
}
state() { cat "$WORK/state/$1.$2"; }
no_match() { ! grep -qE "$1" "$2"; }

# 1) the poolpi leftovers: one running service, one armed timer, others already off
unit wxsat-http.service active enabled
unit wxsat-prune.timer active enabled
unit wxsat-prune.service inactive static
unit wxsat-scheduler.service inactive disabled
run wxsat-http.service wxsat-prune.timer wxsat-prune.service wxsat-scheduler.service wxsat-orbcomm.service
check "retire exits 0" [ $? -eq 0 ]
check "http stopped" [ "$(state wxsat-http.service active)" = inactive ]
check "http disabled" [ "$(state wxsat-http.service enabled)" = disabled ]
check "timer stopped" [ "$(state wxsat-prune.timer active)" = inactive ]
check "timer disabled" [ "$(state wxsat-prune.timer enabled)" = disabled ]
check "static service left static" [ "$(state wxsat-prune.service enabled)" = static ]
check "uninstalled unit is skipped, not an error" grep -q "wxsat-orbcomm.service: not installed" "$WORK/out"
check "uninstalled unit never reaches systemctl" no_match orbcomm "$WORK/state/calls"
check "state is only ever changed with disable --now" \
  no_match '^(enable|start|restart|stop|mask|unmask|daemon-reload)' "$WORK/state/calls"

# 2) re-run is a no-op success
run wxsat-http.service wxsat-prune.timer
check "re-run exits 0" [ $? -eq 0 ]

# 3) a unit that will not stop fails the run (remote-exec must not report success)
unit wxsat-downtime.service active enabled
echo wxsat-downtime.service > "$WORK/state/stuck"
run wxsat-downtime.service
check "stuck unit exits 1" [ $? -eq 1 ]
check "stuck unit is named" grep -q "wxsat-downtime.service: STILL active" "$WORK/out"

# 4) anything that is not a wxsat unit is refused before any unit is touched
unit sdr-source@nooelec-nwr.service active enabled
unit wxsat-rtltcp.service active enabled
: > "$WORK/state/calls"
run wxsat-rtltcp.service sdr-source@nooelec-nwr.service
check "foreign unit exits 1" [ $? -eq 1 ]
check "foreign unit refused" grep -q "refusing 'sdr-source@nooelec-nwr.service'" "$WORK/out"
check "nothing touched on refusal" [ ! -s "$WORK/state/calls" ]
check "live source still active" [ "$(state sdr-source@nooelec-nwr.service active)" = active ]
check "wxsat unit untouched on refusal" [ "$(state wxsat-rtltcp.service active)" = active ]

# 5) no arguments is a usage error
run
check "no args exits 1" [ $? -eq 1 ]

echo "wxsat_retire: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
