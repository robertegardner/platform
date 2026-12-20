#!/usr/bin/env bash
# Provision the indoor-acquisition LXC (sdr-indoor, beelink-proxmox).
# Acquisition tier: one network source server per registry device, on the
# registry port — mirrors the attic Pi's pattern, minus the source-built vendor
# drivers (RTL dongles only here; everything is stock apt).
#   transport soapy-remote -> sdr-source@<id>  (SoapySDRServer; client selects
#                             the device by remote:serial)
#   transport rtl-tcp      -> rtltcp@<id>      (rtl_tcp pinned to the device by
#                             serial via an index-resolving wrapper that
#                             HARD-FAILS if the serial is absent — never serves
#                             an arbitrary dongle; the pi-wxsat pattern)
#
# Re-run safe: env files are keep-if-absent; units are enable + restart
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
%{ if dev.transport == "rtl-tcp" ~}
  cat > /etc/sdr-source/${id}.env <<'EOF'
# rtl_tcp source config for device '${id}' (rendered from the device registry).
# Tuning (freq/rate/gain) is driven by the CLIENT over the rtl_tcp protocol.
# Selection is by serial, never index (index order is unstable multi-dongle).
RTLTCP_SERIAL=${dev.serial}
RTLTCP_PORT=${dev.port}
EOF
%{ else ~}
  cat > /etc/sdr-source/${id}.env <<'EOF'
# Source server config for device '${id}' (rendered from the device registry).
# SOAPY_SERIAL is documentary here (SoapyRemote serves every local device; the
# CLIENT selects by remote:serial=...) but kept so ops can see the binding.
SOAPY_PORT=${dev.port}
SOAPY_SERIAL=${dev.serial}
EOF
%{ endif ~}
  echo "    wrote /etc/sdr-source/${id}.env (port ${dev.port}, serial ${dev.serial})"
fi
%{ endfor ~}

echo "==> sdr-source@.service unit (SoapyRemote transport)"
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

echo "==> rtltcp@.service unit + serial-resolving wrapper (rtl_tcp transport)"
cat > /usr/local/sbin/rtltcp-serve.sh <<'EOF'
#!/usr/bin/env bash
# Serve one RTL dongle (selected STRICTLY by serial) over rtl_tcp on the LAN.
# Hard-fails if the serial is absent — never serves an arbitrary dongle (the
# co-resident NWR dongle must never be grabbed by an AIS client, and vice versa).
set -uo pipefail
. "/etc/sdr-source/$1.env"
# -d 99 (invalid index) = list-only: rtl_test must never OPEN a device to
# enumerate — it holds/disturbs whichever free dongle sits at index 0.
idx="$(timeout 5 rtl_test -d 99 2>&1 | grep "SN: $${RTLTCP_SERIAL}" | grep -oE '^[[:space:]]*[0-9]+:' | tr -dc '0-9' | head -c3)"
if [ -z "$${idx}" ]; then
  echo "<3>rtltcp-serve[$1]: no dongle with serial '$${RTLTCP_SERIAL}' — refusing to serve another device" >&2
  exit 1
fi
echo "rtltcp-serve[$1]: serial=$${RTLTCP_SERIAL} (index $${idx}) on 0.0.0.0:$${RTLTCP_PORT}"
exec rtl_tcp -d "$${idx}" -a 0.0.0.0 -p "$${RTLTCP_PORT}"
EOF
chmod +x /usr/local/sbin/rtltcp-serve.sh

cat > /etc/systemd/system/rtltcp@.service <<'EOF'
[Unit]
# Soft-retry forever if the dongle isn't enumerated yet.
StartLimitIntervalSec=0
Description=rtl_tcp source server for %i (indoor acquisition tier, serial-pinned)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/sbin/rtltcp-serve.sh %i
Restart=always
RestartSec=10s

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload

# UNLIKE the attic Pi (where the live radio historically claimed the shared
# dx-R2), every dongle here is dedicated to exactly one network consumer — so
# sources are enabled at boot and started now. A deviceless server just
# retries (rtl_tcp) or enumerates nothing (SoapyRemote) until the dongle shows.
%{ for id, dev in devices ~}
%{ if dev.transport == "rtl-tcp" ~}
systemctl enable rtltcp@${id} >/dev/null 2>&1
systemctl restart rtltcp@${id} || true
echo "    rtltcp@${id} enabled+restarted (port ${dev.port}, serial ${dev.serial})"
%{ else ~}
systemctl enable sdr-source@${id} >/dev/null 2>&1
systemctl restart sdr-source@${id}
echo "    sdr-source@${id} enabled+restarted (port ${dev.port})"
%{ endif ~}
%{ endfor ~}

echo "==> dongle-wedge watchdog (indoor-sdr-watch, 1-min timer)"
# These dongles fail by WEDGING (device opens, tuner enumerates, sampling never
# starts — first bite: NWR001 after ~30 h continuous duty, 2026-07-05). The
# consumer-side guards recover their own processes but cannot usbreset the
# dongle; this watchdog detects a connected-but-silent source by TCP
# bytes_acked flow and runs the ladder that works: usbreset x2 + unit restart.
# It ALSO alarms (ntfy sdr-critical) when sysfs lists a dongle but /dev/bus/usb
# has no node for it — the bind mount went stale after a HOST xhci rebind
# (2026-08-25 -> 09-06: 12 days dark, nothing on this box said why). Only
# `pct reboot` on the host cures that, so the push says so.
cat > /usr/local/sbin/indoor-sdr-watch.py <<'WATCHPYEOF'
${indoor_sdr_watch_py}
WATCHPYEOF
chmod +x /usr/local/sbin/indoor-sdr-watch.py

mkdir -p /etc/indoor-acquisition
if [ -f /etc/indoor-acquisition/indoor-sdr-watch.env ]; then
  echo "    indoor-sdr-watch.env exists - keeping it"
else
  cat > /etc/indoor-acquisition/indoor-sdr-watch.env <<'EOF'
# keep-if-absent: indoor-sdr-watch overrides (systemd EnvironmentFile syntax)
# NTFY_URL=https://ntfy.bobgardner.org   # self-hosted — never ntfy.sh
# NTFY_CRIT_TOPIC=sdr-critical           # orphaned-/dev/bus/usb alarm; empty = journal-only
# USB_NODES_REMIND_RUNS=360              # 1-min runs between reminders (~6 h)
EOF
fi

cat > /etc/systemd/system/indoor-sdr-watch.service <<'EOF'
[Unit]
Description=Dongle-wedge watchdog (connected-but-silent sources -> usbreset + unit restart)

[Service]
Type=oneshot
EnvironmentFile=-/etc/indoor-acquisition/indoor-sdr-watch.env
ExecStart=/usr/bin/python3 /usr/local/sbin/indoor-sdr-watch.py
EOF

cat > /etc/systemd/system/indoor-sdr-watch.timer <<'EOF'
[Unit]
Description=Run the dongle-wedge watchdog every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable indoor-sdr-watch.timer >/dev/null 2>&1
systemctl restart indoor-sdr-watch.timer
echo "    indoor-sdr-watch.timer enabled+restarted"

echo "==> SDR port firewall (nftables: sdr_guard)"
command -v nft >/dev/null 2>&1 || { apt-get update -qq || true; apt-get install -y -qq nftables || echo "    WARN: nftables install failed"; }
if command -v nft >/dev/null 2>&1; then
  cat > /etc/sdr-firewall.nft <<'EOF'
table inet sdr_guard
delete table inet sdr_guard
table inet sdr_guard {
  chain input {
    type filter hook input priority 0; policy accept;
    iif "lo" accept
    ct state established,related accept
    ip saddr { 192.168.6.0/24, 100.64.0.0/10 } tcp dport { 1234-1235, 55001-55010 } accept
    ip saddr { 192.168.6.0/24, 100.64.0.0/10 } udp dport { 55001-55010 } accept
    tcp dport { 1234-1235, 55001-55010 } drop
    udp dport { 55001-55010 } drop
  }
}
EOF
  cat > /etc/systemd/system/sdr-firewall.service <<'EOF'
[Unit]
Description=Port-scoped nftables guard for raw SDR sources (SoapyRemote / rtl_tcp)
After=network-pre.target
Before=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'exec "$(command -v nft)" -f /etc/sdr-firewall.nft'
ExecStop=/bin/sh -c 'exec "$(command -v nft)" delete table inet sdr_guard'

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable sdr-firewall.service >/dev/null 2>&1 || true
  systemctl restart sdr-firewall.service || echo "    WARN: sdr-firewall failed to apply"
fi

echo "==> USB visibility (informational — empty until the dongle is plugged + raw conf applied)"
lsusb 2>/dev/null | grep -iv "root hub" || echo "    (no non-hub USB devices visible)"

echo "==> provisioning complete"
