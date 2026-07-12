#!/usr/bin/env bash
# fleetd provisioner — rack LXC (unprivileged). Skeleton only: deps + unit +
# keep-if-absent config. The app (fleetd.py + fleet.yaml) ships from the
# sdr-fleet repo via deploy/deploy-fleetd.sh; the unit stays inert
# (ConditionPathExists) until that first deploy lands.
#
# Re-run safe / write-if-absent. NB: remote-exec runs WITHOUT `set -e`.
set -uo pipefail

echo "==> fleetd provisioning on $(hostname) — port ${fleetd_port}"

# --- 1) Packages -------------------------------------------------------------
if ! python3 -c 'import paho.mqtt, yaml' >/dev/null 2>&1; then
  apt-get update -qq
  apt-get install -y -qq python3 python3-paho-mqtt python3-yaml >/dev/null 2>&1 || \
    echo "    WARN: apt install failed"
fi

# --- 2) Directories ----------------------------------------------------------
install -d -m 0755 /opt/sdr-fleet /etc/sdr-fleet /var/lib/sdr-fleet

# --- 3) Config (write-if-absent so on-box tuning + secrets survive re-apply) --
if [ ! -f /etc/sdr-fleet/fleetd.env ]; then
  cat > /etc/sdr-fleet/fleetd.env <<EOF
# fleetd config. Edit + 'systemctl restart fleetd' to apply.
FLEETD_PORT=${fleetd_port}
FLEET_MQTT_HOST=${mqtt_host}
FLEETD_ROLE_DOWN_SEC=300
FLEETD_HOST_STALE_SEC=90
EOF
  echo "    wrote /etc/sdr-fleet/fleetd.env"
fi
if [ ! -f /etc/sdr-fleet/mqtt.env ]; then
  printf '# FLEET_MQTT_USER=fleet\n# FLEET_MQTT_PASS=changeme\n' > /etc/sdr-fleet/mqtt.env
  chmod 0600 /etc/sdr-fleet/mqtt.env
  echo "    wrote /etc/sdr-fleet/mqtt.env skeleton (fill creds + restart fleetd)"
fi

# --- 4) systemd unit ----------------------------------------------------------
cat > /etc/systemd/system/fleetd.service <<'EOF'
[Unit]
Description=sdr-fleet state service (fleet.srvr)
After=network-online.target
Wants=network-online.target
# Inert until the sdr-fleet repo's deploy-fleetd.sh ships the app
ConditionPathExists=/opt/sdr-fleet/fleetd.py
[Service]
Type=simple
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=/etc/sdr-fleet/fleetd.env
EnvironmentFile=-/etc/sdr-fleet/mqtt.env
ExecStart=/usr/bin/python3 /opt/sdr-fleet/fleetd.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
EOF

# --- 5) Enable + (re)start (never enable --now: won't restart a running unit) --
systemctl daemon-reload
systemctl enable fleetd.service >/dev/null 2>&1 || true
systemctl restart fleetd.service 2>/dev/null || echo "    fleetd inert until app deploy (expected on first provision)"

echo "==> fleetd skeleton done."
