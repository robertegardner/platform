#!/usr/bin/env bash
# adsb-feeder provisioner — rack LXC (unprivileged, nesting=true). Runs the
# sdr-enthusiasts ultrafeeder via Docker as the single ADS-B hub: ingests p24's
# decoded Beast (1090) + UAT (978), aggregates, serves tar1090, and fans out to
# FlightAware/FR24/ADSBx + MLAT. No USB — network ingest only.
#
# Re-run safe. The secrets + receiver location live in a KEEP-IF-ABSENT env file
# (/etc/adsb-feeder/feeders.env) that is never committed. NB: remote-exec runs
# WITHOUT `set -e`.
set -uo pipefail

P24="${p24_host}"
echo "==> adsb-feeder provisioning on $(hostname) — ultrafeeder hub, ingest p24=$${P24}"

# --- 1) Docker (+ compose plugin) -------------------------------------------
# Install via apt (the Ubuntu LXC template ships no curl, so get.docker.com is
# out). docker.io + docker-compose-v2 give dockerd + the `docker compose` plugin,
# and run fine in this unprivileged LXC (overlayfs + cgroup v2, nesting on).
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  echo "    docker + compose present"
else
  echo "    installing docker.io + docker-compose-v2 (apt)"
  apt-get update -qq
  apt-get install -y docker.io docker-compose-v2 >/dev/null 2>&1 || echo "    WARN: docker install failed"
  systemctl enable docker >/dev/null 2>&1 || true
  systemctl start docker || true
fi

# nftables.service must stay DISABLED on this Docker host (2026-07-02): a
# package-upgrade restart of it runs the stock /etc/nftables.conf whose
# `flush ruleset` wipes Docker's NAT chains — every container silently loses
# egress AND LAN while staying "healthy" (killed FA/ADSBx/MLAT for ~5 h). The
# stock config is an empty accept-all skeleton, so nothing is lost. NEVER
# `systemctl stop`/`disable --now` it while active — its ExecStop ALSO runs
# `nft flush ruleset`. (If it ever bites anyway: `systemctl restart docker`
# rebuilds the rules.)
if [ "$(systemctl is-enabled nftables 2>/dev/null)" = "enabled" ]; then
  systemctl disable nftables >/dev/null 2>&1 || true
  echo "    nftables.service disabled (docker-NAT flush guard)"
fi

# --- 2) Layout --------------------------------------------------------------
install -d -m 0755 /opt/adsb-feeder /opt/adsb-feeder/globe_history /opt/adsb-feeder/collectd /etc/adsb-feeder

# --- 3) Compose file (provisioner-managed; always refreshed) -----------------
cp /tmp/docker-compose.yml /opt/adsb-feeder/docker-compose.yml

# --- 4) feeders.env — KEEP-IF-ABSENT (secrets + receiver; NEVER committed) ---
# The receiver location (p24 antenna) drives MLAT for every aggregator. On first
# provision we write a TEMPLATE with __PLACEHOLDER__ tokens; the operator fills
# the real secrets (FA feeder-id, FR24 key, ADSBx UUID) once, and re-applies
# never clobber it.
if [ -f /etc/adsb-feeder/feeders.env ]; then
  echo "    /etc/adsb-feeder/feeders.env present — keeping operator secrets"
else
  cat > /etc/adsb-feeder/feeders.env <<EOF
# adsb-feeder secrets + receiver — managed by hand (NEVER committed to git).
# Fill the __PLACEHOLDER__ values once, then: cd /opt/adsb-feeder && docker compose up -d --force-recreate
#
# Receiver location (p24 antenna) — drives MLAT for every aggregator:
READSB_LAT=__LAT__
READSB_LON=__LON__
READSB_ALT=__ALT__
# Global UUID — REQUIRED for ultrafeeder's mlat-client (it checks a global UUID/
# MLAT_USER at startup and disables MLAT before reading the per-line uuid=).
UUID=__ADSBX_UUID__
#
# ultrafeeder: sdr-fleet profiles PUSH into the input listeners (Beast :30004,
# raw UAT :30978 via READSB_EXTRA_ARGS) — since the 2026-07-12 ADS-B fleet
# cutover the aggregator no longer pulls from a hard-coded dongle host; a dongle
# move needs no change here. Outbound: ADSB-Exchange (native).
ULTRAFEEDER_CONFIG=adsb,feed1.adsbexchange.com,30004,beast_reduce_plus_out,uuid=__ADSBX_UUID__;mlat,feed.adsbexchange.com,31090,uuid=__ADSBX_UUID__
READSB_NET_CONNECTOR_DELAY=15
READSB_EXTRA_ARGS=--net-uat-in-port=30978
#
# --- FlightAware (piaware sidecar) ---
FEEDER_ID=__FEEDER_ID__
# faup978 (UAT -> FA) reads raw UAT DIRECT from the dongle host — ultrafeeder
# does not re-serve raw UAT. Same dongle-location caveat as UATHOST below:
# update BOTH if the ADSB978 dongle migrates. (Port defaults to 30978.)
UAT_RECEIVER_HOST=${p24_host}
#
# --- FlightRadar24 (fr24 sidecar) — dual keys: 1090 + UAT direct from the
# dongle host. NOTE: fr24 needs raw UAT and ultrafeeder does not re-serve it,
# so UATHOST names the host carrying ADSB978 (same caveat as UAT_RECEIVER_HOST
# above; update both if that dongle migrates). The var MUST be FR24KEY_UAT —
# the image's fr24uat-feed gates on exactly that name (the earlier
# FR24_SHARING_KEY_UAT was never read, so UAT silently never fed). ---
FR24KEY=__FR24_KEY__
FR24KEY_UAT=__FR24_KEY_UAT__
UATHOST=${p24_host}
UATPORT=30978
#
# --- shipfeeder (AIS multi-service fan-out) — blank slot = that feed is OFF.
# For the *_UDP_PORT services the service-assigned port number IS the station
# credential (register the station on each site to get it). Priority: the big
# three (MarineTraffic / VesselFinder / AISHub). aiscatcher.org sharing stays
# on scanner-compute (.83) — AISCATCHER_EXTRA_OPTIONS=-X off is REQUIRED to
# prevent double-feed (AIS-catcher defaults sharing ON, and the image's
# AISCATCHER_SHAREDATA=false is a no-op that never emits -X off).
STATION_NAME=RG-KCGI-AIS
FEEDER_LAT=__LAT__
FEEDER_LONG=__LON__
AISCATCHER_EXTRA_OPTIONS=-X off
MARINETRAFFIC_UDP_PORT=
VESSELFINDER_UDP_PORT=
AISHUB_UDP_PORT=
MYSHIPTRACKING_UDP_PORT=
SHIPXPLORER_SHARING_KEY=
SHIPXPLORER_SERIAL_NUMBER=
# ShipXplorer alternative to key/serial (AirNav refuses container keygen —
# apply at shipxplorer.com/addcoverage instead): bare port = hub.shipxplorer.com.
# Set EITHER this OR key+serial, never both (duplicate feed).
SHIPXPLORER_UDP_PORT=
APRSFI_FEEDER_KEY=
APRSFI_STATION_ID=
SHIPFINDER_SHAREDATA=
VESSELTRACKER_UDP_PORT=
SHIPPINGEXPLORER_UDP_PORT=
AISFRIENDS_UDP_PORT=
BOATBEACON_SHAREDATA=
HPRADAR_UDP_PORT=
RADARVIRTUEL_FEEDER_KEY=
RADARVIRTUEL_STATION_ID=
SDRMAP_STATION_ID=
SDRMAP_PASSWORD=
AIRFRAMES_STATION_ID=
EOF
  chmod 0600 /etc/adsb-feeder/feeders.env
  echo "    wrote feeders.env TEMPLATE — FILL THE SECRETS before the stack will feed"
fi

# --- 5) Bring the stack up ---------------------------------------------------
cd /opt/adsb-feeder
docker compose pull >/dev/null 2>&1 || echo "    WARN: docker compose pull failed (offline?)"
docker compose up -d || echo "    WARN: docker compose up failed"

# --- 6) Ingest port firewall (DOCKER-USER chain; keep nftables.service OFF) --
echo "==> adsb-ingest-guard (DOCKER-USER chain)"
cat > /usr/local/sbin/adsb-ingest-guard.sh <<'EOF'
#!/usr/bin/env bash
# platform-managed (adsb-feeder): restrict raw ingest ports and diagnostic web
# UI to Server VLAN + Tailnet via Docker's DOCKER-USER chain. Never flushes
# nftables or Docker NAT chains.
set -euo pipefail
iptables -N DOCKER-USER 2>/dev/null || true
iptables -F DOCKER-USER
iptables -A DOCKER-USER -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
iptables -A DOCKER-USER -i docker0 -j RETURN
iptables -A DOCKER-USER -i br-+ -j RETURN

for spec in tcp:30004 tcp:30978 udp:5550 udp:5555 udp:10110; do
  proto="$${spec%%:*}"
  port="$${spec##*:}"
  iptables -A DOCKER-USER -p "$proto" --dport "$port" -s 192.168.6.0/24 -j RETURN
  iptables -A DOCKER-USER -p "$proto" --dport "$port" -s 100.64.0.0/10 -j RETURN
  iptables -A DOCKER-USER -p "$proto" --dport "$port" -j DROP
done

# shipfeeder diagnostic UI (8101:80 is DNAT'd to container :80 before DOCKER-USER)
iptables -A DOCKER-USER -p tcp -m conntrack --ctorigdstport 8101 -s 192.168.6.0/24 -j RETURN
iptables -A DOCKER-USER -p tcp -m conntrack --ctorigdstport 8101 -s 100.64.0.0/10 -j RETURN
iptables -A DOCKER-USER -p tcp -m conntrack --ctorigdstport 8101 -j DROP

iptables -A DOCKER-USER -j RETURN
EOF
chmod 0755 /usr/local/sbin/adsb-ingest-guard.sh

cat > /etc/systemd/system/adsb-ingest-guard.service <<'EOF'
[Unit]
Description=Restrict ADS-B/ACARS/AIS ingest ports via DOCKER-USER chain
After=docker.service
Wants=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/adsb-ingest-guard.sh

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable adsb-ingest-guard.service >/dev/null 2>&1 || true
systemctl restart adsb-ingest-guard.service || echo "    WARN: adsb-ingest-guard failed"

echo "    ultrafeeder: $(docker inspect -f '{{.State.Status}}' ultrafeeder 2>/dev/null || echo absent)"
echo "==> adsb-feeder done. Map: http://$(hostname -I | awk '{print $1}'):${tar1090_port}/ (after secrets are filled + recreated)"
