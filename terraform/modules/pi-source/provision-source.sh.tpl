#!/usr/bin/env bash
# Serve this Pi's registry dongles over SoapyRemote: one sdr-source@<id> per
# device on its registry port. The CLIENT selects the dongle with
# remote:driver=rtlsdr + remote:serial=..., so the server needs no device config.
#
# Re-run safe, and quiet on a live stream: packages install only if absent, env
# files are keep-if-absent, and a source is restarted ONLY when its unit or env
# changed or it is not running (a restart drops the consumer's stream).
# Also installs the source/dongle watchdog (sdr-source-watch, 1-min timer).
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

need=""
for p in soapyremote-server soapysdr-module-rtlsdr soapysdr-tools usbutils iproute2; do
  dpkg -s "$p" >/dev/null 2>&1 || need="$need $p"
done
if [ -n "$need" ]; then
  echo "==> apt install:$need"
  apt-get update -qq
  # shellcheck disable=SC2086
  apt-get install -y -qq --no-install-recommends $need >/dev/null
else
  echo "==> SoapyRemote server + RTL module already installed"
fi
# The Debian package ships its own catch-all server unit on the default port; we
# run one server per device on the registry port instead.
systemctl disable --now SoapySDRServer.service >/dev/null 2>&1 || true
# trixie names that unit soapyremote-server.service; its postinst starts it on
# :55132, where a bare driver=remote client would open (and hold) our dongle.
systemctl disable --now soapyremote-server.service >/dev/null 2>&1 || true

SERVER_BIN=$(command -v SoapySDRServer || true)
[ -n "$${SERVER_BIN}" ] || { echo "FATAL: SoapySDRServer not found after install"; exit 1; }

echo "==> socket buffers for SoapyRemote streaming"
cat > /etc/sysctl.d/10-sdr-source.conf <<'EOF'
# SoapyRemote source servers: large socket buffers for high-rate IQ streaming.
net.core.rmem_max=104857600
net.core.wmem_max=104857600
EOF
/sbin/sysctl -p /etc/sysctl.d/10-sdr-source.conf

changed=""
mkdir -p /etc/sdr-source
%{ for id, dev in devices ~}
if [ -f /etc/sdr-source/${id}.env ]; then
  echo "    /etc/sdr-source/${id}.env exists - keeping it"
else
  cat > /etc/sdr-source/${id}.env <<'ENVEOF'
# Source server config for device '${id}' (rendered from the device registry).
# SOAPY_SERIAL is documentary (the CLIENT selects by remote:serial=...).
SOAPY_PORT=${dev.port}
SOAPY_SERIAL=${dev.serial}
ENVEOF
  changed="yes"
  echo "    wrote /etc/sdr-source/${id}.env (port ${dev.port}, serial ${dev.serial})"
fi
%{ endfor ~}

unit=/etc/systemd/system/sdr-source@.service
new_unit="$(mktemp)"
cat > "$new_unit" <<'UNITEOF'
[Unit]
Description=SoapyRemote source server for %i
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
UNITEOF
sed -i "s#__SERVER_BIN__#$${SERVER_BIN}#" "$new_unit"
if cmp -s "$new_unit" "$unit"; then
  echo "    sdr-source@.service unchanged"
else
  install -m 0644 "$new_unit" "$unit"
  systemctl daemon-reload
  changed="yes"
  echo "    sdr-source@.service written"
fi
rm -f -- "$new_unit"

%{ for id, dev in devices ~}
systemctl enable sdr-source@${id} >/dev/null 2>&1
if [ -n "$changed" ] || ! systemctl is-active --quiet sdr-source@${id}; then
  systemctl restart sdr-source@${id}
  echo "    sdr-source@${id} restarted (port ${dev.port})"
else
  echo "    sdr-source@${id} running, nothing changed - left alone"
fi
%{ endfor ~}

echo "==> source/dongle watchdog (sdr-source-watch, 1-min timer)"
# An "active" source can serve nothing for days: dongle off the bus or wedged,
# server hung, unit crash-looping. The watchdog reads sysfs/ss/systemctl only -
# it never opens the dongle or connects to the source - restarts the source
# (usbreset x2 first for a wedge; that one RTL device only, never a hub: the LTE
# modem shares it), with a cooldown, and pushes to the self-hosted ntfy.
# CODE: always rewritten. Config: keep-if-absent. Restarting the timer never
# touches a source.
cat > /usr/local/sbin/sdr-source-watch.py <<'WATCHPYEOF'
${pi_source_watch_py}
WATCHPYEOF
chmod 0755 /usr/local/sbin/sdr-source-watch.py

mkdir -p /etc/sdr-source-watch
if [ -f /etc/sdr-source-watch/watch.env ]; then
  echo "    /etc/sdr-source-watch/watch.env exists - keeping it"
else
  cat > /etc/sdr-source-watch/watch.env <<'EOF'
# keep-if-absent: sdr-source-watch overrides (systemd EnvironmentFile syntax)
# NTFY_URL=https://ntfy.bobgardner.org   # self-hosted - never ntfy.sh
# NTFY_CRIT_TOPIC=sdr-critical           # empty = journal-only
# WATCH_COOLDOWN_SEC=600                 # between recoveries
# WATCH_BACKOFF_SEC=3600                 # ... after 3 that did not cure it
# WATCH_NO_CLIENT_ALERT_RUNS=15          # minutes with no client before a push; 0 = off
# WATCH_CPU_MAX_PCT=50                   # of ONE core, on 5 checks -> restart; 0 = off
# WATCH_USB_RESET=yes                    # no = restart the source only, never usbreset
EOF
fi

cat > /etc/systemd/system/sdr-source-watch.service <<'EOF'
[Unit]
Description=Source/dongle watchdog (silent, hung or crash-looping sdr-source@ -> restart, usbreset, ntfy)

[Service]
Type=oneshot
EnvironmentFile=-/etc/sdr-source-watch/watch.env
ExecStart=/usr/bin/python3 /usr/local/sbin/sdr-source-watch.py
TimeoutStartSec=120
EOF

# No Persistent=: with OnBootSec it leaves the timer elapsed forever after a reboot.
cat > /etc/systemd/system/sdr-source-watch.timer <<'EOF'
[Unit]
Description=Run the source/dongle watchdog every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable sdr-source-watch.timer >/dev/null 2>&1
systemctl restart sdr-source-watch.timer
echo "    sdr-source-watch.timer enabled+restarted"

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

echo "==> volatile journald (reduce SD card wear)"
install -d -m 0755 /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/10-volatile.conf <<'EOF'
# platform-managed: keep high-volume SDR/SatDump logs in RAM, off the microSD.
[Journal]
Storage=volatile
RuntimeMaxUse=64M
EOF
systemctl restart systemd-journald || true

echo "==> dongles visible to SoapySDR"
SoapySDRUtil --find="driver=rtlsdr" 2>/dev/null | grep -E "serial" || echo "    (none - is the dongle plugged in?)"
echo "==> provisioning complete"
