#!/usr/bin/env bash
# pi-goes provisioner — goes.srvr, bare metal (Pi 5).
#
# GOES-19 HRIT reception + LIVE SatDump decode. Unlike the other tier-1 Pis this
# one decodes (GOES is geostationary/continuous — there is no pass to capture and
# decode offline), so SatDump's `live goes_hrit` runs here and the rack only
# rsync-pulls the small image products.
#
# Re-run safe / install-if-absent. The canonical goes.service is KEEP-IF-ABSENT:
# the gain/frequency are hand-tuned for the dish + Sawbird GOES LNA, so a re-apply
# must never clobber a working command. NB: remote-exec runs WITHOUT `set -e`.
set -uo pipefail

OUTPUT_DIR="${output_dir}"
PRUNE_HOURS="${prune_hours}"
RUN_USER="${ssh_user}"

echo "==> pi-goes provisioning on $(hostname) — GOES-19 HRIT live decode, output=$${OUTPUT_DIR}"

# --- 1) Blacklist the kernel DVB driver -------------------------------------
# Keep the kernel's dvb_usb_rtl28xxu off the Nooelec SmArTee so librtlsdr/SatDump
# can claim it. Single-dongle host, so this is unambiguous and safe.
BL=/etc/modprobe.d/blacklist-rtlsdr-dvb.conf
if [ ! -f "$BL" ]; then
  cat > "$BL" <<'EOF'
# platform-managed (pi-goes): keep the RTL-SDR off the DVB-T kernel driver so
# librtlsdr/SatDump can claim it for the GOES downlink.
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2832_sdr
blacklist rtl2830
EOF
  echo "    wrote $BL"
  for m in rtl2832_sdr dvb_usb_rtl28xxu rtl2832 rtl2830; do modprobe -r "$m" 2>/dev/null || true; done
else
  echo "    $BL present"
fi

# --- 2) SatDump present (do NOT build — it's a long source build) -----------
if command -v satdump >/dev/null 2>&1; then
  echo "    satdump present: $(command -v satdump)"
else
  echo "    WARN: satdump not found — install it manually; goes.service will fail until then"
fi

# --- 3) Reconcile to ONE canonical SatDump unit -----------------------------
# An abandoned earlier attempt (satdump-geos.service: writes goes_data, --offline,
# gain 45) lingers disabled. Remove it so there's a single source of truth.
if systemctl list-unit-files satdump-geos.service >/dev/null 2>&1; then
  systemctl stop satdump-geos.service 2>/dev/null || true
  systemctl disable satdump-geos.service 2>/dev/null || true
  rm -f /etc/systemd/system/satdump-geos.service
  echo "    removed leftover satdump-geos.service"
fi

# --- 3a) Serial-pin wrapper -------------------------------------------------
# goes.service must bind the GOES SMArTee (not a second RTL like the Meteor
# Nooelec). On SatDump v1.2.2 (the goes.srvr build) the rtlsdr source_id IS the
# device SERIAL (`satdump sdr_probe` shows id = serial), passed SPACE-separated
# ("--opt value"; the equals syntax belongs to the 2.0-alpha rack build and is
# silently IGNORED here — satdump then grabs its default device, which crash-
# looped -6 against the busy Meteor dongle for 5 h on 2026-07-12). Presence is
# guarded via passive sysfs — never rtl_test, which OPENS a device to enumerate
# and disturbs/races live decodes.
install -d /etc/goes
cat > /etc/goes/pin.env <<EOF
GOES_SERIAL=${goes_serial}
EOF
cat > /usr/local/sbin/goes-satdump.sh <<'EOF'
#!/bin/bash
# platform-managed (pi-goes): pin SatDump to the GOES SMArTee by serial.
set -u
. /etc/goes/pin.env 2>/dev/null || true
: "$${GOES_SERIAL:?GOES_SERIAL unset}"
# Passive presence guard — sysfs only, NEVER open a device to enumerate.
if ! grep -qx "$${GOES_SERIAL}" /sys/bus/usb/devices/*/serial 2>/dev/null; then
  echo "goes-satdump: no RTL with serial $${GOES_SERIAL} — refusing to start (would risk grabbing the Meteor Nooelec)" >&2
  exit 1
fi
echo "goes-satdump: pinning to serial $${GOES_SERIAL}"
# v1.2.2 CLI: SPACE-separated "--opt value", source_id = device serial.
exec /usr/bin/satdump "$@" --source_id "$${GOES_SERIAL}"
EOF
chmod +x /usr/local/sbin/goes-satdump.sh
echo "    wrote /usr/local/sbin/goes-satdump.sh (serial-pin, GOES_SERIAL=${goes_serial})"

# goes.service: KEEP-IF-ABSENT. The live command's gain/frequency are hand-tuned
# for this dish + Sawbird GOES LNA; never overwrite a working unit. The default
# written below (only on a fresh Pi) mirrors the validated live command. If a
# fresh write ever decodes 0 CADU / NOSYNC, the Sawbird LNA likely needs the
# SmArTee bias-tee powered (add a `bias=1`/external power) — same failure mode as
# an unpowered LNA elsewhere in the platform.
GS=/etc/systemd/system/goes.service
%{ if output_tmpfs_mb > 0 ~}
echo "==> tmpfs output mount at $${OUTPUT_DIR} (${output_tmpfs_mb} MiB, reduces SD wear)"
install -d -m 0755 -o "$${RUN_USER}" -g "$${RUN_USER}" "$${OUTPUT_DIR}"
FSTAB_LINE="tmpfs ${output_dir} tmpfs defaults,noatime,mode=0755,uid=${ssh_user},gid=${ssh_user},size=${output_tmpfs_mb}m 0 0 # platform-managed pi-goes tmpfs"
if grep -F '# platform-managed pi-goes tmpfs' /etc/fstab >/dev/null 2>&1; then
  sed -i "s|.*# platform-managed pi-goes tmpfs.*|$FSTAB_LINE|" /etc/fstab
else
  printf '%s\n' "$FSTAB_LINE" >> /etc/fstab
fi
if [ "$(stat -f -c %T "$${OUTPUT_DIR}" 2>/dev/null || true)" != "tmpfs" ]; then
  systemctl stop goes.service 2>/dev/null || true
  mount "$${OUTPUT_DIR}" || echo "    WARN: tmpfs mount failed"
fi
%{ endif ~}
if [ -f "$GS" ]; then
  echo "    $GS present — keeping the hand-tuned unit"
  # Idempotent pin: route the existing hand-tuned ExecStart through the wrapper
  # (which appends --source_id). Only touches the binary path; freq/gain/rate
  # are preserved. Marker = the wrapper path already being present.
  if grep 'ExecStart=/usr/bin/satdump ' "$GS" >/dev/null 2>&1; then
    sed -i 's#ExecStart=/usr/bin/satdump #ExecStart=/usr/local/sbin/goes-satdump.sh #' "$GS"
    systemctl daemon-reload
    echo "    patched goes.service ExecStart -> serial-pin wrapper"
  else
    echo "    goes.service ExecStart already pinned (or custom) — left as-is"
  fi
else
  cat > "$GS" <<EOF
[Unit]
Description=SatDump GOES-19 HRIT live decode
Documentation=https://github.com/robertegardner/platform
After=network-online.target
Wants=network-online.target

[Service]
User=$${RUN_USER}
ExecStartPre=/bin/mkdir -p ${output_dir}
ExecStart=/usr/local/sbin/goes-satdump.sh live goes_hrit ${output_dir} --source rtlsdr \
  --samplerate ${samplerate} --frequency ${frequency_hz} --gain ${gain} \
  --http_server 0.0.0.0:8080
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
  echo "    wrote default $GS (fresh install, serial-pinned)"
fi
systemctl daemon-reload
systemctl enable goes.service >/dev/null 2>&1 || true
systemctl restart goes.service || echo "    WARN: goes.service did not start (SDR detached?)"
echo "    goes.service: $(systemctl is-active goes.service 2>/dev/null)"

# --- 4) Local prune timer ---------------------------------------------------
# The SD card is small AND shared with wxsat captures (~478MB/pass), so synced
# products age out FAST: goes-pull (the rack LXC, every ~60s) touches
# .last-pull-ok after each successful rsync, and anything that existed before
# that confirmed pull is prunable after PRUNE_SYNCED_HOURS. No stamp / stale
# stamp = fall back to PRUNE_HOURS so a rack outage can't lose unarchived
# products — capped there because keeping the Pi's own decode alive (disk
# space) beats archive completeness past that point.
cat > /usr/local/sbin/goes-prune.sh <<EOF
#!/usr/bin/env bash
# platform-managed (pi-goes): drop goes_output the rack has confirmed pulling.
set -uo pipefail
OUT="${output_dir}"
STAMP="\$OUT/.last-pull-ok"
SYNCED_MIN=\$(( ${prune_synced_hours} * 60 ))
FALLBACK_MIN=\$(( ${prune_hours} * 60 ))
CUTOFF=\$FALLBACK_MIN
if [ -f "\$STAMP" ]; then
  # Prune only what already existed at the last confirmed pull (15 min margin
  # covers a file landing mid-rsync-scan), never younger than the synced window.
  stamp_age_min=\$(( ( \$(date +%s) - \$(stat -c %Y "\$STAMP") ) / 60 ))
  CUTOFF=\$(( stamp_age_min + 15 ))
  [ "\$CUTOFF" -lt "\$SYNCED_MIN" ] && CUTOFF=\$SYNCED_MIN
  [ "\$CUTOFF" -gt "\$FALLBACK_MIN" ] && CUTOFF=\$FALLBACK_MIN
fi
# Timestamped capture dirs: IMAGES/<sat>/<sector>/<YYYY-MM-DD_HH-MM-SS>/
[ -d "\$OUT/IMAGES" ] && find "\$OUT/IMAGES" -mindepth 3 -maxdepth 3 -type d -mmin +\$CUTOFF -exec rm -rf {} + 2>/dev/null
# EMWIN / L2 are rack-pulled too — same confirmed-sync window.
for sub in EMWIN L2; do
  [ -d "\$OUT/\$sub" ] && find "\$OUT/\$sub" -type f -mmin +\$CUTOFF -delete 2>/dev/null
done
# Admin Messages are excluded from the rack pull (never archived) — long window.
[ -d "\$OUT/Admin Messages" ] && find "\$OUT/Admin Messages" -type f -mmin +\$FALLBACK_MIN -delete 2>/dev/null
exit 0
EOF
chmod +x /usr/local/sbin/goes-prune.sh

cat > /etc/systemd/system/goes-prune.service <<'EOF'
[Unit]
Description=Prune old GOES products from the Pi's SD card
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/goes-prune.sh
EOF

cat > /etc/systemd/system/goes-prune.timer <<'EOF'
[Unit]
Description=Run goes-prune periodically
[Timer]
OnBootSec=10min
OnUnitActiveSec=30min
AccuracySec=1min
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable goes-prune.timer >/dev/null 2>&1 || true
systemctl restart goes-prune.timer || true
echo "    goes-prune.timer: $(systemctl is-active goes-prune.timer 2>/dev/null) (synced ${prune_synced_hours}h / fallback ${prune_hours}h)"

# --- 5) Dish-aiming tool (goes-aim) -----------------------------------------
# Serves the look angles (az/el to the GOES bird from the station) + a live
# peaking meter off SatDump's HTTP API, on :8091. Provisioner-managed.
install -d -m 0755 /opt/goes-aim
cp /tmp/goes_aim.py /opt/goes-aim/goes_aim.py
chmod 0755 /opt/goes-aim/goes_aim.py
cat > /etc/systemd/system/goes-aim.service <<'EOF'
[Unit]
Description=GOES dish-aiming tool (look angles + live SatDump peaking)
After=network-online.target
[Service]
Environment=GOES_AIM_RTL_SERIAL=${goes_serial}
ExecStart=/usr/bin/python3 /opt/goes-aim/goes_aim.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable goes-aim >/dev/null 2>&1 || true
systemctl restart goes-aim || echo "    WARN: goes-aim did not start"
echo "    goes-aim: $(systemctl is-active goes-aim 2>/dev/null) on :8091"

# --- 6) goes-watch watchdog (self-heal a SILENT stall + ALERT when stuck) ----
# goes_watch.sh (module file, embedded verbatim): no new product in
# ${watch_stale_min} min with goes.service active -> restart it (grace
# ${watch_grace_min} min after a start). Newest product older than
# ${watch_alert_min} min with the unit active/activating/failed (a crash loop is
# "activating" — that blind spot cost ~14.5 h dark 2026-09-28/29) -> push ntfy
# sdr-critical (self-hosted ntfy.bobgardner.org), reminders every 6 h (urgent
# after 24 h), recovery push. A crash loop on "Could not find a handler for
# source type : rtlsdr" with the pinned dongle still on the bus gets one
# `usbreset` of that device per 30 min first (2026-12-17: it ended a 36 h
# outage). Overrides: /etc/goes-watch.env (keep-if-absent,
# bash-sourced — QUOTE values).
command -v usbreset >/dev/null 2>&1 || apt-get install -y -qq usbutils >/dev/null
cat > /usr/local/sbin/goes-watch.sh <<'GOESWATCHEOF'
${goes_watch_sh}
GOESWATCHEOF
chmod +x /usr/local/sbin/goes-watch.sh

if [ ! -f /etc/goes-watch.env ]; then
  cat > /etc/goes-watch.env <<'EOF'
# goes-watch overrides (bash-sourced — QUOTE every value). Defaults shown.
# GOES_WATCH_ALERT_MIN="30"          # no product this long -> push sdr-critical
# GOES_WATCH_REMIND_MIN="360"        # between reminders
# GOES_WATCH_URGENT_MIN="1440"       # dark this long -> reminders go urgent
# GOES_WATCH_NTFY_URL="https://ntfy.bobgardner.org"   # self-hosted — NEVER ntfy.sh
# GOES_WATCH_CRIT_TOPIC="sdr-critical"                # empty = journal-only
# GOES_WATCH_USB_RESET="1"           # 0 = never usbreset an unopenable dongle
# GOES_WATCH_RESET_COOLDOWN_MIN="30" # between USB resets
EOF
fi

cat > /etc/systemd/system/goes-watch.service <<'EOF'
[Unit]
Description=Watchdog — restart SatDump on a silent stall, alert when GOES stays dark
After=goes.service
[Service]
Type=oneshot
Environment=GOES_WATCH_OUT=${output_dir}
Environment=GOES_WATCH_STALE_MIN=${watch_stale_min}
Environment=GOES_WATCH_GRACE_MIN=${watch_grace_min}
Environment=GOES_WATCH_ALERT_MIN=${watch_alert_min}
ExecStart=/usr/local/sbin/goes-watch.sh
EOF

cat > /etc/systemd/system/goes-watch.timer <<'EOF'
[Unit]
Description=Run goes-watch periodically
[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
AccuracySec=30s
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable goes-watch.timer >/dev/null 2>&1 || true
systemctl restart goes-watch.timer || true
echo "    goes-watch.timer: $(systemctl is-active goes-watch.timer 2>/dev/null) (stale ${watch_stale_min}m, grace ${watch_grace_min}m, alert ${watch_alert_min}m)"

# --- 7) AIS decode (interim 2026-07: AIS001 relocated outdoors onto this Pi) -
%{ if ais_present ~}
# The AIS RTL v4 (serial ${ais_serial}) was moved to goes.srvr as a stop-gap
# until the attic 5120-split seat (rtl-v4-ais-attic) is built. This Pi's uplink
# is a jittery wireless bridge, so we DECODE here (AIS-catcher) and forward tiny
# NMEA to the rack rather than stream ~25 Mbps of raw IQ (mirrors GOES: decode
# local, ship small). Serial-pinned + HARD-FAIL, same guard as goes.service /
# wxsat-rtltcp — it never grabs the GOES SMArTee or the Meteor Nooelec.
if ! command -v AIS-catcher >/dev/null 2>&1; then
  echo "    WARN: AIS-catcher not installed — build it (source); ais-catcher.service will fail until then"
fi
install -d -m 0755 /etc/ais
if [ -f /etc/ais/ais.env ]; then
  echo "    /etc/ais/ais.env exists - keeping it"
else
  cat > /etc/ais/ais.env <<EOF
# AIS-catcher on goes.srvr: decode AIS001 locally, forward NMEA to the rack.
# Gain defaults to AIS-catcher's RTL AGC (good for AIS). NMEA dest = the
# scanner-compute box, which aggregates + feeds the community + serves the map.
AIS_SERIAL=${ais_serial}
AIS_RATE=${ais_rate}
AIS_WEB_PORT=${ais_web_port}
AIS_NMEA_HOST=${ais_nmea_host}
AIS_NMEA_PORT=${ais_nmea_port}
EOF
  echo "    wrote /etc/ais/ais.env"
fi

cat > /usr/local/sbin/ais-catcher.sh <<'EOF'
#!/usr/bin/env bash
# platform-managed (pi-goes): serial-pin AIS-catcher to the AIS V4 and HARD-FAIL
# if it isn't enumerated — never fall back to another RTL (GOES / Meteor).
set -u
. /etc/ais/ais.env
# Passive presence guard — sysfs only (rtl_test opens a device to enumerate).
if ! grep -qx "$${AIS_SERIAL}" /sys/bus/usb/devices/*/serial 2>/dev/null; then
  echo "ais-catcher: no RTL with serial $${AIS_SERIAL} — refusing (would risk GOES/Meteor)" >&2
  exit 1
fi
# -X off: the community feed (aiscatcher.org) belongs to the RACK station (.83),
# which holds the sharing key + station coords — the Pi only decodes + forwards.
exec /usr/local/bin/AIS-catcher -d $${AIS_SERIAL} -s $${AIS_RATE} \
  -u $${AIS_NMEA_HOST} $${AIS_NMEA_PORT} -N $${AIS_WEB_PORT} -X off
EOF
chmod +x /usr/local/sbin/ais-catcher.sh

cat > /etc/systemd/system/ais-catcher.service <<'EOF'
[Unit]
Description=AIS-catcher (AIS001 outdoor @ goes.srvr) — local decode, NMEA -> rack
Documentation=https://github.com/robertegardner/platform
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/sbin/ais-catcher.sh
Restart=always
RestartSec=10
StartLimitIntervalSec=0
Nice=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable ais-catcher.service >/dev/null 2>&1 || true
systemctl restart ais-catcher.service || true
echo "    ais-catcher: $(systemctl is-active ais-catcher.service) (serial ${ais_serial} -> NMEA ${ais_nmea_host}:${ais_nmea_port})"
%{ else ~}
echo "    AIS not homed on goes.srvr (rtl-v4-ais-goes present:false) — no AIS unit laid down"
%{ endif ~}

echo "==> goes-pull gate (forced command for the rack's pull key)"
# The goes-archive LXC's id_goes key needs exactly two things here: a READ-ONLY
# rsync of the products and a touch of the .last-pull-ok stamp. Pin the key to
# this gate in authorized_keys (see the goes-archive provisioner's printed
# line) so the key is not a general login as a sudo-capable user. Always
# rewritten (platform-owned code, no tunables).
cat > /usr/local/sbin/goes-pull-gate.sh <<'EOF'
#!/usr/bin/env bash
# platform-managed (pi-goes): the ONLY commands the goes-archive pull key may run.
set -uo pipefail
OUT="${output_dir}"
CMD="$${SSH_ORIGINAL_COMMAND:-}"
# A read-only rsync SENDER of exactly $OUT/: only short option clusters and
# --timeout are allowed, so nothing in the validated string needs a shell.
# (Not rrsync: it treats goes-pull.sh's absolute path as root-relative unless a
# newer -absolute flag exists, and the Pis' rsync versions differ.)
RSYNC_RE="^rsync --server --sender( -[A-Za-z0-9.,]+| --timeout=[0-9]+)* \. $OUT/\$"
if [ "$CMD" = "touch '$OUT/.last-pull-ok'" ]; then
  exec touch "$OUT/.last-pull-ok"
elif [[ "$CMD" =~ $RSYNC_RE ]]; then
  read -r -a argv <<< "$CMD"
  exec "$${argv[@]}"
fi
echo "goes-pull-gate: refused" >&2
logger -t goes-pull-gate -p auth.warning "refused: $${CMD:-<interactive>}" 2>/dev/null || true
exit 1
EOF
chmod 0755 /usr/local/sbin/goes-pull-gate.sh

echo "==> volatile journald (reduce SD card wear)"
install -d -m 0755 /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/10-volatile.conf <<'EOF'
# platform-managed: keep high-volume SDR/SatDump logs in RAM, off the microSD.
[Journal]
Storage=volatile
RuntimeMaxUse=64M
EOF
systemctl restart systemd-journald || true

echo "==> pi-goes done."
