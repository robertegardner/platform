#!/usr/bin/env bash
# Harness for fm_watch.sh: fakes systemctl/curl/journalctl/ssh/timeout via PATH
# shims and drives the script through healthy / miss / stale-driver / cooldown /
# ssh-failure / crash-loop / inactive cases.
# Run: bash tests/test_fm_watch.sh   (from the radio-compute module dir)
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../fm_watch.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"
  mkdir -p "$T/bin" "$T/state" "$T/calls"
  export FM_WATCH_STATE_DIR="$T/state"
  export FM_WATCH_KEY="$T/id_fm_bounce"
  export FM_WATCH_PI="rgardner@radio.srvr"
  export FM_WATCH_COOLDOWN=300
  export FAKE_DIR="$T"
  export FAKE_STATE=active FAKE_CODE=200 FAKE_JOURNAL="" FAKE_SSH_RC=0
  # content check: no now_playing file by default -> content check is a no-op
  export FM_WATCH_ENV_FILE="$T/active.env"
  export FM_WATCH_NOW_PLAYING="$T/now_playing.json"
  export FM_WATCH_LEARN_FILE="$T/learn/fm-rds-freqs"
  export FM_WATCH_NOW=1000000
  export FM_WATCH_NTFY_URL="http://ntfy.invalid"
  printf 'MODE=wbfm\nFREQ=100.7M\nICECAST_PASS=x\n' > "$T/active.env"

  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
case "$1" in
  is-active)
    echo "${FAKE_STATE}"
    [ "${FAKE_STATE}" = active ] && exit 0 || exit 3;;
  restart) echo "$2" >> "$FAKE_DIR/calls/restarts.log";;
  stop)    echo "$2" >> "$FAKE_DIR/calls/stops.log"
           echo "stop $2" >> "$FAKE_DIR/calls/order.log";;
  start)   echo "$2" >> "$FAKE_DIR/calls/starts.log"
           echo "start $2" >> "$FAKE_DIR/calls/order.log";;
esac
exit 0
SHIM
  cat > "$T/bin/curl" <<'SHIM'
#!/usr/bin/env bash
case "$*" in *ntfy.invalid*) echo "$*" >> "$FAKE_DIR/calls/ntfy.log"; exit 0;; esac
echo "$*" >> "$FAKE_DIR/calls/curl.log"
printf '%s' "${FAKE_CODE}"
exit 0
SHIM
  cat > "$T/bin/journalctl" <<'SHIM'
#!/usr/bin/env bash
printf '%s\n' "${FAKE_JOURNAL}"
SHIM
  cat > "$T/bin/ssh" <<'SHIM'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/calls/ssh.log"
echo "ssh bounce" >> "$FAKE_DIR/calls/order.log"
exit "${FAKE_SSH_RC}"
SHIM
  cat > "$T/bin/timeout" <<'SHIM'
#!/usr/bin/env bash
shift
exec "$@"
SHIM
  chmod +x "$T"/bin/*
}

run_watch() { PATH="$T/bin:$PATH" bash "$SCRIPT" >> "$T/calls/out.log" 2>&1; }
count() { if [ -f "$T/calls/$1.log" ]; then wc -l < "$T/calls/$1.log" | tr -d ' '; else echo 0; fi; }
strikes() { cat "$T/state/fm-watch.strikes" 2>/dev/null || echo none; }

check() { # check <desc> <expr...>
  local desc="$1"; shift
  if eval "$@"; then PASS=$((PASS+1)); echo "ok   - $desc"
  else FAIL=$((FAIL+1)); echo "FAIL - $desc  [$*]"; fi
}

RSP="RuntimeError: RemoteError: no available RSP devices found"

echo "# a. healthy (200)"
setup
echo 1 > "$T/state/fm-watch.strikes"
run_watch
check "no restart"      '[ "$(count restarts)" = 0 ]'
check "strikes cleared" '[ "$(strikes)" = none ]'
rm -rf "$T"

echo "# b. one miss"
setup; FAKE_CODE=404
run_watch
check "no restart"  '[ "$(count restarts)" = 0 ]'
check "strikes=1"   '[ "$(strikes)" = 1 ]'
rm -rf "$T"

echo "# c. two misses, no RSP error"
setup; FAKE_CODE=404
run_watch; run_watch
check "restarted sdr-fm@active" 'grep -qx "sdr-fm@active" "$T/calls/restarts.log"'
check "exactly one restart"     '[ "$(count restarts)" = 1 ]'
check "NO ssh"                  '[ "$(count ssh)" = 0 ]'
check "strikes cleared"         '[ "$(strikes)" = none ]'
rm -rf "$T"

echo "# d. two misses with RSP error"
setup; FAKE_CODE=404 FAKE_JOURNAL="$RSP"
run_watch; run_watch
check "ssh called once"         '[ "$(count ssh)" = 1 ]'
check "ssh passes bounce"       'grep -q " bounce$" "$T/calls/ssh.log"'
check "ssh uses key path"       'grep -q -- "-i $T/id_fm_bounce" "$T/calls/ssh.log"'
check "ssh targets the Pi"      'grep -q "rgardner@radio.srvr" "$T/calls/ssh.log"'
check "restarted sdr-fm@active" '[ "$(count restarts)" = 1 ]'
check "stamp written"           '[ -s "$T/state/fm-watch.last-bounce" ]'
check "logged stale driver"     'grep -q "dx-R2 driver stale on Pi" "$T/calls/out.log"'
rm -rf "$T"

echo "# e. RSP error inside cooldown"
setup; FAKE_CODE=404 FAKE_JOURNAL="$RSP"
date +%s > "$T/state/fm-watch.last-bounce"
run_watch; run_watch
check "no ssh"            '[ "$(count ssh)" = 0 ]'
check "restart only"      '[ "$(count restarts)" = 1 ]'
rm -rf "$T"

echo "# f. ssh fails"
setup; FAKE_CODE=404 FAKE_JOURNAL="$RSP" FAKE_SSH_RC=255
run_watch; run_watch
check "WARN logged"       'grep -q "fm-watch: WARN Pi bounce failed (rc=255)" "$T/calls/out.log"'
check "restart still ran" '[ "$(count restarts)" = 1 ]'
check "stamp still written" '[ -s "$T/state/fm-watch.last-bounce" ]'
rm -rf "$T"

echo "# g. unit activating (crash loop)"
setup; FAKE_STATE=activating FAKE_CODE=404 FAKE_JOURNAL="$RSP"
run_watch; run_watch
check "still acts: ssh"     '[ "$(count ssh)" = 1 ]'
check "still acts: restart" '[ "$(count restarts)" = 1 ]'
rm -rf "$T"

echo "# h. unit inactive"
setup; FAKE_STATE=inactive FAKE_CODE=404
echo 1 > "$T/state/fm-watch.strikes"
run_watch
check "no curl"          '[ "$(count curl)" = 0 ]'
check "no restart"       '[ "$(count restarts)" = 0 ]'
check "strikes cleared"  '[ "$(strikes)" = none ]'
rm -rf "$T"

# ---- content (RDS) check -------------------------------------------------
# np <pi|null> <started_at> [rds_seen|-] [freq]
np() {
  local pi="$1" st="$2" seen="${3:--}" fq="${4:-100.7}"
  local pij=null seenj=""
  [ "$pi" != null ] && pij="\"$pi\""
  [ "$seen" != - ] && seenj=", \"rds_seen\": $seen"
  printf '{"pi": %s, "freq_mhz": "%s", "started_at": %s, "last_update": %s%s}\n' \
    "$pij" "$fq" "$st" "$st" "$seenj" > "$T/now_playing.json"
}
learn() { mkdir -p "$T/learn"; echo "$1" >> "$T/learn/fm-rds-freqs"; }
bounced() { [ "$(count ssh)" = 1 ] && [ "$(count stops)" = 1 ] && [ "$(count starts)" = 1 ]; }
NOW=1000000

echo "# i. RDS fresh (heartbeat) -> healthy + freq learned"
setup; np 0x211E $((NOW-3600)) $((NOW-20))
run_watch
check "no bounce"        '[ "$(count ssh)" = 0 ] && [ "$(count stops)" = 0 ]'
check "freq learned"     'grep -qx "100.7" "$T/learn/fm-rds-freqs"'
run_watch
check "learned once only" '[ "$(grep -c . "$T/learn/fm-rds-freqs")" = 1 ]'
rm -rf "$T"

echo "# j. no heartbeat field, PI decoded -> healthy + learned (old rds_watcher)"
setup; np 0x211E $((NOW-3600))
run_watch
check "no bounce"    '[ "$(count ssh)" = 0 ]'
check "freq learned" 'grep -qx "100.7" "$T/learn/fm-rds-freqs"'
rm -rf "$T"

echo "# k. learned freq, PI never decoded for 1 h -> ordered bounce (the 2026-10-05 incident)"
setup; learn 100.7; np null $((NOW-3600))
run_watch
check "ordered bounce (stop, ssh, start)" 'bounced'
check "order is stop->bounce->start" '[ "$(tr "\n" "|" < "$T/calls/order.log")" = "stop sdr-fm@active|ssh bounce|start sdr-fm@active|" ]'
check "ssh passes bounce"   'grep -q " bounce$" "$T/calls/ssh.log"'
check "no plain restart"    '[ "$(count restarts)" = 0 ]'
check "logged no-RDS"       'grep -q "fm-watch: no RDS" "$T/calls/out.log"'
check "content stamp written" '[ -s "$T/state/fm-watch.last-content-bounce" ]'
check "first bounce: no ntfy" '[ "$(count ntfy)" = 0 ]'
rm -rf "$T"

echo "# l. learned freq, heartbeat stale 10 min -> bounce (mid-stream rot)"
setup; learn 100.7; np 0x211E $((NOW-7200)) $((NOW-600))
run_watch
check "bounced" 'bounced'
rm -rf "$T"

echo "# m. stale but inside startup grace -> no bounce"
setup; learn 100.7; np null $((NOW-120))
run_watch
check "no bounce" '[ "$(count ssh)" = 0 ] && [ "$(count stops)" = 0 ]'
rm -rf "$T"

echo "# n. stale on a freq never seen with RDS -> no bounce"
setup; learn 99.3; np null $((NOW-3600))
run_watch
check "no bounce" '[ "$(count ssh)" = 0 ] && [ "$(count stops)" = 0 ]'
rm -rf "$T"

echo "# o. stale, inside content cooldown -> no bounce"
setup; learn 100.7; np null $((NOW-3600))
echo $((NOW-600)) > "$T/state/fm-watch.last-content-bounce"
run_watch
check "no bounce" '[ "$(count ssh)" = 0 ] && [ "$(count stops)" = 0 ]'
rm -rf "$T"

echo "# p. AM mode -> content check skipped"
setup; learn 100.7; np null $((NOW-3600))
printf 'MODE=am\nFREQ=960k\n' > "$T/active.env"
run_watch
check "no bounce" '[ "$(count ssh)" = 0 ]'
rm -rf "$T"

echo "# q. now_playing for a different freq (stale file) -> skipped"
setup; learn 100.7; learn 99.3; np null $((NOW-3600)) - 99.3
run_watch
check "no bounce" '[ "$(count ssh)" = 0 ]'
rm -rf "$T"

echo "# r. second consecutive bounce escalates to ntfy sdr-critical; recovery clears + notifies"
setup; learn 100.7; np null $((NOW-3600))
echo 1 > "$T/state/fm-watch.content-bounces"
run_watch
check "ntfy pushed"            '[ "$(count ntfy)" -ge 1 ]'
check "ntfy hits sdr-critical" 'grep -q "ntfy.invalid/sdr-critical" "$T/calls/ntfy.log"'
check "counter=2"              '[ "$(cat "$T/state/fm-watch.content-bounces")" = 2 ]'
rm -f "$T/calls/ntfy.log"
np 0x211E $((NOW-60)) $((NOW-5))
FM_WATCH_NOW=$((NOW+60)) run_watch
check "counter cleared"        '[ ! -f "$T/state/fm-watch.content-bounces" ]'
check "recovery pushed"        'grep -q "sdr-critical" "$T/calls/ntfy.log"'
rm -rf "$T"

echo "# r2. escalation throttled: bounce 3 silent, bounce 14 reminds"
setup; learn 100.7; np null $((NOW-3600))
echo 2 > "$T/state/fm-watch.content-bounces"
run_watch
check "3rd bounce: no ntfy" '[ "$(count ntfy)" = 0 ]'
echo 13 > "$T/state/fm-watch.content-bounces"; rm -f "$T/state/fm-watch.last-content-bounce"
run_watch
check "14th bounce: reminder" 'grep -q "sdr-critical" "$T/calls/ntfy.log"'
rm -rf "$T"

echo "# s. ssh fails during content bounce -> FM still restarted, WARN"
setup; learn 100.7; np null $((NOW-3600)); FAKE_SSH_RC=255
run_watch
check "WARN logged"   'grep -q "WARN Pi bounce failed (rc=255)" "$T/calls/out.log"'
check "FM restarted"  '[ "$(count starts)" = 1 ]'
rm -rf "$T"

echo "# t. mount missing -> content check not reached"
setup; learn 100.7; np null $((NOW-3600)); FAKE_CODE=404
run_watch
check "no content bounce" '[ "$(count ssh)" = 0 ] && [ "$(count stops)" = 0 ]'
rm -rf "$T"

echo "# u. two misses with connect timeout (wedged Pi source, 2026-10-11 incident)"
setup; FAKE_CODE=404 FAKE_JOURNAL="RuntimeError: SoapyRemoteDevice(tcp://radio.srvr:55001) -- connect FAIL: connect(tcp://radio.srvr:55001) [110: Connection timed out]"
run_watch; run_watch
check "ssh bounce"              '[ "$(count ssh)" = 1 ]'
check "restarted sdr-fm@active" '[ "$(count restarts)" = 1 ]'
check "logged wedged source"    'grep -q "Pi source not answering" "$T/calls/out.log"'
check "stamp written"           '[ -s "$T/state/fm-watch.last-bounce" ]'
rm -rf "$T"

echo "# v. two misses with RPC recv TIMEOUT -> ssh bounce"
setup; FAKE_CODE=404 FAKE_JOURNAL="RuntimeError: SoapyRPCUnpacker::recv() TIMEOUT"
run_watch; run_watch
check "ssh bounce" '[ "$(count ssh)" = 1 ]'
rm -rf "$T"

echo "# w. mount missing across many restarts -> ntfy sdr-critical once, then recovery"
setup; FAKE_CODE=404
for i in 1 2 3 4; do run_watch; run_watch; done
check "4 restarts: no ntfy yet"  '[ "$(count ntfy)" = 0 ]'
run_watch; run_watch
check "5th restart: ntfy"        'grep -q "ntfy.invalid/sdr-critical" "$T/calls/ntfy.log"'
run_watch; run_watch
check "6th restart: no repeat"   '[ "$(count ntfy)" = 1 ]'
FAKE_CODE=200 run_watch
check "counter cleared"          '[ ! -f "$T/state/fm-watch.mount-restarts" ]'
check "recovery pushed"          '[ "$(count ntfy)" = 2 ]'
rm -rf "$T"

echo "# x. mount back after a short outage -> no ntfy"
setup; FAKE_CODE=404
run_watch; run_watch
FAKE_CODE=200 run_watch
check "no ntfy"         '[ "$(count ntfy)" = 0 ]'
check "counter cleared" '[ ! -f "$T/state/fm-watch.mount-restarts" ]'
rm -rf "$T"

echo
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" = 0 ]
