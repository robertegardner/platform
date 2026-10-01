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

  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
case "$1" in
  is-active)
    echo "${FAKE_STATE}"
    [ "${FAKE_STATE}" = active ] && exit 0 || exit 3;;
  restart) echo "$2" >> "$FAKE_DIR/calls/restarts.log";;
esac
exit 0
SHIM
  cat > "$T/bin/curl" <<'SHIM'
#!/usr/bin/env bash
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

echo
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" = 0 ]
