#!/usr/bin/env bash
# Rendered by Terraform (templatefile) and executed as root on the Pi
# (radio.srvr) via `sudo` over SSH from thebeast. Acquisition tier: brings up one
# SoapyRemote source server per PRESENT device from the device registry.
#
# RE-RUN SAFE / build-if-absent. Does NOT rebuild SoapySDR or SoapySDRPlay3
# (already built from source on the Pi). Does NOT enable or start any source
# unit — that would auto-claim a single-client device (the dx-R2) at boot against
# the live radio (sdr-fm@active). Source servers are started by hand inside an
# attended window only. See CLAUDE.md / the Phase 0 build prompt.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

echo "==> SoapyRemote server (build-if-absent)"
if command -v SoapySDRServer >/dev/null 2>&1; then
  echo "    SoapySDRServer already present - keeping it"
else
  apt-get update -qq || true
  # Debian ships the SoapyRemote server + client module in soapysdr-module-remote.
  if apt-get install -y -qq soapysdr-module-remote soapysdr-tools; then
    echo "    installed soapysdr-module-remote via apt"
  fi
  if ! command -v SoapySDRServer >/dev/null 2>&1; then
    echo "    apt did not provide SoapySDRServer - building SoapyRemote from source"
    apt-get install -y -qq git cmake g++ make libsoapysdr-dev pkg-config
    tmp="$(mktemp -d)"
    git clone --depth 1 https://github.com/pothosware/SoapyRemote.git "$tmp/SoapyRemote"
    cmake -S "$tmp/SoapyRemote" -B "$tmp/SoapyRemote/build" -DCMAKE_BUILD_TYPE=Release
    cmake --build "$tmp/SoapyRemote/build" -j"$(nproc)"
    cmake --install "$tmp/SoapyRemote/build"
    rm -rf "$tmp"
  fi
fi
command -v SoapySDRServer >/dev/null 2>&1 || { echo "FATAL: SoapySDRServer still missing"; exit 1; }
# Absolute path for the unit's ExecStart — apt installs to /usr/bin, the source
# build to /usr/local/bin; detect whichever is present.
SERVER_BIN="$(command -v SoapySDRServer)"
echo "    SoapySDRServer at $${SERVER_BIN}"

echo "==> socket buffers for SoapyRemote streaming"
# SoapyRemote installs a sysctl drop recommending 100 MB socket buffers, but a
# file landing post-boot is never applied — the Pi sat at the 4 MB default and
# 8 Msps CS16 streams stalled after ~6 s (proven in the Phase 0B tuning window;
# raising these fixed it). Persist to /etc/sysctl.d and apply now.
cat > /etc/sysctl.d/10-sdr-source.conf <<'EOF'
# SoapyRemote source servers: large socket buffers for high-rate IQ streaming.
net.core.rmem_max=104857600
net.core.wmem_max=104857600
EOF
/sbin/sysctl -p /etc/sysctl.d/10-sdr-source.conf

echo "==> disable the PoE USB hubs' built-in NIC"
# Both attic SDR hubs are PoE-powered and embed an RTL8153 NIC (0bda:8153) — the
# hub's ethernet is its POWER feed, so the hubs can't be swapped or the NIC
# unplugged. The NIC itself is unused (Pi networking is onboard eth0), but its
# interrupt errors (r8152 status -71) reset the WHOLE hub; on 2026-10-03 the
# second reset left AIS001 unable to re-enumerate (port abandoned, AIS dark).
# Deauthorize it so it is never configured or polled. PoE/hub power is
# unaffected. Only radio.srvr runs this module — do NOT copy this rule to a host
# that uses an RTL8153 for real networking.
cat > /etc/udev/rules.d/60-disable-hub-nic.rules <<'EOF'
# platform-managed (pi-acquisition): deauthorize the PoE USB hubs' unused RTL8153 NIC.
ACTION=="add", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="0bda", ATTR{idProduct}=="8153", ATTR{authorized}="0"
EOF
udevadm control --reload
for d in /sys/bus/usb/devices/*; do
  if [ "$(cat "$d/idVendor" 2>/dev/null):$(cat "$d/idProduct" 2>/dev/null)" = "0bda:8153" ]; then
    echo 0 > "$d/authorized"
  fi
done

echo "==> SDRplay loader path fix"
# SoapySDRPlay3 lives in /usr/local/lib and needs libsdrplay_api.so.3 (also in
# /usr/local/lib), which is not on this host's default loader path. Without this,
# the source server cannot dlopen the SDRplay module and the dx-R2 won't open.
echo "/usr/local/lib" > /etc/ld.so.conf.d/usrlocal-sdrplay.conf
ldconfig

echo "==> SoapyRTLSDR module (build-if-absent)"
# Needed to serve the RTL2838 (interim scanner source) over SoapyRemote. The
# Pi's SoapySDR is built from source in /usr/local, so the apt module may not
# match its ABI/module path — build SoapyRTLSDR from source against it if the
# factory isn't visible. librtlsdr itself comes from apt.
# grep without -q: under pipefail, -q's early exit can SIGPIPE the producer
# and fail the pipeline on a genuine match.
if LD_LIBRARY_PATH=/usr/local/lib SoapySDRUtil --info 2>/dev/null | grep -i rtlsdr >/dev/null; then
  echo "    rtlsdr factory already visible - keeping it"
else
  apt-get update -qq || true
  apt-get install -y -qq librtlsdr-dev rtl-sdr git cmake g++ make pkg-config
  tmp="$(mktemp -d)"
  git clone --depth 1 https://github.com/pothosware/SoapyRTLSDR.git "$tmp/SoapyRTLSDR"
  cmake -S "$tmp/SoapyRTLSDR" -B "$tmp/SoapyRTLSDR/build" -DCMAKE_BUILD_TYPE=Release
  cmake --build "$tmp/SoapyRTLSDR/build" -j"$(nproc)"
  cmake --install "$tmp/SoapyRTLSDR/build"
  rm -rf "$tmp"
  ldconfig
  LD_LIBRARY_PATH=/usr/local/lib SoapySDRUtil --info 2>/dev/null | grep -i rtlsdr >/dev/null \
    || { echo "FATAL: rtlsdr factory still not visible after build"; exit 1; }
fi

echo "==> SoapyAirspyHF module (build-if-absent)"
# Needed to serve the Airspy HF+ (am-broadcast) over SoapyRemote. Debian ships no
# soapysdr-module-airspyhf, so build it from source against libairspyhf-dev (which
# IS in apt; the runtime libairspyhf.so is already present via SatDump). The
# Airspy R2 (driver=airspy) is already served by the apt libairspySupport module —
# only the HF+ driver is missing. grep without -q (pipefail SIGPIPE on match).
if LD_LIBRARY_PATH=/usr/local/lib SoapySDRUtil --info 2>/dev/null | grep -i airspyhf >/dev/null; then
  echo "    airspyhf factory already visible - keeping it"
else
  apt-get update -qq || true
  apt-get install -y -qq libairspyhf-dev git cmake g++ make pkg-config
  tmp="$(mktemp -d)"
  git clone --depth 1 https://github.com/pothosware/SoapyAirspyHF.git "$tmp/SoapyAirspyHF"
  cmake -S "$tmp/SoapyAirspyHF" -B "$tmp/SoapyAirspyHF/build" -DCMAKE_BUILD_TYPE=Release
  cmake --build "$tmp/SoapyAirspyHF/build" -j"$(nproc)"
  cmake --install "$tmp/SoapyAirspyHF/build"
  rm -rf "$tmp"
  ldconfig
  LD_LIBRARY_PATH=/usr/local/lib SoapySDRUtil --info 2>/dev/null | grep -i airspyhf >/dev/null \
    || { echo "FATAL: airspyhf factory still not visible after build"; exit 1; }
fi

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
SOAPY_PORT=${dev.port}
SOAPY_DEVICE_ARGS=${dev.soapy_args}
EOF
%{ endif ~}
  echo "    wrote /etc/sdr-source/${id}.env (port ${dev.port})"
fi
%{ endfor ~}

echo "==> sdr-source@.service unit"
# %i is the device id; SOAPY_PORT comes from /etc/sdr-source/%i.env. With a
# single present device a lone server is fine (per-device isolation-by-serial is
# a later decision per the architecture doc).
cat > /etc/systemd/system/sdr-source@.service <<'EOF'
[Unit]
Description=SoapyRemote source server for %i (acquisition tier)
After=network-online.target sdrplay.service
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=/etc/sdr-source/%i.env
Environment=LD_LIBRARY_PATH=/usr/local/lib
ExecStart=__SERVER_BIN__ --bind=0.0.0.0:$${SOAPY_PORT}
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

# Substitute the detected server path (use # as delimiter — path has slashes).
sed -i "s#__SERVER_BIN__#$${SERVER_BIN}#" /etc/systemd/system/sdr-source@.service

echo "==> rtltcp@.service unit + serial-resolving wrapper (rtl-tcp transport)"
# For registry devices with transport rtl-tcp (e.g. the V4/AIS001's attic seat):
# a serial-pinned rtl_tcp server, hard-failing if the serial is absent so it can
# never grab another dongle (the sdr-indoor / pi-wxsat pattern). Dormant until
# such a device is present:true.
command -v rtl_test >/dev/null 2>&1 || apt-get install -y -qq rtl-sdr
cat > /usr/local/sbin/rtltcp-serve.sh <<'EOF'
#!/usr/bin/env bash
# Serve one RTL dongle (selected STRICTLY by serial) over rtl_tcp on the LAN.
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
Description=rtl_tcp source server for %i (acquisition tier, serial-pinned)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/sbin/rtltcp-serve.sh %i
Restart=always
RestartSec=10s
# A wedged rtl_tcp (stale USB handle) ignores SIGTERM, so a restart otherwise
# blocks for the default 90s stop timeout — longer than the ais-watch bounce's
# 15s ssh window, which made the watchdog's auto-recovery always "fail" and
# leave AIS dark (2026-07-17, ~12h). SIGKILL after 5s is safe: rtl_tcp holds
# no state worth a graceful stop.
TimeoutStopSec=5

[Install]
WantedBy=multi-user.target
EOF

# fm-source-bounce: forced-command target for radio-compute's id_fm_bounce key
# (fm-watch). Always rewritten (platform-managed).
cat > /usr/local/sbin/fm-source-bounce <<'EOF'
#!/usr/bin/env bash
# platform-managed: forced-command target for radio-compute's id_fm_bounce key
# (fm-watch). Re-grabs a dx-R2 the SDRplay API service lost after a USB re-enumeration.
set -u
sudo /usr/bin/systemctl restart sdrplay
sleep 3
sudo /usr/bin/systemctl restart sdr-source@dx-r2
EOF
chown root:root /usr/local/sbin/fm-source-bounce
chmod 0755 /usr/local/sbin/fm-source-bounce

systemctl daemon-reload

# Intentionally NOT enabling/starting any sdr-source@ instance: the dx-R2 is
# single-client and the live radio claims it at boot. Start a source server by
# hand only after stopping sdr-fm@active, in an attended window.
#
# Exception (by hand, at cutover — not here): sdr-source@rtl-2838 MAY be
# enabled at boot once the Pi's EMS job is retired (SCHEDULER_EMS_DEFAULT=false)
# — its only client is the rack scanner-compute, so there is no contention.
#
# rtl-tcp transport devices ARE enabled+started here: each is dedicated to
# exactly one network consumer (no dx-R2-style contention), and the unit
# soft-retries until its dongle appears.
%{ for id, dev in devices ~}
%{ if dev.transport == "rtl-tcp" ~}
systemctl enable rtltcp@${id} >/dev/null 2>&1
systemctl restart rtltcp@${id} || true
echo "    rtltcp@${id} enabled+restarted (port ${dev.port}, serial ${dev.serial})"
%{ endif ~}
%{ endfor ~}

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

echo "==> source/dongle watchdog (sdr-source-watch, 1-min timer)"
# Restart wedged/CPU-spinning sdr-source@ units passively via sysfs/ss/systemctl.
# Default WATCH_USB_RESET=no on radio.srvr: 5 SDRs share powered PoE hubs.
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
# WATCH_COOLDOWN_SEC=600
# WATCH_BACKOFF_SEC=3600
# WATCH_NO_CLIENT_ALERT_RUNS=15
# WATCH_CPU_MAX_PCT=50
WATCH_USB_RESET=no
EOF
fi

cat > /etc/systemd/system/sdr-source-watch.service <<'EOF'
[Unit]
Description=Source watchdog (silent, hung or crash-looping sdr-source@ -> restart, ntfy)

[Service]
Type=oneshot
EnvironmentFile=-/etc/sdr-source-watch/watch.env
ExecStart=/usr/bin/python3 /usr/local/sbin/sdr-source-watch.py
TimeoutStartSec=120
EOF

# No Persistent=: with OnBootSec it leaves the timer elapsed forever after a reboot.
cat > /etc/systemd/system/sdr-source-watch.timer <<'EOF'
[Unit]
Description=Run the source watchdog every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable sdr-source-watch.timer >/dev/null 2>&1 || true
systemctl restart sdr-source-watch.timer || true
echo "    sdr-source-watch.timer enabled+restarted (WATCH_USB_RESET=no)"

echo "==> volatile journald (reduce SD card wear)"
install -d -m 0755 /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/10-volatile.conf <<'EOF'
# platform-managed: keep high-volume SDR/SatDump logs in RAM, off the microSD.
[Journal]
Storage=volatile
RuntimeMaxUse=64M
EOF
systemctl restart systemd-journald || true

echo "==> provisioning complete (units laid down, not started)"
%{ for id, dev in devices ~}
echo "    device '${id}' -> sdr-source@${id} on port ${dev.port} (${dev.soapy_args})"
%{ endfor ~}
