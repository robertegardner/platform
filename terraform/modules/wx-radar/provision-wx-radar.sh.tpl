#!/usr/bin/env bash
# wx-radar provisioner — nginx that serves the LibreWXR web clients from
# /var/www/radar AND reverse-proxies the LibreWXR API (/v2 /public /health) to
# ${librewxr_upstream}, so the HTTPS page (radar.rg2.io) loads the otherwise
# plain-HTTP tiles same-origin (no mixed-content / CORS). Fully managed — the
# nginx config is (re)written every provision. NB: remote-exec runs WITHOUT
# `set -e` -- guard each step. (templatefile: only $${librewxr_upstream} is
# interpolated; nginx runtime vars are written as backslash-dollar.)
set -uo pipefail

echo "==> wx-radar on $(hostname) — nginx static (/var/www/radar) + proxy -> ${librewxr_upstream}"

# --- 1) packages -------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null 2>&1 || echo "    WARN: apt update failed"
apt-get install -y nginx rsync >/dev/null 2>&1 || echo "    WARN: apt install failed"

# --- 2) deploy the static web root (shared core + the three front-ends) ------
install -d -m 0755 /var/www/radar
if [ -d /tmp/web ]; then
  rsync -a --delete \
    --exclude '*.test.js' --exclude 'package.json' --exclude 'package-lock.json' \
    --exclude 'node_modules' \
    /tmp/web/ /var/www/radar/
  rm -rf /tmp/web
  echo "    deployed web root -> /var/www/radar"
else
  echo "    WARN: /tmp/web not present (no web assets pushed)"
fi

# --- 3) nginx proxy cache (declared in the http{} context via conf.d) --------
install -d -m 0700 /var/cache/nginx/radar
cat > /etc/nginx/conf.d/radar-cache.conf <<'EOF'
# wx-radar managed — short-TTL tile cache to cut LibreWXR upstream load.
proxy_cache_path /var/cache/nginx/radar levels=1:2 keys_zone=radar_cache:10m max_size=512m inactive=10m;
EOF

# --- 4) the site: static front-ends + same-origin API reverse-proxy ----------
cat > /etc/nginx/sites-available/default <<EOF
# wx-radar managed — LibreWXR web clients + API reverse-proxy.
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    root /var/www/radar;
    index index.html;

    gzip on;
    gzip_types text/plain text/css application/javascript application/json image/svg+xml;

    # front-ends (static)
    location / { try_files \$uri \$uri/ =404; }
    location /react/ { try_files \$uri \$uri/ /react/index.html; }   # SPA fallback

    # --- reverse-proxy the LibreWXR API (same-origin: no mixed-content/CORS) ---
    location /v2/ {
        proxy_pass http://${librewxr_upstream};
        proxy_set_header Host \$host;
        proxy_cache radar_cache;
        proxy_cache_valid 200 30s;
        proxy_cache_use_stale error timeout updating;
        add_header X-Cache-Status \$upstream_cache_status;
    }
    location /public/ {
        proxy_pass http://${librewxr_upstream};
        proxy_set_header Host \$host;
        proxy_cache radar_cache;
        proxy_cache_valid 200 20s;
    }
    location = /health {
        proxy_pass http://${librewxr_upstream};
        proxy_set_header Host \$host;
    }

    # --- local GOES overlay layers (goes-archive .85) — narrow wxlayer-only proxy ---
    # Blocks /api/goes/anim (Pillow DoS), /api/goes/emwin*, /api/goes/space, etc.
    location /api/goes/wxlayer/ {
        proxy_pass http://${goes_upstream};
        proxy_set_header Host \$host;
        proxy_cache radar_cache;
        proxy_cache_valid 200 30s;
        proxy_cache_use_stale error timeout updating;
    }
    location /api/goes/ {
        return 404;
    }
}
EOF
echo "    wrote nginx site (root /var/www/radar, proxy -> ${librewxr_upstream})"

if nginx -t >/dev/null 2>&1; then echo "    nginx config OK"; else echo "    WARN: nginx -t failed"; nginx -t; fi
systemctl enable nginx >/dev/null 2>&1 || true
systemctl restart nginx || echo "    WARN: nginx restart failed"
echo "==> wx-radar provision done ($(systemctl is-active nginx))"
