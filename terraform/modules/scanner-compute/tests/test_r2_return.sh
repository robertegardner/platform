#!/usr/bin/env bash
# Harness for r2_return.sh: shims systemctl, stub r2-mode.sh, temp state dir.
# Run: bash tests/test_r2_return.sh   (from the scanner-compute module dir)
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../r2_return.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"; mkdir -p "$T/bin" "$T/state"
  export R2_RETURN_STATE_DIR="$T/state" R2_RETURN_R2_MODE="$T/bin/r2-mode.sh"
  export FAKE_DIR="$T" FAKE_ACTIVE="" FAKE_ACTIVATING="" FAKE_FAILED=""
  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
# is-active prints the unit state like real systemctl (suppressed by --quiet);
# exit 0 only for "active" (real systemctl exits non-zero for "activating").
verb="$1"; shift; q=""; [ "${1:-}" = "--quiet" ] && { q=1; shift; }
case "$verb" in
  is-active)
    if [[ " $FAKE_ACTIVE " == *" $1 "* ]]; then st=active rc=0
    elif [[ " $FAKE_ACTIVATING " == *" $1 "* ]]; then st=activating rc=3
    elif [[ " $FAKE_FAILED " == *" $1 "* ]]; then st=failed rc=3
    else st=inactive rc=3; fi
    [ -z "$q" ] && echo "$st"
    exit $rc;;
  is-failed) [[ " $FAKE_FAILED " == *" $1 "* ]] && exit 0 || exit 1;;
esac
exit 0
SHIM
  cat > "$T/bin/r2-mode.sh" <<'SHIM'
#!/usr/bin/env bash
echo "$1" >> "$FAKE_DIR/r2mode.log"
SHIM
  chmod +x "$T/bin/"*
}
state() { printf '{"mode": "%s", "since": %s}\n' "$1" "$(( $(date +%s) - $2 ))" > "$T/state/r2-state.json"; }
latch() { printf '{"mode": "%s", "latched": %s, "hold_until": %s}\n' "$1" "$2" "$3" > "$T/state/r2-latch.json"; }
run() { PATH="$T/bin:$PATH" bash "$SCRIPT" >> "$T/out.log" 2>&1; }
returned() { [ -f "$T/r2mode.log" ] && grep -qx p25 "$T/r2mode.log"; }
check() { local d="$1"; shift; if eval "$@"; then PASS=$((PASS+1)); echo "ok   - $d"; else FAIL=$((FAIL+1)); echo "FAIL - $d  [$*]"; cat "$T/out.log"; fi; }

echo "# p25 running -> nothing"
setup; export FAKE_ACTIVE="op25-ems.service"; state p25 99999; run
check "no switch on p25" '! returned'; rm -rf "$T"

echo "# atc unlatched past 30 min -> p25"
setup; export FAKE_ACTIVE="monitor.service"; state atc 1900; run
check "returned" 'returned'; rm -rf "$T"

echo "# atc unlatched at 10 min -> nothing"
setup; export FAKE_ACTIVE="monitor.service"; state atc 600; run
check "not yet" '! returned'; rm -rf "$T"

echo "# atc latched -> nothing"
setup; export FAKE_ACTIVE="monitor.service"; state atc 99999; latch atc true 0; run
check "latch holds" '! returned'; rm -rf "$T"

echo "# stale latch for another mode -> ignored"
setup; export FAKE_ACTIVE="vdl2-on-r2.service"; state vdl2 1900; latch atc true 0; run
check "stale latch ignored" 'returned'; rm -rf "$T"

echo "# hold_until in the future -> nothing; in the past -> p25"
setup; export FAKE_ACTIVE="monitor.service"; state atc 1900; latch atc false $(( $(date +%s) + 600 )); run
check "hold respected" '! returned'
latch atc false $(( $(date +%s) - 5 )); run
check "returns after hold" 'returned'; rm -rf "$T"

echo "# idle past cooldown -> p25 (boot / ATC stopped)"
setup; state atc 300; run
check "idle returns" 'returned'; rm -rf "$T"

echo "# idle within cooldown (switch in progress) -> nothing"
setup; state atc 30; run
check "mid-switch ignored" '! returned'; rm -rf "$T"

echo "# idle with a failed mode unit -> leave it to the watchdogs"
setup; export FAKE_FAILED="acars-on-r2.service"; state acars 300; run
check "failed unit not ours" '! returned'; rm -rf "$T"

echo "# no state file -> adopt the running mode, no switch"
setup; export FAKE_ACTIVE="monitor.service"; run
check "no switch" '! returned'
check "adopted atc" 'grep -q "\"atc\"" "$T/state/r2-state.json"'; rm -rf "$T"

echo "# state disagrees with running unit -> adopt, no switch"
setup; export FAKE_ACTIVE="acars-on-r2.service"; state p25 99999; run
check "no switch on mismatch" '! returned'
check "adopted acars" 'grep -q "\"acars\"" "$T/state/r2-state.json"'; rm -rf "$T"

echo "# ais mode (rtltcp-bridge only) detected, within 30 min -> nothing"
setup; export FAKE_ACTIVE="rtltcp-bridge.service"; state ais 600; run
check "ais detected" '! returned'; rm -rf "$T"

echo "# p25 has both op25-ems and rtltcp-bridge, p25 detected first -> nothing"
setup; export FAKE_ACTIVE="op25-ems.service rtltcp-bridge.service"; state p25 99999; run
check "p25 detected (no switch)" '! returned'; rm -rf "$T"

echo "# monitor activating (auto-restart) + latched atc -> nothing"
setup; export FAKE_ACTIVATING="monitor.service"; state atc 99999; latch atc true 0; run
check "activating latched holds" '! returned'; rm -rf "$T"

echo "# monitor activating, unlatched at 10 min -> nothing"
setup; export FAKE_ACTIVATING="monitor.service"; state atc 600; run
check "activating not idle" '! returned'; rm -rf "$T"

echo "# bridge only while state says p25 (op25 restarting) -> nothing, state kept"
setup; export FAKE_ACTIVE="rtltcp-bridge.service"; state p25 99999; run
check "no switch on p25 restart" '! returned'
check "state still p25" 'grep -q "\"p25\"" "$T/state/r2-state.json"'
check "not adopted as ais" '! grep -q "\"ais\"" "$T/state/r2-state.json"'; rm -rf "$T"

echo "# $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
