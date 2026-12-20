#!/usr/bin/env bash
# install-observability — put one platform host into Prometheus.
#
# Installs the distro's prometheus-node-exporter (noble / bookworm / trixie /
# bullseye all ship it — no GitHub download, works on armhf) with:
#   - the systemd collector  -> every service/timer/mount state, restart counts,
#                               each timer's last trigger
#   - the textfile collector -> platform-timers.prom (timers that will never fire
#                               again; see platform-timers.sh)
# bound to the host's Server-VLAN address only. node_exporter is a passive
# daemon: it answers GETs with numbers and cannot be made to do anything.
#
# Plain bash (NOT a templatefile) so it can also be run by hand:
#   scp install-observability.sh platform-timers.sh <host>:/tmp/ && \
#   ssh <host> 'sudo bash /tmp/install-observability.sh'
# Re-run safe: converges, restarts the exporter only when its flags changed.
# Scraped by homelab-monitor's `platform_node` job; rules in
# homelab-monitor/monitoring/rules/platform.yml.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "ERROR: run as root"; exit 1; }
export DEBIAN_FRONTEND=noninteractive

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
TEXTFILE_DIR=/run/prometheus/node-exporter
DEFAULTS=/etc/default/prometheus-node-exporter

# Server VLAN only — never 0.0.0.0. Override with BIND_IP=<ip>.
BIND_IP="${BIND_IP:-$(ip -4 -o addr show scope global 2>/dev/null \
  | awk '$4 ~ /^192\.168\.6\./ {sub(/\/.*/, "", $4); print $4; exit}')}"
[ -n "$BIND_IP" ] || { echo "ERROR: no 192.168.6.x address here; set BIND_IP=<ip>"; exit 1; }

echo "==> prometheus-node-exporter (bind $BIND_IP:9100)"
if ! dpkg -s prometheus-node-exporter >/dev/null 2>&1; then
  apt-get update -qq
  # --no-install-recommends: skip prometheus-node-exporter-collectors, which
  # drags in smartmontools/ipmitool + its own timers.
  apt-get install -y -qq --no-install-recommends prometheus-node-exporter
fi
echo "d $TEXTFILE_DIR 0755 root root -" > /etc/tmpfiles.d/prometheus-node-exporter.conf
install -d -m 0755 "$TEXTFILE_DIR"

# [.] not \. — the value passes through systemd's EnvironmentFile unquoting.
ARGS="--web.listen-address=$BIND_IP:9100 --collector.systemd --collector.systemd.unit-include=.+[.](service|timer|mount) --collector.systemd.enable-restarts-metrics --collector.textfile.directory=$TEXTFILE_DIR"
# Inside a container /proc and /sys leak the PROXMOX HOST's disks, ZFS, sensors
# and per-core counters (~5,000 series per LXC, all duplicates of host_node).
# Drop them there; on the Pis they are real (SD card, CPU temperature) and stay.
# Only flags that exist back to node_exporter 1.1 (bullseye) — an unknown flag
# stops the exporter from starting.
if systemd-detect-virt --container --quiet 2>/dev/null; then
  for c in zfs diskstats hwmon softnet schedstat thermal_zone cpufreq nfs nfsd mdadm bcache infiniband xfs ipvs edac; do
    ARGS="$ARGS --no-collector.$c"
  done
fi
want="# platform-managed (terraform/modules/observability) — edits are overwritten
ARGS=\"$ARGS\""
changed=0
if [ "$(cat "$DEFAULTS" 2>/dev/null)" != "$want" ]; then
  [ -f "$DEFAULTS" ] && [ ! -f "$DEFAULTS.dist" ] && cp -p "$DEFAULTS" "$DEFAULTS.dist"
  printf '%s\n' "$want" > "$DEFAULTS"
  changed=1
fi

# A bind to a specific address loses the race with the network at boot on DHCP
# hosts; keep retrying instead of staying dead.
install -d /etc/systemd/system/prometheus-node-exporter.service.d
dropin=/etc/systemd/system/prometheus-node-exporter.service.d/10-platform.conf
want_dropin="[Unit]
After=network-online.target
Wants=network-online.target

[Service]
ExecStartPre=/bin/mkdir -p $TEXTFILE_DIR
Restart=always
RestartSec=10"
if [ "$(cat "$dropin" 2>/dev/null)" != "$want_dropin" ]; then
  printf '%s\n' "$want_dropin" > "$dropin"
  changed=1
fi

echo "==> platform-timers (timer health -> textfile collector)"
install -m 0755 "$SRC_DIR/platform-timers.sh" /usr/local/sbin/platform-timers
cat > /etc/systemd/system/platform-timers.service << 'EOF'
[Unit]
Description=Timer health gauges for node_exporter (platform)

[Service]
Type=oneshot
ExecStartPre=/bin/mkdir -p /run/prometheus/node-exporter
ExecStart=/usr/local/sbin/platform-timers
EOF
cat > /etc/systemd/system/platform-timers.timer << 'EOF'
[Unit]
Description=Refresh platform timer-health gauges every minute

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable prometheus-node-exporter platform-timers.timer >/dev/null 2>&1
if [ "$changed" -eq 1 ] || ! systemctl is-active --quiet prometheus-node-exporter; then
  systemctl restart prometheus-node-exporter
fi
systemctl restart platform-timers.timer
systemctl start platform-timers.service

echo "==> verify"
metrics=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  # bash /dev/tcp: the LXC template ships no curl.
  metrics="$( { exec 3<>"/dev/tcp/$BIND_IP/9100" && printf 'GET /metrics HTTP/1.0\r\n\r\n' >&3 && cat <&3; } 2>/dev/null || true)"
  [ -n "$metrics" ] && break
  sleep 1
done
fail=0
for needle in node_systemd_unit_state node_systemd_timer_last_trigger_seconds 'platform_timer_scheduled{'; do
  if grep -F "$needle" <<< "$metrics" > /dev/null; then
    echo "    ok   $needle"
  else
    echo "    MISSING $needle"
    fail=1
  fi
done
[ "$fail" -eq 0 ] || { echo "ERROR: exporter is not serving the expected metrics — journalctl -u prometheus-node-exporter -n 30"; exit 1; }
echo "==> done: http://$BIND_IP:9100/metrics"
