#!/usr/bin/env bash
# comics-display provisioner — rack LXC (unprivileged). Serves a rotating pool
# of classic comics rendered for the reTerminal E1002 (800x480 Spectra 6).
#
# Re-run safe / write-if-absent. NB: remote-exec runs WITHOUT `set -e`, so the
# caller chains this with `&& rm -f` on one line.
set -uo pipefail

echo "==> comics-display provisioning on $(hostname) — port ${comics_port}"

# --- 1) Packages (python3 + Pillow via apt; no pip/venv on the box) ---------
NEED=""
command -v python3 >/dev/null 2>&1 || NEED="$${NEED} python3"
python3 -c 'import PIL' >/dev/null 2>&1 || NEED="$${NEED} python3-pil"
if [ -n "$${NEED}" ]; then
  echo "    installing:$${NEED}"
  apt-get update -qq
  apt-get install -y $${NEED} >/dev/null 2>&1 || echo "    WARN: apt install failed ($${NEED})"
fi

# --- 2) App (provisioner-managed — hashed trigger re-pushes it) -------------
id -u comics >/dev/null 2>&1 || useradd --system --home /var/lib/comics-display --shell /usr/sbin/nologin comics
install -d -m 0755 /opt/comics-display /etc/comics-display
# Data dir holds sources.json (UI-owned) + rendered frames — NEVER clobbered here.
install -d -m 0755 -o comics -g comics /var/lib/comics-display /var/lib/comics-display/pool
chown -R comics:comics /var/lib/comics-display
cp /tmp/comics.py /opt/comics-display/comics.py
chmod 0755 /opt/comics-display/comics.py

# --- 3) Config (write-if-absent so on-box tuning survives a re-apply) -------
if [ ! -f /etc/comics-display/comics.env ]; then
  cat > /etc/comics-display/comics.env <<EOF
# comics-display config. Edit + 'systemctl restart comics-display' to apply.
# (Source add/drop/enable is done live in the web UI, not here.)
COMICS_PORT=${comics_port}
COMICS_DATA_DIR=/var/lib/comics-display
COMICS_REFRESH_SEC=${refresh_sec}
COMICS_AUTO_ADVANCE_SEC=${auto_advance_sec}
COMICS_TZ=${timezone}
TRUSTED_PROXIES=127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,192.168.40.49/32
EOF
  echo "    wrote /etc/comics-display/comics.env"
else
  echo "    /etc/comics-display/comics.env present — keeping on-box tuning"
fi
grep -q '^TRUSTED_PROXIES=' /etc/comics-display/comics.env || echo 'TRUSTED_PROXIES=127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,192.168.40.49/32' >> /etc/comics-display/comics.env
# Sources on our own rg2.io hosts resolve to the proxy's private address from
# here; name them or the fetcher's public-address rule refuses them.
grep -q '^COMICS_FETCH_ALLOW_HOSTS=' /etc/comics-display/comics.env || echo 'COMICS_FETCH_ALLOW_HOSTS=${fetch_allow_hosts}' >> /etc/comics-display/comics.env

# --- 4) systemd unit --------------------------------------------------------
cat > /etc/systemd/system/comics-display.service <<'EOF'
[Unit]
Description=Rotating comics server for the reTerminal E1002
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=comics
Group=comics
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/comics-display
EnvironmentFile=/etc/comics-display/comics.env
ExecStart=/usr/bin/python3 /opt/comics-display/comics.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
EOF

# --- 5) Enable + (re)start (never enable --now — won't reload new config) ----
systemctl daemon-reload
systemctl enable comics-display.service >/dev/null 2>&1 || true
systemctl restart comics-display.service || echo "    WARN: comics-display did not start"

echo "    comics-display: $(systemctl is-active comics-display.service 2>/dev/null)"
echo "==> comics-display done. UI: http://$(hostname -I | awk '{print $$1}'):${comics_port}/  device: /next.png"
