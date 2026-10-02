#!/usr/bin/env bash
# Harness for r2_mode.sh: shims systemctl/ssh, zero settle sleeps, temp state dir.
# Run: bash tests/test_r2_mode.sh   (from the scanner-compute module dir)
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../r2_mode.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"; mkdir -p "$T/bin" "$T/state"
  export R2_MODE_STATE_DIR="$T/state" R2_MODE_LOCK="$T/lock" R2_MODE_SETTLE_STOP=0 R2_MODE_SETTLE_BOUNCE=0
  export FAKE_DIR="$T"
  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/systemctl.log"
SHIM
  cat > "$T/bin/ssh" <<'SHIM'
#!/usr/bin/env bash
echo bounce >> "$FAKE_DIR/ssh.log"
SHIM
  chmod +x "$T/bin/"*
}
run() { PATH="$T/bin:$PATH" bash "$SCRIPT" "$@" >> "$T/out.log" 2>&1; }
check() { local d="$1"; shift; if eval "$@"; then PASS=$((PASS+1)); echo "ok   - $d"; else FAIL=$((FAIL+1)); echo "FAIL - $d  [$*]"; cat "$T/out.log"; fi; }
jq_() { python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$1" "$2"; }

echo "# switch to atc writes state + history, starts monitor"
setup; run atc
check "state mode atc" '[ "$(jq_ "$T/state/r2-state.json" mode)" = atc ]'
check "since is recent" '[ $(( $(date +%s) - $(jq_ "$T/state/r2-state.json" since) )) -lt 5 ]'
check "history line" 'grep -q "\"mode\": *\"atc\"" "$T/state/r2-history.jsonl"'
check "monitor started" 'grep -q "start monitor.service" "$T/systemctl.log"'
check "source bounced" '[ -s "$T/ssh.log" ]'
rm -rf "$T"

echo "# p25 clears the latch; other modes keep it"
setup; echo '{"mode":"atc","latched":true,"hold_until":0}' > "$T/state/r2-latch.json"
run atc
check "latch kept on atc recovery" '[ -f "$T/state/r2-latch.json" ]'
run p25
check "latch cleared on p25" '[ ! -f "$T/state/r2-latch.json" ]'
check "op25 started" 'grep -q "start rtltcp-bridge.service op25-ems.service op25-watch.timer" "$T/systemctl.log"'
rm -rf "$T"

echo "# invalid mode stops nothing"
setup; run bogus; rc=$?
check "nonzero exit" '[ "$rc" -ne 0 ] || grep -q usage "$T/out.log"'
check "no systemctl calls" '[ ! -f "$T/systemctl.log" ]'
check "no state written" '[ ! -f "$T/state/r2-state.json" ]'
rm -rf "$T"

echo "# history trimmed past 3000 lines"
setup
for i in $(seq 1 3005); do echo "{\"ts\":$i,\"mode\":\"p25\"}"; done > "$T/state/r2-history.jsonl"
run vdl2
check "trimmed to <= 2001 lines" '[ "$(wc -l < "$T/state/r2-history.jsonl")" -le 2001 ]'
check "newest kept" 'tail -1 "$T/state/r2-history.jsonl" | grep -q vdl2'
rm -rf "$T"

echo "# $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
