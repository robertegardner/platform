#!/usr/bin/env bash
# Provision the indoor-acquisition LXC (sdr-indoor, beelink-proxmox).
# Acquisition tier: one SoapyRemote source server per registry device, on the
# registry port — mirrors the attic Pi's sdr-source@ pattern, minus the
# source-built vendor drivers (RTL dongles only here; everything is stock apt).
#
# Re-run safe: configs are written keep-if-absent; units are enable + restart
# (never enable --now — it leaves new config unloaded on a running unit).
#
# USB prerequisite (host-side, NOT done here — see the module main.tf header):
# the raw lxc.cgroup2/lxc.mount.entry lines on the node bind /dev/bus/usb in.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

echo "==> apt dependencies"
apt-get update -qq
apt-get install -y -qq usbutils rtl-sdr soapysdr-tools \
  soapysdr-module-rtlsdr soapyremote-server >/dev/null

SERVER_BIN=$(command -v SoapySDRServer || true)
[ -n "$${SERVER_BIN}" ] || { echo "FATAL: SoapySDRServer not found after install"; exit 1; }

echo "==> Per-device source environment files"
mkdir -p /etc/sdr-source
%{ for id, dev in devices ~}
if [ -f /etc/sdr-source/${id}.env ]; then
  echo "    /etc/sdr-source/${id}.env exists - keeping it"
else
  cat > /etc/sdr-source/${id}.env <<'EOF'
# Source server config for device '${id}' (rendered from the device registry).
# SOAPY_SERIAL is documentary here (SoapyRemote serves every local device; the
# CLIENT selects by remote:serial=...) but kept so ops can see the binding.
SOAPY_PORT=${dev.port}
SOAPY_SERIAL=${dev.serial}
EOF
  echo "    wrote /etc/sdr-source/${id}.env (port ${dev.port}, serial ${dev.serial})"
fi
%{ endfor ~}

echo "==> sdr-source@.service unit"
cat > /etc/systemd/system/sdr-source@.service <<'EOF'
[Unit]
Description=SoapyRemote source server for %i (indoor acquisition tier)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=/etc/sdr-source/%i.env
ExecStart=__SERVER_BIN__ --bind=0.0.0.0:$${SOAPY_PORT}
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF
sed -i "s#__SERVER_BIN__#$${SERVER_BIN}#" /etc/systemd/system/sdr-source@.service

systemctl daemon-reload

# UNLIKE the attic Pi (where the live radio historically claimed the shared
# dx-R2), every dongle here is dedicated to exactly one network consumer — so
# sources are enabled at boot and started now. A deviceless server is fine:
# clients just enumerate nothing until the dongle is plugged/visible.
%{ for id, dev in devices ~}
systemctl enable sdr-source@${id} >/dev/null 2>&1
systemctl restart sdr-source@${id}
echo "    sdr-source@${id} enabled+restarted (port ${dev.port})"
%{ endfor ~}

echo "==> USB visibility (informational — empty until the dongle is plugged + raw conf applied)"
lsusb 2>/dev/null | grep -iv "root hub" || echo "    (no non-hub USB devices visible)"
SoapySDRUtil --find="driver=rtlsdr" 2>/dev/null | grep -E "serial|No devices" || true

echo "==> provisioning complete"
