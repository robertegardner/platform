#!/bin/bash
# platform-bootstrap — first NETWORKED boot baseline for a pi-burn'ed host.
# Installed + enabled by firstrun.sh; runs every boot until it succeeds once
# (guarded by the done-marker + the unit's ConditionPathExists), so a flaky
# first apt run self-heals on the next boot. Idempotent throughout.
# Everything here mirrors the platform provisioner conventions (pi-goes /
# pi-adsb blocks) so `terraform apply` finds a familiar host.
set -euo pipefail

MARKER=/var/lib/platform-bootstrap.done
[ -e "$MARKER" ] && exit 0

echo "platform-bootstrap: start ($(date))"

# --- apt baseline -------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  rtl-sdr git rsync python3 ca-certificates curl jq

# --- locale: en_US.UTF-8 (LANG=C breaks downstream tooling — Belchertown) ----
if ! locale -a 2>/dev/null | grep -qi '^en_US.utf-\?8$'; then
  sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen
  locale-gen
fi
update-locale LANG=en_US.UTF-8

# --- DVB blacklist: keep RTL dongles off the kernel DVB-T driver -------------
BL=/etc/modprobe.d/blacklist-rtlsdr-dvb.conf
if [ ! -f "$BL" ]; then
  cat > "$BL" <<'EOF'
# platform-managed (pi-burn bootstrap): keep RTL-SDRs off the DVB-T kernel
# driver so librtlsdr can claim them.
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2832_sdr
blacklist rtl2830
EOF
  for m in rtl2832_sdr dvb_usb_rtl28xxu rtl2832 rtl2830; do
    modprobe -r "$m" 2>/dev/null || true
  done
  echo "    wrote $BL"
fi

# --- usbfs memory (SDR streams need >16MB URB headroom) -----------------------
US=/etc/tmpfiles.d/usbfs-sdr.conf
if ! grep -s usbfs_memory_mb "$US" >/dev/null; then
  echo "w /sys/module/usbcore/parameters/usbfs_memory_mb - - - - 1000" > "$US"
  systemd-tmpfiles --create "$US" 2>/dev/null \
    || echo 1000 > /sys/module/usbcore/parameters/usbfs_memory_mb 2>/dev/null || true
  echo "    wrote $US (usbfs_memory_mb=1000)"
fi

# --- ready ping (self-hosted ntfy — NEVER ntfy.sh) -----------------------------
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
curl -fsS -m 10 --retry 5 --retry-delay 15 --retry-all-errors \
  -H "Title: platform-bootstrap" \
  -d "host $(hostname) up at ${IP:-unknown-ip} — ready for provisioning" \
  https://ntfy.bobgardner.org/platform-bootstrap \
  || echo "    ntfy ping failed (non-fatal)"

install -d /var/lib
date > "$MARKER"
echo "platform-bootstrap: done ($(date))"
