#!/usr/bin/env bash
# wx-page provisioner — nginx serving the static page (/var/www/wx) + same-
# origin reverse-proxies for wx.py's own API (/api, /eink.png), the LibreWXR
# API (/v2 /public /health -> ${librewxr_upstream}), and the local GOES
# gallery (/goes -> ${goes_upstream}); wx.py (stdlib aggregator: MQTT + HA +
# alerts in, JSON/SSE/eink.png out) runs under systemd behind it. Fully
# managed — the nginx config + systemd unit are (re)written every provision;
# /etc/wx-page/wx.env is write-if-absent so on-box secrets survive a
# re-apply. NB: remote-exec runs WITHOUT `set -e` -- guard each step.
# (templatefile: only ${librewxr_upstream}/${goes_upstream} are interpolated;
# nginx runtime vars are written as backslash-dollar.)
set -uo pipefail

echo "==> wx-page on $(hostname) (librewxr=${librewxr_upstream} goes=${goes_upstream})"

# --- 1) packages -------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null 2>&1 || echo "    WARN: apt update failed"
apt-get install -y nginx rsync python3-pillow python3-paho-mqtt python3-websockets fonts-dejavu-core >/dev/null 2>&1 || echo "    WARN: apt install failed"

# --- 2) deploy wx.py + the static web root ------------------------------------
install -d -m 0755 /opt/wx-page
if [ -f /tmp/wx.py ]; then
  install -m 0755 /tmp/wx.py /opt/wx-page/wx.py
  rm -f /tmp/wx.py
  echo "    installed /opt/wx-page/wx.py"
else
  echo "    WARN: /tmp/wx.py not present (no aggregator pushed)"
fi

install -d -m 0755 /var/www/wx
if [ -d /tmp/web ]; then
  rsync -a --delete --exclude 'test/' /tmp/web/ /var/www/wx/
  rm -rf /tmp/web
  echo "    deployed web root -> /var/www/wx"
else
  echo "    WARN: /tmp/web not present (no web assets pushed)"
fi

# --- 3) env / secrets (write-if-absent — secrets survive a re-apply) ---------
install -d -m 0755 /etc/wx-page
if [ ! -f /etc/wx-page/wx.env ]; then
  cat > /etc/wx-page/wx.env <<'EOF'
# wx-page aggregator config. Edit + 'systemctl restart wx-page' to apply.
# Secrets -- fill these in by hand, then uncomment:
# HA_TOKEN=
# MQTT_USER=
# MQTT_PASSWORD=
HA_URL=http://homeassistant.iot:8123
ALERT_API=http://${alert_upstream}
GOES_API=http://192.168.6.85:8095
MQTT_HOST=emqx.srvr
EOF
  chmod 0600 /etc/wx-page/wx.env
  echo "    wrote /etc/wx-page/wx.env (fill in the secrets, then restart wx-page)"
else
  echo "    /etc/wx-page/wx.env present — keeping on-box secrets"
fi

# --- 4) systemd unit -----------------------------------------------------------
cat > /etc/systemd/system/wx-page.service <<'EOF'
[Unit]
Description=wx-page aggregator (MQTT + HA + alerts + GOES -> JSON/SSE/eink.png)
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
EnvironmentFile=/etc/wx-page/wx.env
ExecStart=/usr/bin/python3 /opt/wx-page/wx.py
Restart=on-failure
RestartSec=5
User=www-data
StateDirectory=wx-page
[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable wx-page.service >/dev/null 2>&1 || true
systemctl restart wx-page.service || echo "    WARN: wx-page did not start"

# --- 5) nginx proxy cache (declared in the http{} context via conf.d) --------
install -d -m 0750 -o root -g www-data /var/cache/nginx/wx
cat > /etc/nginx/conf.d/wx-cache.conf <<'EOF'
# wx-page managed — short-TTL cache for the proxied LibreWXR/GOES upstreams.
proxy_cache_path /var/cache/nginx/wx levels=1:2 keys_zone=wx_cache:10m max_size=512m inactive=10m;
EOF

# --- 6) the site: static page + wx.py API + LibreWXR/GOES same-origin proxies -
cat > /etc/nginx/sites-available/default <<EOF
# wx-page managed — static page + wx.py API + LibreWXR/GOES reverse-proxies.
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    root /var/www/wx;
    index index.html;

    gzip on;
    gzip_types text/plain text/css application/javascript application/json image/svg+xml;

    location / { try_files \$uri \$uri/ =404; }

    # --- wx-alert backwards-compat proxy (wx.rg2.io -> .96 cutover) -----------
    location = /api/alert {
        proxy_pass http://${alert_upstream}/api/alert;
        proxy_set_header Host \$host;
    }

    # --- wx.py aggregator (same-origin) ---------------------------------------
    # SSE gets its own location, above /api/: idle MQTT would otherwise sever
    # the stream at nginx's default 60s proxy_read_timeout.
    location = /api/live { proxy_pass http://127.0.0.1:8096; proxy_buffering off; proxy_read_timeout 24h; }
    location /api/ {
        proxy_pass http://127.0.0.1:8096;
        proxy_set_header Host \$host;
        # REQUIRED for SSE: buffering would hold the live event stream hostage.
        proxy_buffering off;
    }
    location = /healthz { proxy_pass http://127.0.0.1:8096; }
    location = /eink.png {
        proxy_pass http://127.0.0.1:8096;
        proxy_set_header Host \$host;
    }

    # --- reverse-proxy the LibreWXR API (same-origin: no mixed-content/CORS) ---
    location /v2/ {
        proxy_pass http://${librewxr_upstream};
        proxy_set_header Host \$host;
        proxy_cache wx_cache;
        proxy_cache_valid 200 30s;
        proxy_cache_use_stale error timeout updating;
        add_header X-Cache-Status \$upstream_cache_status;
    }
    location /public/ {
        proxy_pass http://${librewxr_upstream};
        proxy_set_header Host \$host;
        proxy_cache wx_cache;
        proxy_cache_valid 200 20s;
    }
    location = /health {
        proxy_pass http://${librewxr_upstream};
        proxy_set_header Host \$host;
    }

    # --- local GOES overlay layers + latest card (goes-archive .85) ---
    # Narrow allowlist only (blocks /emwin, /api/goes/anim Pillow DoS, /api/goes/space, etc.).
    location = /goes/api/goes/latest {
        proxy_pass http://${goes_upstream}/api/goes/latest;
        proxy_set_header Host \$host;
        proxy_cache wx_cache;
        proxy_cache_valid 200 30s;
        proxy_cache_use_stale error timeout updating;
    }
    location /goes/api/goes/image/ {
        proxy_pass http://${goes_upstream}/api/goes/image/;
        proxy_set_header Host \$host;
        proxy_cache wx_cache;
        proxy_cache_valid 200 30s;
        proxy_cache_use_stale error timeout updating;
    }
    location /goes/api/goes/wxlayer/ {
        proxy_pass http://${goes_upstream}/api/goes/wxlayer/;
        proxy_set_header Host \$host;
        proxy_cache wx_cache;
        proxy_cache_valid 200 30s;
        proxy_cache_use_stale error timeout updating;
    }
    location /goes/ {
        return 404;
    }
}
EOF
echo "    wrote nginx site (root /var/www/wx, api -> 127.0.0.1:8096, radar -> ${librewxr_upstream}, goes -> ${goes_upstream})"

if nginx -t >/dev/null 2>&1; then echo "    nginx config OK"; else echo "    WARN: nginx -t failed"; nginx -t; fi
systemctl enable nginx >/dev/null 2>&1 || true
systemctl reload nginx || systemctl restart nginx || echo "    WARN: nginx reload/restart failed"

echo "==> wx-page provision done. wx-page: $(systemctl is-active wx-page) / nginx: $(systemctl is-active nginx)"
