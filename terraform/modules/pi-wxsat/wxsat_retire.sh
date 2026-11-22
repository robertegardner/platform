#!/usr/bin/env bash
# Retire the Meteor/wxsat units on a host: stop + disable, nothing else.
#
# Meteor LRPT was decommissioned 2026-11-17. The units were left behind on the
# hosts that ever carried the chain (and on radio-compute, the rack decoder), some
# still running. This is the whole teardown: every named unit that exists is
# stopped and disabled. Unit files, env files, code and CAPTURED DATA stay on
# disk - nothing is deleted, so the image archive survives and a revival is
# `systemctl enable --now` away.
#
# Only wxsat-* units are accepted: this runs on hosts that carry live services
# (poolpi serves NOAA Weather Radio) and must not be able to stop anything else.
#
# usage: wxsat_retire.sh <unit>...     (as root; re-run safe)
# exit:  0 = every named unit is stopped and not enabled (or was never installed)
#        1 = a unit is still active/enabled, or a non-wxsat unit was named
set -u

SYSTEMCTL="${SYSTEMCTL:-systemctl}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"

if [ "$#" -eq 0 ]; then
  echo "usage: $0 <wxsat-unit>..." >&2
  exit 1
fi

for u in "$@"; do
  case "$u" in
    wxsat-*.service | wxsat-*.timer) ;;
    *)
      echo "wxsat-retire: refusing '$u' - not a wxsat unit" >&2
      exit 1
      ;;
  esac
done

rc=0
echo "==> wxsat-retire on $(hostname): $*"
for u in "$@"; do
  if [ ! -e "$UNIT_DIR/$u" ]; then
    echo "    $u: not installed - nothing to do"
    continue
  fi
  # A static unit (timer-activated service) has nothing to disable; --now still
  # stops it, which is the part that matters.
  "$SYSTEMCTL" disable --now "$u" >/dev/null 2>&1 || true
  active="$("$SYSTEMCTL" is-active "$u" 2>/dev/null || true)"
  enabled="$("$SYSTEMCTL" is-enabled "$u" 2>/dev/null || true)"
  case "$active" in
    active | activating | reloading)
      echo "    $u: STILL $active" >&2
      rc=1
      ;;
  esac
  case "$enabled" in
    enabled | enabled-runtime)
      echo "    $u: STILL $enabled" >&2
      rc=1
      ;;
  esac
  echo "    $u: ${active:-unknown} / ${enabled:-unknown}"
done

if [ "$rc" -eq 0 ]; then
  echo "==> wxsat-retire: done (units stopped + disabled; files and data kept)"
fi
exit "$rc"
