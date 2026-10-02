#!/usr/bin/env bash
# Harness for r2_watch.sh: fakes systemctl/ss via PATH shims, a fake cgroup tree,
# and a stub r2-mode.sh. Drives healthy / dead-stream / foreign-pid / p25 /
# failed / stale-failure / cooldown.
# Run: bash tests/test_r2_watch.sh   (from the scanner-compute module dir)
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../r2_watch.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"
  mkdir -p "$T/bin" "$T/state" "$T/calls" "$T/cg/system.slice/acars-on-r2.service" \
           "$T/cg/system.slice/monitor.service" "$T/cg/system.slice/vdl2-on-r2.service"
  printf '4100\n4101\n' > "$T/cg/system.slice/acars-on-r2.service/cgroup.procs"
  printf '5100\n' > "$T/cg/system.slice/monitor.service/cgroup.procs"
  printf '6100\n' > "$T/cg/system.slice/vdl2-on-r2.service/cgroup.procs"
  export R2_WATCH_STATE_DIR="$T/state" R2_WATCH_CGROUP_ROOT="$T/cg"
  export R2_WATCH_R2_MODE="$T/bin/r2-mode.sh" R2_WATCH_NTFY_TOPIC=""
  # FAKE_ACTIVE / FAKE_FAILED: space-separated unit names. FAKE_CW: close-wait pids.
  export FAKE_DIR="$T" FAKE_ACTIVE="acars-on-r2.service" FAKE_FAILED="" FAKE_CW=""

  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
verb="$1"; shift; [ "${1:-}" = "--quiet" ] && shift
case "$verb" in
  is-active) [[ " $FAKE_ACTIVE " == *" $1 "* ]] && exit 0 || exit 3;;
  is-failed) [[ " $FAKE_FAILED " == *" $1 "* ]] && exit 0 || exit 1;;
  show) echo "/system.slice/${@: -1}";;
esac
exit 0
SHIM
  cat > "$T/bin/ss" <<'SHIM'
#!/usr/bin/env bash
for p in $FAKE_CW; do
  echo "CLOSE-WAIT 1 0 192.168.6.83:5$p 192.168.6.18:55003 users:((\"acarsdec\",pid=$p,fd=5))"
done
SHIM
  cat > "$T/bin/r2-mode.sh" <<'SHIM'
#!/usr/bin/env bash
echo "$1" >> "$FAKE_DIR/calls/r2mode.log"
SHIM
  chmod +x "$T/bin/"*
}

run_watch() { PATH="$T/bin:$PATH" bash "$SCRIPT" >> "$T/calls/out.log" 2>&1; }
recoveries() { if [ -f "$T/calls/r2mode.log" ]; then wc -l < "$T/calls/r2mode.log" | tr -d ' '; else echo 0; fi; }

check() { # check <desc> <expr...>
  local desc="$1"; shift
  if eval "$@"; then PASS=$((PASS+1)); echo "ok   - $desc"
  else FAIL=$((FAIL+1)); echo "FAIL - $desc  [$*]"; cat "$T/calls/out.log"; fi
}

echo "# healthy acars: no CLOSE-WAIT -> nothing"
setup
for _ in 1 2 3 4; do run_watch; done
check "no recovery when healthy" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# dead stream: acarsdec pid in CLOSE-WAIT -> r2-mode acars on 2nd strike"
setup; export FAKE_CW="4101"
run_watch
check "no recovery on 1st strike" '[ "$(recoveries)" = 0 ]'
run_watch
check "recovery on 2nd strike" '[ "$(recoveries)" = 1 ]'
check "recovered the active mode" 'grep -qx acars "$T/calls/r2mode.log"'
rm -rf "$T"

echo "# transient: CLOSE-WAIT once then clears -> strikes reset"
setup; export FAKE_CW="4101"
run_watch; FAKE_CW="" run_watch; run_watch
check "non-consecutive hits don't recover" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# CLOSE-WAIT owned by a pid outside the mode's unit -> ignored"
setup; export FAKE_CW="9999"
for _ in 1 2 3; do run_watch; done
check "foreign pid ignored" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# atc and vdl2 map to their own units"
setup; export FAKE_ACTIVE="monitor.service" FAKE_CW="5100"
run_watch; run_watch
check "atc recovered" 'grep -qx atc "$T/calls/r2mode.log"'
rm -rf "$T"
setup; export FAKE_ACTIVE="vdl2-on-r2.service" FAKE_CW="6100"
run_watch; run_watch
check "vdl2 recovered" 'grep -qx vdl2 "$T/calls/r2mode.log"'
rm -rf "$T"

echo "# p25 mode is op25-watch's job -> hands off"
setup; export FAKE_ACTIVE="op25-ems.service rtltcp-bridge.service" FAKE_CW="4101"
for _ in 1 2 3; do run_watch; done
check "p25 not touched" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# failed mode unit with nothing else running -> recover it"
setup; export FAKE_ACTIVE="" FAKE_FAILED="vdl2-on-r2.service"
run_watch
check "failed vdl2 recovered" 'grep -qx vdl2 "$T/calls/r2mode.log"'
rm -rf "$T"

echo "# stale failure while another mode runs -> leave the discone alone"
setup; export FAKE_ACTIVE="op25-ems.service rtltcp-bridge.service" FAKE_FAILED="acars-on-r2.service"
for _ in 1 2 3; do run_watch; done
check "stale failure ignored" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# idle discone, nothing failed -> nothing"
setup; export FAKE_ACTIVE=""
for _ in 1 2 3; do run_watch; done
check "idle ignored" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# cooldown"
setup; export FAKE_CW="4100"
run_watch; run_watch
check "first recovery" '[ "$(recoveries)" = 1 ]'
for _ in 1 2 3 4; do run_watch; done
check "no thrash inside cooldown" '[ "$(recoveries)" = 1 ]'
echo $(( $(date +%s) - 1000 )) > "$T/state/last_recover"
run_watch; run_watch
check "recovers after cooldown" '[ "$(recoveries)" = 2 ]'
rm -rf "$T"

echo "# $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
