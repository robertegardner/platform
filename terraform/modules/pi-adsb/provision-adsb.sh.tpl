#!/usr/bin/env bash
# pi-adsb provisioner — p24.srvr, bare metal (standalone outdoor ADS-B Pi).
#
# Turns p24 into a DECODE-ONLY platform node: readsb (1090ES, replacing the aged
# dump1090-mutability) + dump978-fa (978 UAT, kept) serving Beast/SBS/raw on the
# LAN. The rack adsb-feeder LXC (ultrafeeder) does all aggregation + feeding now,
# so the on-Pi feeders (piaware, adsbexchange-*) and local maps are retired here.
#
# p24 is a LIVE production feeder. Install-if-absent / re-run safe. The readsb
# config is marker-guarded so hand-tuned gain survives. SDRs are selected BY
# SERIAL — p24's enumeration order is reversed (index 0 = the 978 dongle), so
# index-based selection would cross-grab the wrong RTL. NB: remote-exec runs
# WITHOUT `set -e`.
set -uo pipefail

SERIAL_1090="${serial_1090}"
SERIAL_978="${serial_978}"
echo "==> pi-adsb provisioning on $(hostname) — readsb 1090=$${SERIAL_1090}, dump978 978=$${SERIAL_978}"

# --- 1) DVB blacklist + usbfs (keep-if-absent; both already present on p24) ---
BL=/etc/modprobe.d/blacklist-rtlsdr-dvb.conf
if [ ! -f "$BL" ]; then
  cat > "$BL" <<'EOF'
# platform-managed (pi-adsb): keep the RTL-SDRs off the DVB-T kernel driver.
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2832_sdr
blacklist rtl2830
EOF
  echo "    wrote $BL"
fi
US=/etc/tmpfiles.d/usbfs-sdr.conf
if ! grep -s usbfs_memory_mb "$US" >/dev/null; then
  echo "w /sys/module/usbcore/parameters/usbfs_memory_mb - - - - 1000" > "$US"
  systemd-tmpfiles --create "$US" 2>/dev/null || echo 1000 > /sys/module/usbcore/parameters/usbfs_memory_mb 2>/dev/null || true
  echo "    wrote $US (usbfs_memory_mb=1000)"
fi

# --- 2) Install readsb if absent (wiedehopf script — long; guarded) ----------
if command -v readsb >/dev/null 2>&1; then
  echo "    readsb present: $(command -v readsb)"
else
  echo "    installing readsb (wiedehopf script)"
  bash -c "$(wget -nv -O - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)" >/dev/null 2>&1 \
    || echo "    WARN: readsb install failed"
  # The installer may auto-start readsb with a default config that grabs the
  # wrong SDR (p24 index 0 = the 978 dongle). Stop it until we configure the
  # serial below, so dump978-fa keeps its dongle.
  systemctl stop readsb 2>/dev/null || true
fi

# --- 3) readsb config — 1090ES on SERIAL_1090, Beast/SBS/raw on the LAN -------
# Marker-guarded: keep a hand-edited config (e.g. tuned gain), else write ours.
RC=/etc/default/readsb
if grep -s "platform-managed" "$RC" >/dev/null; then
  echo "    $RC platform-managed present — keeping it (hand-tunable gain)"
else
  cat > "$RC" <<EOF
# platform-managed (pi-adsb) — readsb 1090ES decode-only; the rack ingests Beast.
RECEIVER_OPTIONS="--device-type rtlsdr --device ${serial_1090} --gain ${gain_1090} --ppm 0"
DECODER_OPTIONS="--max-range 360 --write-state-only-on-exit"
NET_OPTIONS="--net --net-heartbeat 60 --net-ro-size 1280 --net-ro-interval 0.05 --net-ri-port 30001 --net-ro-port 30002 --net-sbs-port 30003 --net-bi-port 30004,30104 --net-bo-port 30005"
JSON_OPTIONS="--json-location-accuracy 2"
EOF
  echo "    wrote $RC (gain=${gain_1090})"
fi

# --- 4+5) Decoder ownership -----------------------------------------------
# Since the 2026-07-12 sdr-fleet cutover the decoders run as fleet-managed
# sdr@ADSB1090/sdr@ADSB978 units (started by fleet-agentd on hotplug). When the
# host is fleet-managed, this provisioner must NOT enable/restart the legacy
# units — they would fight the fleet units for the dongles.
if grep -qs 'FLEET_MODE=manage' /etc/sdr-fleet/agent.env; then
  echo "    host is sdr-fleet managed — leaving decoders to fleet-agentd"
else
  # Legacy path (pre-fleet): dump1090-mutability holds SERIAL_1090 + ports
  # 30002-30005 and MUST stop before readsb can bind them / claim the SDR.
  if systemctl is-enabled dump1090-mutability >/dev/null 2>&1 || systemctl is-active dump1090-mutability >/dev/null 2>&1; then
    systemctl stop dump1090-mutability 2>/dev/null || true
    systemctl disable dump1090-mutability 2>/dev/null || true
    echo "    retired dump1090-mutability"
  fi
  systemctl enable readsb >/dev/null 2>&1 || true
  systemctl restart readsb || echo "    WARN: readsb did not start"
  echo "    readsb: $(systemctl is-active readsb 2>/dev/null)"
  systemctl enable dump978-fa >/dev/null 2>&1 || true
  echo "    dump978-fa: $(systemctl is-active dump978-fa 2>/dev/null)"
fi

# skyaware978 stays too (re-enabled 2026-07-07): the rack's tar1090 merges 978
# into the 1090 traffic, so this is the only UAT-only view (:8978). It's just a
# second client on dump978's multi-client raw port — not an SDR consumer.
# Restart=always drop-in (2026-07-17): dump978 now runs under sdr@ADSB978
# (hotplug), so the vendor After=dump978-fa ordering is moot — at boot
# skyaware978 can race dump978, fail its connect, and exit cleanly, leaving the
# :8978 page serving with no data (AJAX 404). Keep retrying instead.
install -d -m 0755 /etc/systemd/system/skyaware978.service.d
if [ ! -f /etc/systemd/system/skyaware978.service.d/restart.conf ]; then
  printf '[Service]\nRestart=always\nRestartSec=30\n' > /etc/systemd/system/skyaware978.service.d/restart.conf
  systemctl daemon-reload
fi
systemctl enable skyaware978 >/dev/null 2>&1 || true
systemctl restart skyaware978 2>/dev/null || true
echo "    skyaware978: $(systemctl is-active skyaware978 2>/dev/null)"

# --- 6) Retire the on-Pi feeders + local maps (the rack owns these now) ------
for u in piaware adsbexchange-feed adsbexchange-mlat adsbexchange-stats tar1090-adsbx; do
  if systemctl is-enabled "$u" >/dev/null 2>&1 || systemctl is-active "$u" >/dev/null 2>&1; then
    systemctl stop "$u" 2>/dev/null || true
    systemctl disable "$u" 2>/dev/null || true
    echo "    retired $u"
  fi
done

echo "==> pi-adsb done. p24 is decode-only (readsb 1090 + dump978-fa 978 -> rack)."
