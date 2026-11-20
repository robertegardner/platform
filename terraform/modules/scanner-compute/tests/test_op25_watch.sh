#!/usr/bin/env bash
# Harness for op25_watch.sh: fakes systemctl/curl via PATH shims and a stub
# r2-mode.sh; drives healthy / voice-pause / starvation / failed / idle / cooldown.
# Run: bash tests/test_op25_watch.sh   (from the scanner-compute module dir)
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../op25_watch.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"
  mkdir -p "$T/bin" "$T/state" "$T/calls"
  export OP25_WATCH_STATE_DIR="$T/state"
  export OP25_WATCH_R2_MODE="$T/bin/r2-mode.sh"
  export OP25_WATCH_NTFY_TOPIC=""
  export FAKE_DIR="$T" FAKE_OP25=active FAKE_BRIDGE=active FAKE_TSBKS=100 FAKE_OP25_DOWN=0 FAKE_MONITOR=inactive

  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
verb="$1"; shift; quiet=0; [ "$1" = "--quiet" ] && { quiet=1; shift; }
case "$1" in op25-ems*) st="$FAKE_OP25";; rtltcp-bridge*) st="$FAKE_BRIDGE";; monitor*) st="${FAKE_MONITOR:-inactive}";; *) st=inactive;; esac
case "$verb" in
  is-active) [ "$quiet" = 0 ] && echo "$st"; [ "$st" = active ] && exit 0 || exit 3;;
  is-failed) [ "$st" = failed ] && exit 0 || exit 1;;
esac
exit 0
SHIM
  cat > "$T/bin/curl" <<'SHIM'
#!/usr/bin/env bash
[ "$FAKE_OP25_DOWN" = 1 ] && exit 7
printf '[{"json_type":"trunk_update","460":{"tsbks":%s,"sysid":1},"srcaddr":0,"nac":460},{"json_type":"rx_update"}]' "$FAKE_TSBKS"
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

echo "# healthy: tsbks climbing -> never recovers"
setup
for n in 100 160 220 280 340; do FAKE_TSBKS=$n run_watch; done
check "no recovery while tsbks climb" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# voice-call pause: frozen for 2 checks then climbs -> no recovery"
setup
run_watch; run_watch; run_watch   # first sets baseline, then 2 frozen
FAKE_TSBKS=150 run_watch
check "short freeze tolerated" '[ "$(recoveries)" = 0 ]'
check "strikes cleared after advance" '[ ! -f "$T/state/strikes" ]'
rm -rf "$T"

echo "# 2026-09-29 shape: all units active, tsbks frozen -> r2-mode p25 on 3rd strike"
setup
run_watch                         # baseline
run_watch; run_watch
check "no recovery before threshold" '[ "$(recoveries)" = 0 ]'
run_watch
check "recovery on 3rd frozen check" '[ "$(recoveries)" = 1 ]'
check "recovery used p25 mode" 'grep -qx p25 "$T/calls/r2mode.log"'
rm -rf "$T"

echo "# op25 HTTP unreachable counts as frozen"
setup; export FAKE_OP25_DOWN=1
run_watch; run_watch; run_watch
check "unreadable tsbks -> recovery" '[ "$(recoveries)" = 1 ]'
rm -rf "$T"

echo "# bridge failed (stall-exit) -> immediate recovery"
setup; export FAKE_BRIDGE=failed FAKE_OP25=active
run_watch
check "failed bridge recovers at once" '[ "$(recoveries)" = 1 ]'
rm -rf "$T"

echo "# op25 failed -> immediate recovery"
setup; export FAKE_OP25=failed FAKE_BRIDGE=inactive
run_watch
check "failed op25 recovers at once" '[ "$(recoveries)" = 1 ]'
rm -rf "$T"

echo "# discone in another mode (op25 inactive, not failed) -> hands off"
setup; export FAKE_OP25=inactive FAKE_BRIDGE=inactive FAKE_OP25_DOWN=1
for _ in 1 2 3 4 5; do run_watch; done
check "no recovery when P25 deliberately off" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# 2026-11-15 shape: bridge crash-looping (activating), op25 waiting on it"
setup; export FAKE_BRIDGE=activating FAKE_OP25=activating FAKE_OP25_DOWN=1
run_watch; run_watch
check "crash loop tolerated below threshold" '[ "$(recoveries)" = 0 ]'
run_watch
check "crash loop recovers on 3rd strike" '[ "$(recoveries)" = 1 ]'
rm -rf "$T"

echo "# a normal start passes through activating once -> no recovery"
setup; export FAKE_BRIDGE=activating
run_watch
export FAKE_BRIDGE=active
for n in 100 160 220; do FAKE_TSBKS=$n run_watch; done
check "brief activating is not a stall" '[ "$(recoveries)" = 0 ]'
check "strikes cleared once healthy" '[ ! -f "$T/state/strikes" ]'
rm -rf "$T"

echo "# another discone mode running: stale failed/looping P25 units are left alone"
setup; export FAKE_MONITOR=active FAKE_BRIDGE=failed FAKE_OP25=activating
for _ in 1 2 3 4 5; do run_watch; done
check "no hijack while ATC holds the discone" '[ "$(recoveries)" = 0 ]'
rm -rf "$T"

echo "# cooldown: still frozen right after a recovery -> no thrash"
setup
for _ in 1 2 3 4; do run_watch; done
check "first recovery fired" '[ "$(recoveries)" = 1 ]'
for _ in 1 2 3 4 5 6; do run_watch; done
check "no second recovery inside cooldown" '[ "$(recoveries)" = 1 ]'
echo $(( $(date +%s) - 1000 )) > "$T/state/last_recover"
for _ in 1 2 3; do run_watch; done
check "recovers again after cooldown" '[ "$(recoveries)" = 2 ]'
rm -rf "$T"

echo "# $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
