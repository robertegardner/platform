#!/usr/bin/env bash
# weather-compute provisioner — rack LXC (unprivileged). The REPORT-ONLY half of
# the weather2 fold: weewx COLLECTION stays on the Pi Zero (Vantage DMPAFT only
# works over the local BT serial). The Zero replicates its archive DB here via
# Litestream (SFTP push -> ${replica_path}); this box RESTORES a faithful copy on
# a timer and runs `weectl report run` (Belchertown + Seasons) + serves it via
# nginx. It NEVER runs weewxd (so it can never double-collect or double-upload —
# weewx.service is masked).
#
# Re-run safe. NB: remote-exec runs WITHOUT `set -e`.
set -uo pipefail

REPLICA="${replica_path}"
DB="${db_path}"
LS_VER="${litestream_version}"
echo "==> weather-compute on $(hostname) — report-only weewx (restore $${REPLICA} -> $${DB}), nginx"

# --- 1) Base packages (the Ubuntu LXC template ships no curl/wget/gnupg) ------
apt-get update -qq
apt-get install -y wget gnupg dirmngr nginx rsync sqlite3 curl python3-paho-mqtt python3-setuptools locales imagemagick >/dev/null 2>&1 \
  || echo "    WARN: base package install failed"

# --- 1a) A REAL locale (the LXC default LANG=C is load-bearing) ---------------
# Belchertown embeds the system locale as a BCP-47 tag for the live tiles' JS.
# With LANG=C it bakes "C" into the page; the browser's Intl/toLocaleString then
# throws "Invalid language tag: C" on every MQTT message — Paho catches it as a
# fatal error and drops the connection, so the live-tile MQTT toggles
# connected<->lost forever. Generate en_US.UTF-8 so it embeds "en-US".
locale-gen en_US.UTF-8 >/dev/null 2>&1 && update-locale LANG=en_US.UTF-8 >/dev/null 2>&1 \
  && echo "    locale: en_US.UTF-8 generated" || echo "    WARN: locale-gen failed"

# --- 1b) Timezone = America/Chicago (Cape Girardeau, Central) -----------------
# weectl report run renders timestamps in the system TZ, and Belchertown bakes the
# resulting UTC offset into the page (tzAdjustedMoment). A UTC LXC makes the site
# show times ~5h in the future + confuses the live-tile freshness logic. Set it to
# the station's zone (DST-aware) so the embedded offset is correct year-round.
ln -sf /usr/share/zoneinfo/America/Chicago /etc/localtime
echo "America/Chicago" > /etc/timezone
echo "    timezone: $(date '+%Z %z')"

# --- 2) weewx 5 from the weewx apt repo (for the skins + weectl report run) ---
if command -v weewxd >/dev/null 2>&1 || dpkg -l weewx >/dev/null 2>&1; then
  echo "    weewx present: $(weewxd --version 2>/dev/null)"
else
  echo "    adding the weewx apt repo + installing weewx 5"
  gpg --no-default-keyring --keyring /tmp/wx-kr.gpg --keyserver keyserver.ubuntu.com \
    --recv-keys B7D370EC17FC079E >/dev/null 2>&1 \
    && gpg --no-default-keyring --keyring /tmp/wx-kr.gpg --export > /etc/apt/trusted.gpg.d/weewx.gpg \
    || echo "    WARN: weewx key import failed"
  rm -f /tmp/wx-kr.gpg
  echo "deb [arch=all] https://weewx.com/apt/python3 buster main" > /etc/apt/sources.list.d/weewx.list
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y weewx >/dev/null 2>&1 \
    || echo "    WARN: weewx install failed — check the repo/suite at apply time"
fi

# --- 2b) py3.12 compat for the migrated Belchertown skin ---------------------
# belchertown.py calls locale.format(), REMOVED in Python 3.12 (this LXC is noble
# = 3.12; the Zero's 3.11 still has it). Without this the Belchertown report crashes
# (AttributeError) and only Seasons renders. locale.format_string() has the same
# signature. Idempotent — only bare `locale.format(` calls are touched, and it's a
# no-op once patched / if the skin isn't migrated yet.
BPY=/etc/weewx/bin/user/belchertown.py
if [ -f "$BPY" ] && grep -q "locale\.format(" "$BPY"; then
  sed -i 's/locale\.format(/locale.format_string(/g' "$BPY"
  echo "    patched belchertown.py locale.format -> locale.format_string (py3.12)"
fi

# --- 2c) point the Belchertown radar card at the self-hosted radar -----------
# The skin's radar_html defaults to an external NWS loop GIF; enforce our
# self-hosted wxr.rg2.io embed (radar_html + radar_html_dark) so a re-provision
# keeps it. Idempotent: rewrites only those two keys. weewx caches the compiled
# template by the parent .tmpl mtime, so touch it to force a fresh render.
SKIN=/etc/weewx/skins/Belchertown/skin.conf
if [ -f "$SKIN" ]; then
  python3 - "$SKIN" <<'PY'
import sys
p = sys.argv[1]
IF = '<iframe style="width:650px;height:360px;border:0;border-radius:8px" src="${radar_embed_url}" loading="lazy" title="Radar"></iframe>'
out = []
for ln in open(p).read().split("\n"):
    s = ln.strip()
    if s.startswith("radar_html_dark"):
        out.append("    radar_html_dark = '%s'" % IF)
    elif s.startswith("radar_html ="):
        out.append("    radar_html = '%s'" % IF)
    else:
        out.append(ln)
open(p, "w").write("\n".join(out))
PY
  touch /etc/weewx/skins/Belchertown/pi/index.html.tmpl 2>/dev/null || true
  echo "    radar card -> self-hosted embed (${radar_embed_url})"
else
  echo "    WARN: Belchertown skin.conf not found — radar card unchanged"
fi

# --- 3) NEVER run weewxd here — mask it (report-only box) ---------------------
# weectl report run only fires reports; masking weewx.service makes it impossible
# to accidentally start collection/uploads (which would double-publish vs the Zero).
systemctl stop weewx 2>/dev/null || true
systemctl mask weewx.service >/dev/null 2>&1 || true
echo "    weewx.service masked (report-only; never collects/uploads)"

# --- 4) Litestream (pinned; restore-only on the rack) ----------
# Pinned + UPGRADED on mismatch (was install-if-absent, which could never move
# off the v0.3.13 that silently wedged twice: 2026-07-12, 2026-09-23). v0.5
# release assets are named litestream-<ver>-linux-<arch> (no 'v', x86_64/armv7);
# v0.3 used litestream-v<ver>-linux-<amd64|arm64|arm6|arm7>.
LS_HAVE="$(litestream version 2>/dev/null | sed 's/^v//')"
if [ "$LS_HAVE" = "$LS_VER" ]; then
  echo "    litestream present: v$LS_HAVE"
else
  case "$(uname -m)" in
    x86_64) LS_ARCH=x86_64; LS_ARCH3=amd64 ;;
    aarch64) LS_ARCH=arm64; LS_ARCH3=arm64 ;;
    armv7l) LS_ARCH=armv7; LS_ARCH3=arm7 ;;
    armv6l) LS_ARCH=armv6; LS_ARCH3=arm6 ;;
    *) LS_ARCH=x86_64; LS_ARCH3=amd64 ;;
  esac
  case "$LS_VER" in
    0.3.*) LS_ASSET="litestream-v$${LS_VER}-linux-$${LS_ARCH3}.tar.gz" ;;
    *)     LS_ASSET="litestream-$${LS_VER}-linux-$${LS_ARCH}.tar.gz" ;;
  esac
  URL="https://github.com/benbjohnson/litestream/releases/download/v$${LS_VER}/$${LS_ASSET}"
  if wget -qO /tmp/litestream.tgz "$URL" && tar xzf /tmp/litestream.tgz -C /tmp litestream; then
    if install -m 0755 /tmp/litestream /usr/local/bin/litestream; then
      echo "    installed litestream $(litestream version 2>/dev/null) (was: $${LS_HAVE:-none}, $${LS_ARCH})"
    else
      echo "    WARN: litestream install failed — keeping $${LS_HAVE:-none}"
    fi
    rm -f /tmp/litestream /tmp/litestream.tgz
  else
    echo "    WARN: litestream $LS_VER download failed — keeping $${LS_HAVE:-none}; re-run the apply"
  fi
fi
# The Zero SFTP-pushes its replica here (authorise its id_litestream key with:
#   command="internal-sftp -d ${replica_path}",restrict,from="192.168.6.32" <pubkey>).
install -d -m 0755 "$REPLICA"

# --- 5) Report job: restore the replica + regenerate the site ----------------
cat > /usr/local/sbin/weather-report.sh <<EOF
#!/usr/bin/env bash
# platform-managed (weather-compute): restore the Litestream replica + run reports.
# LANG must be a real locale (not C) or Belchertown bakes "C" into the live-tile
# JS and the browser's MQTT handler crashes on every message (see provisioner 1a).
export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8
set -uo pipefail
REPLICA="${replica_path}"
DB="${db_path}"
LOG=/var/log/weather-report.log
# Restore the newest replica to a temp, then swap in (litestream -o won't clobber).
rm -f "\$DB.new"
if /usr/local/bin/litestream restore -o "\$DB.new" "file://\$REPLICA" >>\$LOG 2>&1; then
  chown weewx:weewx "\$DB.new" 2>/dev/null || true
  mv -f "\$DB.new" "\$DB"
else
  echo "\$(date -Is) restore skipped (replica not ready?)" >>\$LOG
  rm -f "\$DB.new"
fi
# Regenerate Belchertown + Seasons from whatever DB is present.
/usr/bin/weectl report run --config=/etc/weewx/weewx.conf >>\$LOG 2>&1 || \
  echo "\$(date -Is) weectl report run failed" >>\$LOG
EOF
chmod +x /usr/local/sbin/weather-report.sh

cat > /etc/systemd/system/weather-report.service <<'EOF'
[Unit]
Description=Restore the weewx replica + regenerate the weather site
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/weather-report.sh
EOF
cat > /etc/systemd/system/weather-report.timer <<EOF
[Unit]
Description=Regenerate the weather site periodically
[Timer]
OnBootSec=3min
OnUnitActiveSec=${report_interval_min}min
AccuracySec=20s
[Install]
WantedBy=timers.target
EOF

# --- 6) nginx — serve the Belchertown site -----------------------------------
# Belchertown's HTML_ROOT is /var/www/html (the migrated weewx.conf), so its index
# lands at /var/www/html/index.html — nginx's root is /var/www/html (Belchertown at
# /; Seasons, at the default HTML_ROOT /var/www/html/weewx, is then at /weewx/).
install -d -m 0755 /var/www/html/weewx
if ! grep -s "weather-compute managed" /etc/nginx/sites-available/default >/dev/null 2>&1; then
  cat > /etc/nginx/sites-available/default <<'EOF'
# weather-compute managed — serve the Belchertown site at /.
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    root /var/www/html;
    index index.html;
    server_name _;

    # Self-hosted radar (wx-radar LXC, vmid_base+9 = 192.168.6.91) proxied
    # same-origin so the Belchertown radar-card iframe (/leaflet/?embed) loads
    # via both w.rg2.io AND the weather.bobgardner.org Cloudflare tunnel (the
    # iframe inherits the parent origin's CF-Access cookie; a cross-domain
    # wxr.rg2.io iframe would be LAN-only + unauthenticated).
    location /leaflet/  { proxy_pass http://192.168.6.91; }
    location /maplibre/ { proxy_pass http://192.168.6.91; }
    location /react/    { proxy_pass http://192.168.6.91; }
    location /shared/   { proxy_pass http://192.168.6.91; }
    location /v2/       { proxy_pass http://192.168.6.91; }
    location /public/   { proxy_pass http://192.168.6.91; }
    location = /health  { proxy_pass http://192.168.6.91; }

    location / { try_files $uri $uri/ =404; }
}
EOF
  echo "    wrote nginx default site (root /var/www/html)"
fi
systemctl enable nginx >/dev/null 2>&1 || true
systemctl restart nginx || echo "    WARN: nginx restart failed"

# --- 7) Enable the report timer ----------------------------------------------
systemctl daemon-reload
systemctl enable weather-report.timer >/dev/null 2>&1 || true
systemctl restart weather-report.timer || true
echo "    weather-report.timer: $(systemctl is-active weather-report.timer 2>/dev/null) (every ${report_interval_min}m)"

# --- 8) Local webcam snapshots (the Zero's getpix.sh, folded onto the rack) ---
# The Belchertown page embeds local camera snapshots from the 192.168.90.x camera
# VLAN (the rack can route to it). On the Zero these came from a getpix.sh cron;
# here a timer fetches them into the web root. KEEP-IF-ABSENT (camera IPs are
# hand-set) so on-box edits survive a re-apply.
install -d -m 0755 -o www-data -g www-data /var/www/html/images
if [ ! -f /usr/local/sbin/weather-webcam.sh ]; then
  cat > /usr/local/sbin/weather-webcam.sh <<'SH'
#!/usr/bin/env bash
# platform-managed (weather-compute): fetch local webcam snapshots for the site.
# Edit the camera URLs / output names here if they change.
set -uo pipefail
D=/var/www/html/images
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
CURL_TLS=(-k)
[ -n "$${WEBCAM_CA_BUNDLE:-}" ] && CURL_TLS=(--cacert "$WEBCAM_CA_BUNDLE")
get(){ curl -fsSL "$${CURL_TLS[@]}" --max-time 12 --max-filesize 10485760 -o "$T/s.jpeg" "$1"; }
get https://192.168.90.218/snap.jpeg && convert "jpeg:$T/s.jpeg" "$D/lastimage.png" || echo "cam 218 (lastimage) failed"
get https://192.168.90.205/snap.jpeg && convert "jpeg:$T/s.jpeg" "$D/backyard.png"  || echo "cam 205 (backyard) failed"
get https://192.168.90.131/snap.jpeg && cp "$T/s.jpeg" "$D/driveway.jpeg"             || echo "cam 131 (driveway) failed"
SH
  chmod +x /usr/local/sbin/weather-webcam.sh
  echo "    wrote /usr/local/sbin/weather-webcam.sh"
fi
# The unit runs as www-data (below). Snapshots an earlier root-run fetch left
# behind are root-owned, and convert/cp overwrite in place, so every fetch
# would fail with EACCES and the site images would freeze. Hand over exactly
# the files the on-box script (keep-if-absent, maybe hand-edited) writes.
for f in $(grep -oE '\$D/[A-Za-z0-9._-]+' /usr/local/sbin/weather-webcam.sh | sed 's#^\$D/##' | sort -u); do
  [ -f "/var/www/html/images/$f" ] && chown www-data:www-data "/var/www/html/images/$f"
done
cat > /etc/systemd/system/weather-webcam.service <<'EOF'
[Unit]
Description=Fetch local webcam snapshots for the weather site
[Service]
Type=oneshot
User=www-data
Group=www-data
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/www/html/images
ExecStart=/usr/local/sbin/weather-webcam.sh
EOF
cat > /etc/systemd/system/weather-webcam.timer <<'EOF'
[Unit]
Description=Fetch webcam snapshots periodically
[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
AccuracySec=20s
[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable weather-webcam.timer >/dev/null 2>&1 || true
systemctl restart weather-webcam.timer || true
# The migrated Belchertown hook hard-codes http://weather.bobgardner.org/images/...
# for the cams — mixed content (blocked) on the HTTPS site. Make them root-relative.
HOOK=/etc/weewx/skins/Belchertown/index_hook_after_station_info.inc
[ -f "$HOOK" ] && sed -i 's#http://weather\.bobgardner\.org/images/#/images/#g' "$HOOK" \
  && echo "    webcam refs in the Belchertown hook made root-relative"

# --- replica freshness watchdog -----------------------------------------------
# The Zero's litestream can wedge SILENTLY (2026-07-12: 20 h stale after a
# 'checkpoint: database is locked' error — process stays active, stops syncing,
# stops logging). Nothing else watches replica freshness, so alert via the
# self-hosted ntfy when the restored archive ages past the threshold.
cat > /usr/local/sbin/weewx-freshness.sh <<'EOF'
#!/bin/bash
# platform-managed (weather-compute): alert when the restored weewx archive
# goes stale. The Zero's litestream can wedge SILENTLY (2026-07-12: 20 h dark
# after a 'checkpoint: database is locked' error — process stays active, just
# stops syncing), and nothing else watches replica freshness.
# 2026-09-23..30: it wedged again, the WAL grew to 414 MB, and ~1.5 days later
# weewxd on the Zero itself crash-looped 'database is locked' (collection +
# MQTT dead) — 7 days dark. This watchdog DID fire the whole time, but only to
# the weather-cape topic nobody receives. Now pushes the sdr-critical topic
# (the one that reaches the phone) + weather-cape, escalates to urgent after
# 24 h, and keeps its marker in /var/lib so a reboot can't eat the recovery push.
set -u
. /etc/weather-compute/freshness.env 2>/dev/null || true
DB="$${WEEWX_DB:-/var/lib/weewx/weewx.sdb}"
MAX_AGE="$${FRESH_MAX_AGE_SEC:-1800}"       # stale threshold: 30 min
REALERT="$${FRESH_REALERT_SEC:-21600}"      # re-alert while stale: 6 h
URGENT="$${FRESH_URGENT_SEC:-86400}"        # stale this long -> urgent: 24 h
STATE_DIR="$${FRESH_STATE_DIR:-/var/lib/weewx-freshness}"
STATE="$STATE_DIR/stale"
NTFY_URL="$${NTFY_URL:-https://ntfy.bobgardner.org}"   # self-hosted — NEVER ntfy.sh
CRIT_TOPIC="$${CRIT_TOPIC-sdr-critical}"    # the topic that reaches the phone
NTFY_TOPIC="$${NTFY_TOPIC-weather-cape}"    # secondary copy; empty = skip
mkdir -p "$STATE_DIR"
rm -f /run/weewx-freshness.stale            # pre-2026-09-30 marker location

latest=$(sqlite3 "file:$${DB}?mode=ro" 'SELECT MAX(dateTime) FROM archive;' 2>/dev/null)
case "$latest" in ''|*[!0-9]*) latest=0;; esac
now=$(date +%s)
age=$(( now - latest ))

notify() { # $1=title $2=body $3=priority $4=tags — best-effort, never fails the check
  local t
  [ -n "$NTFY_URL" ] || return 0
  for t in "$CRIT_TOPIC" "$NTFY_TOPIC"; do
    [ -n "$t" ] || continue
    curl -fsS -m 10 -o /dev/null -H "Title: $1" -H "Priority: $3" -H "Tags: $4" \
      -d "$2" "$NTFY_URL/$t" 2>/dev/null \
      || echo "weewx-freshness: ntfy push to $t FAILED"
  done
}
human() { local m=$(( $1 / 60 )); [ "$m" -ge 60 ] && echo "$(( m / 60 ))h$(( m % 60 ))m" || echo "$${m}m"; }

if [ "$age" -gt "$MAX_AGE" ]; then
  last=0; [ -f "$STATE" ] && last=$(cat "$STATE" 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0;; esac
  if [ $(( now - last )) -ge "$REALERT" ]; then
    prio=high; [ "$age" -ge "$URGENT" ] && prio=urgent
    notify "weather site STALE ($(human "$age"))" \
      "weather-compute (.87) newest weewx record is $(human "$age") old (threshold $(human "$MAX_AGE")); weather.bobgardner.org is frozen. On weather2.srvr check: (1) weewx journal for 'database is locked' crash-loop / Zero DB MAX(dateTime) — if the Zero itself is stale, stop litestream-replicate so weewx can write; (2) litestream-replicate wedged (silent, or huge weewx.sdb-wal). Cure = full replica reset: stop litestream-replicate, move /var/lib/weewx/.weewx.sdb-litestream aside on the Zero + the /srv/weather-replica contents on .87, start it (fresh snapshot)." \
      "$prio" "warning,partly_sunny"
    echo "$now" > "$STATE"
  fi
  echo "weewx-freshness: STALE age=$${age}s"
else
  if [ -f "$STATE" ]; then
    rm -f "$STATE"
    notify "weather site recovered" "weewx replica fresh again (newest record $(human "$age") old)." default "white_check_mark,partly_sunny"
  fi
  echo "weewx-freshness: ok age=$${age}s"
fi
EOF
chmod 755 /usr/local/sbin/weewx-freshness.sh

cat > /etc/systemd/system/weewx-freshness.service <<'EOF'
[Unit]
Description=weewx replica freshness check (alerts via ntfy when stale)

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/weewx-freshness.sh
EOF
cat > /etc/systemd/system/weewx-freshness.timer <<'EOF'
[Unit]
Description=weewx replica freshness check every 10 min

[Timer]
OnBootSec=5min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
EOF
if [ ! -f /etc/weather-compute/freshness.env ]; then
  install -d /etc/weather-compute
  printf '# keep-if-absent: weewx-freshness overrides (bash-sourced)\n# NTFY_URL=https://ntfy.bobgardner.org\n# CRIT_TOPIC=sdr-critical\n# NTFY_TOPIC=weather-cape\n# FRESH_MAX_AGE_SEC=1800\n' \
    > /etc/weather-compute/freshness.env
fi
systemctl daemon-reload
systemctl enable weewx-freshness.timer >/dev/null 2>&1 || true
systemctl restart weewx-freshness.timer || true
echo "    weewx-freshness watchdog installed (10 min timer -> ntfy sdr-critical + weather-cape)"

echo "==> weather-compute prepped. CUTOVER (manual/coordinated): migrate /etc/weewx"
echo "    (conf + skins + bin/user) from the Zero IF not already staged, authorise the"
echo "    Zero's id_litestream key (command=\"internal-sftp -d ${replica_path}\",restrict,from=\"192.168.6.32\")"
echo "    for root@$(hostname -I | awk '{print $1}'), then flip weather_cutover=true"
