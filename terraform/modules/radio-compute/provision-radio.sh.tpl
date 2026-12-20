#!/usr/bin/env bash
# Rendered by Terraform (templatefile), executed as root in the radio-compute
# LXC. RE-RUN SAFE: source builds guarded build-if-absent; registry-rendered
# envs ALWAYS rewritten. Toolchain only — the radio repo (v2) deploys app code
# via its own deploy.sh (two-cadence rule). NOTHING is enabled or started:
# the dx-R2 belongs to the live radio on the Pi until the radio cutover.
#
# No vendor SDR drivers here — samples arrive over SoapyRemote from the Pi.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# put_managed <path>: stdin -> <path>, converging the box on the repo. Platform
# CODE is always rewritten (no keep-if-absent): a hand edit on the box is drift,
# and the previous copy is kept as <path>.prev for one-step rollback. Tunables
# belong in the keep-if-absent *.env files, never in these scripts.
put_managed() {
  local dst="$1" tmp
  tmp="$(mktemp "$dst.XXXXXX")"
  cat > "$tmp"
  if [ -f "$dst" ] && cmp -s "$tmp" "$dst"; then
    rm -f "$tmp"
    echo "    $dst unchanged"
    return 0
  fi
  if [ -f "$dst" ]; then
    cp -p "$dst" "$dst.prev"
    chown --reference="$dst" "$tmp"
    chmod --reference="$dst" "$tmp"
    echo "    $dst UPDATED (previous copy: $dst.prev)"
  else
    chmod 0644 "$tmp"
    echo "    $dst written"
  fi
  mv -f "$tmp" "$dst"
}

echo "==> base packages"
apt-get update -qq
apt-get install -y -qq \
  soapysdr-tools soapysdr-module-remote python3-soapysdr libsoapysdr-dev \
  ffmpeg sox python3-venv python3-numpy python3-scipy python3-flask python3-gunicorn python3-requests \
  git cmake build-essential pkg-config curl \
  autoconf automake libtool meson ninja-build \
  libusb-1.0-0-dev libudev-dev librtlsdr-dev \
  libfftw3-dev libsamplerate0-dev libsndfile1-dev libao-dev \
  libpng-dev libtiff-dev libjemalloc-dev libcurl4-openssl-dev \
  zlib1g-dev libzstd-dev libvolk-dev nlohmann-json3-dev libnng-dev libsqlite3-dev \
  libliquid-dev

echo "==> csdr (build-if-absent)"
# Lightweight DSP pipeline tool — one candidate for the FM leg; the radio repo
# decides csdr vs nrsc5 (both staged so that's an app decision, not re-provision).
# jketterl fork: maintained, cmake-based (upstream ha7ilm's Makefile is broken
# on noble — parsevect Error 127, observed 2026-06-10).
# Marker-guarded (not command -v): the 2026-06-10 first run left a PARTIAL
# ha7ilm install at /usr/bin/csdr that a command -v guard would wrongly keep.
if [ -f /usr/local/share/.csdr-platform-built ]; then
  echo "    csdr already built - keeping it"
else
  rm -f /usr/bin/csdr /usr/bin/nmux /usr/lib/libcsdr.so   # stale ha7ilm artifacts
  tmp="$(mktemp -d)"
  git clone --depth 1 https://github.com/jketterl/csdr.git "$tmp/csdr"
  cmake -S "$tmp/csdr" -B "$tmp/csdr/build" -DCMAKE_BUILD_TYPE=Release
  cmake --build "$tmp/csdr/build" -j"$(nproc)"
  cmake --install "$tmp/csdr/build"
  ldconfig
  rm -rf "$tmp"
  mkdir -p /usr/local/share && touch /usr/local/share/.csdr-platform-built
fi

echo "==> nrsc5 (build-if-absent)"
if command -v nrsc5 >/dev/null 2>&1; then
  echo "    nrsc5 already present - keeping it"
else
  tmp="$(mktemp -d)"
  git clone --depth 1 https://github.com/theori-io/nrsc5.git "$tmp/nrsc5"
  # System librtlsdr: the bundled rtlsdr ExternalProject fails to produce its
  # static lib on noble (observed 2026-06-10). faad2 stays bundled — nrsc5
  # carries HDC patches the system libfaad lacks. librtlsdr-dev here is NOT a
  # vendor-driver-on-compute violation: it only satisfies nrsc5's unused USB
  # input path; samples still arrive over the network.
  cmake -S "$tmp/nrsc5" -B "$tmp/nrsc5/build" -DCMAKE_BUILD_TYPE=Release \
    -DUSE_SYSTEM_RTLSDR=ON
  cmake --build "$tmp/nrsc5/build" -j"$(nproc)"
  cmake --install "$tmp/nrsc5/build"
  rm -rf "$tmp"
fi

echo "==> SatDump (build-if-absent — long first build)"
if command -v satdump >/dev/null 2>&1; then
  echo "    satdump already present - keeping it"
else
  rm -rf /opt/satdump-src
  git clone --depth 1 https://github.com/SatDump/SatDump.git /opt/satdump-src
  cmake -S /opt/satdump-src -B /opt/satdump-src/build \
    -DCMAKE_BUILD_TYPE=Release -DBUILD_GUI=OFF
  cmake --build /opt/satdump-src/build -j"$(nproc)"
  cmake --install /opt/satdump-src/build
  ldconfig
fi

echo "==> rx_tools (build-if-absent)"
# rx_fm — kept for the toolchain (rx_power etc.), but NO LONGER the FM stream
# client: it mishandles SoapyRemote's small partial reads and garbles remote FM,
# so stream.sh uses wbfm_stream.py instead (see the wbfm branch below). From
# rxseger/rx_tools.
if command -v rx_fm >/dev/null 2>&1; then
  echo "    rx_fm already present - keeping it"
else
  tmp="$(mktemp -d)"
  git clone --depth 1 https://github.com/rxseger/rx_tools.git "$tmp/rx_tools"
  # Patch verbose_setup_stream to read SoapyRemote stream args from $RX_STREAM_ARGS,
  # so the FM stream can force lossless TCP (remote:prot=tcp). Plain-UDP IQ loss
  # garbles analog FM (each dropped datagram = a click; RDS dies) — the reason the
  # 2026-06-13 V2 cutover was rolled back. Harmless for non-remote drivers (the
  # remote: arg is namespaced + ignored).
  python3 - "$tmp/rx_tools/src/convenience/convenience.c" <<'PYEOF'
import sys
p = sys.argv[1]; s = open(p).read()
m = "SoapySDRKwargs stream_args = {0};"
add = ' const char *rx_sa = getenv("RX_STREAM_ARGS"); if (rx_sa && *rx_sa) { stream_args = SoapySDRKwargs_fromString(rx_sa); }'
assert s.count(m) == 1, ("RX_STREAM_ARGS patch marker count", s.count(m))
open(p, "w").write(s.replace(m, m + add, 1))
PYEOF
  cmake -S "$tmp/rx_tools" -B "$tmp/rx_tools/build" -DCMAKE_BUILD_TYPE=Release
  cmake --build "$tmp/rx_tools/build" -j"$(nproc)"
  cmake --install "$tmp/rx_tools/build"
  rm -rf "$tmp"
fi

echo "==> redsea (build-if-absent)"
# RDS decoder for the FM MPX (windytan/redsea, meson build).
if command -v redsea >/dev/null 2>&1; then
  echo "    redsea already present - keeping it"
else
  tmp="$(mktemp -d)"
  git clone --depth 1 https://github.com/windytan/redsea.git "$tmp/redsea"
  meson setup "$tmp/redsea/build" "$tmp/redsea"
  meson compile -C "$tmp/redsea/build"
  meson install -C "$tmp/redsea/build"
  rm -rf "$tmp"
fi

echo "==> radio user + directories"
id -u radio >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/radio-compute --shell /usr/sbin/nologin radio
mkdir -p /etc/radio-compute /opt/radio-compute /var/lib/radio-compute
chown radio:radio /var/lib/radio-compute

echo "==> registry-rendered source envs (ALWAYS rewritten — registry is the source of truth)"
%{ for id, dev in devices ~}
cat > /etc/radio-compute/source-${id}.env <<'EOF'
# platform-managed (registry-rendered) — DO NOT hand-edit; terraform re-apply rewrites.
# Device '${id}' (${dev.role}) served from ${dev.endpoint}, wire ${dev.wire_format}.
# Source contract: pass remote:driver explicitly; set sane gain at connect
# (server default saturates the dx-R2 ADC at 8 Msps).
SOAPY_ARGS=driver=remote,remote=${dev.endpoint},remote:driver=${dev.remote_driver}
SAMPLE_RATE=${dev.sample_rate}
WIRE_FORMAT=${dev.wire_format}
EOF
echo "    wrote /etc/radio-compute/source-${id}.env"
%{ endfor ~}

echo "==> Icecast publish env (written-if-absent; secret, mode 0600)"
if [ -f /etc/radio-compute/icecast.env ]; then
  echo "    icecast.env exists - keeping it"
else
  cat > /etc/radio-compute/icecast.env <<'EOF'
# Rack Icecast source-client credentials (same password as the Pi's Icecast by
# design — cutovers change only the host). Injected via unit EnvironmentFile;
# root-readable only.
ICECAST_HOST=${icecast_host}
ICECAST_PORT=${icecast_port}
ICECAST_SOURCE_PASSWORD=${icecast_source_password}
FM_MOUNT=/fm.mp3
EOF
  chmod 0600 /etc/radio-compute/icecast.env
fi

echo "==> V1 sdr-streams contract (GUI moved 2026-06-10; replaces the interim fm-stream/fm.env contract)"
# The sdr-tuner Flask UI (app code from the radio repo, deployed separately —
# two-cadence rule) speaks the V1 contract unmodified: it writes
# /etc/sdr-streams/active.env and restarts sdr-fm@active. The rack stream.sh
# implements the wbfm/fm branch only; HD (nrsc5) and AM (am_stream.py) are
# radio-repo v2 work and exit 78 (RestartPreventExitStatus — no flap loop).
mkdir -p /etc/sdr-streams /var/lib/sdr-streams /opt/sdr-tuner
chown -R radio:radio /var/lib/sdr-streams /opt/sdr-tuner
# /etc/sdr-streams must be group-writable by radio: the tuner (User=radio) writes
# ui.json (bitrate, site title) there via a temp-file replace (ui_settings.py).
# Root-owned 0755 here blocks every UI settings save with EACCES on ui.tmp.
chown root:radio /etc/sdr-streams
chmod 0770 /etc/sdr-streams

cat > /etc/tmpfiles.d/sdr-streams.conf <<'EOF'
d /run/sdr-streams 0755 radio radio -
EOF
systemd-tmpfiles --create /etc/tmpfiles.d/sdr-streams.conf

if [ -f /etc/sdr-streams/active.env ]; then
  echo "    active.env exists - keeping it"
else
  cat > /etc/sdr-streams/active.env <<'EOF'
MODE=wbfm
FREQ=99.3M
SAMP=200000
GAIN=30
BITRATE=256k
STEREO=1
ANTENNA="Antenna A"
MOUNT=fm.mp3
ICECAST_PASS=${icecast_source_password}
EOF
  chown radio:radio /etc/sdr-streams/active.env
  chmod 0600 /etc/sdr-streams/active.env
fi

if [ -f /etc/sdr-streams/tuner.env ]; then
  echo "    tuner.env exists - keeping it"
else
  cat > /etc/sdr-streams/tuner.env <<'EOF'
# Used by the sdr-tuner UI to rewrite active.env when you tune a station.
ICECAST_PASS=${icecast_source_password}
TRUSTED_PROXIES=127.0.0.1/32,192.168.40.49/32
# wxsat now runs ON the rack (the Meteor scheduler/captures below), so the tuner
# serves /api/wxsat/* from its own /var/lib/sdr-streams/wxsat — no Pi proxy.
EOF
  chown root:radio /etc/sdr-streams/tuner.env
  chmod 0640 /etc/sdr-streams/tuner.env
fi
grep -q '^TRUSTED_PROXIES=' /etc/sdr-streams/tuner.env || echo 'TRUSTED_PROXIES=127.0.0.1/32,192.168.40.49/32' >> /etc/sdr-streams/tuner.env

# wxsat moved to the rack (2026-06-18 cutover). The tuner must NOT proxy
# /api/wxsat/* to the Pi anymore — comment out any active WXSAT_UPSTREAM left
# from the pre-rack-wxsat setup so radio.rg2.io/wxsat shows THESE captures.
if grep -q '^WXSAT_UPSTREAM=' /etc/sdr-streams/tuner.env; then
  sed -i 's|^WXSAT_UPSTREAM=|#WXSAT_UPSTREAM= (rack serves wxsat locally) |' /etc/sdr-streams/tuner.env
  echo "    tuner.env: disabled WXSAT_UPSTREAM (rack is the wxsat backend)"
fi

put_managed /opt/sdr-tuner/stream.sh <<'EOF'
#!/bin/bash
# RACK variant of the Pi's V1 /opt/sdr-tuner/stream.sh (platform-staged).
# Same active.env contract; FM/wbfm only. Samples come from the remote dx-R2
# (registry-rendered SOAPY_ARGS); audio publishes to the rack Icecast.
set -euo pipefail

# Parse env files safely without executing them as shell code.
load_kv_file() {
  local file="$1" line key val
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="$${line%$'\r'}"
    [[ -z "$line" || "$line" == \#* || "$line" != *=* ]] && continue
    key="$${line%%=*}"
    val="$${line#*=}"
    if [[ $${#val} -ge 2 ]]; then
      if [[ "$val" == \"*\" || "$val" == \'*\' ]]; then
        val="$${val:1:$${#val}-2}"
      fi
    fi
    case "$key" in
      MODE|FREQ|SAMP|GAIN|BITRATE|STEREO|MOUNT|SOURCE|ICECAST_PASS|ICECAST_HOST|SUBCHANNEL|ANTENNA|SOAPY_ARGS|SAMPLE_RATE|WIRE_FORMAT)
        printf -v "$key" '%s' "$val"
        ;;
    esac
  done < "$file"
}

load_kv_file /etc/sdr-streams/active.env
load_kv_file /etc/radio-compute/source-dx-r2.env
export MODE FREQ SAMP GAIN BITRATE STEREO MOUNT SOURCE ICECAST_PASS ICECAST_HOST SUBCHANNEL ANTENNA SOAPY_ARGS SAMPLE_RATE WIRE_FORMAT

# Force the remote dx-R2 IQ stream onto lossless TCP (wbfm_stream.py reads this;
# SoapyRemote's default UDP firehose drops datagrams). The FM client is
# wbfm_stream.py, NOT rx_fm: rx_fm mishandles SoapyRemote's small partial reads,
# breaking FM demod continuity -> garbled FM + dead RDS. That — not the transport
# — was the real cause of the 2026-06-13 V2 rollback (the same TCP IQ demods
# cleanly with rich RDS through a proper SoapySDR client). Same fix pattern
# am_stream.py already uses for AM.
export RX_STREAM_ARGS=remote:prot=tcp

ICECAST_URL="icecast://source:$ICECAST_PASS@${icecast_host}:${icecast_port}/$MOUNT"

: > /run/sdr-streams/now_playing.json

if [[ "$MODE" == "wbfm" || "$MODE" == "fm" ]]; then
  # wbfm_stream.py reads IQ via SoapySDR directly (channel-select 2-stage; reads
  # FREQ/GAIN/ANTENNA from active.env) and emits 250k s16le MPX. The tee feeds
  # redsea (RDS). STEREO=0 (UI mono toggle) -> a clean mono encode that SKIPS
  # stereo_decode entirely (no noisy 38 kHz L-R subcarrier — best for weak/talk).
  # STEREO=1 -> stereo_decode matrix (hardened carrier recovery: EMA amp + crest
  # clamp + ramped honesty gate). --scale 2.0 / --pilot-floor 0.0015 match the MPX
  # scale. BOTH branches end ffmpeg in the same loudnorm=I=-16:TP=-1.5:LRA=11
  # after 75us de-emphasis + 15k LP, so the mono/stereo UI toggle is loudness-
  # matched at -16 LUFS / -1.5 dBTP (loudnorm also evens out per-station level).
  # Why it's needed: post-de-emphasis the audio sits well below 0 dBFS (stereo
  # matrix measured -30.5 LUFS, ~14 dB low) and nothing else supplies make-up
  # gain — the old stereo alimiter=level=false applied none ("quiet stereo" bug),
  # and bare mono had no normalizer at all.
  if [[ "$${STEREO:-1}" == "0" ]]; then
    python3 /opt/sdr-tuner/wbfm_stream.py | \
      tee >(redsea -r 250000 --output json 2>/dev/null | FREQ="$FREQ" /opt/sdr-tuner/rds_watcher.py) | \
      ffmpeg -hide_banner -loglevel warning -f s16le -ar 250000 -ac 1 -i - \
             -af 'aemphasis=mode=reproduction:type=75fm,lowpass=15000,loudnorm=I=-16:TP=-1.5:LRA=11' \
             -ar 48000 -ac 1 \
             -c:a libmp3lame -b:a "$BITRATE" -content_type audio/mpeg \
             -f mp3 "$ICECAST_URL"
  else
    python3 /opt/sdr-tuner/wbfm_stream.py | \
      tee >(redsea -r 250000 --output json 2>/dev/null | FREQ="$FREQ" /opt/sdr-tuner/rds_watcher.py) | \
      python3 /opt/sdr-tuner/stereo_decode.py --in-format s16le --out-format f32le --scale 2.0 --pilot-floor 0.0015 | \
      ffmpeg -hide_banner -loglevel warning -f f32le -ar 250000 -ac 2 -i - \
             -af 'aemphasis=mode=reproduction:type=75fm,lowpass=15000,loudnorm=I=-16:TP=-1.5:LRA=11' \
             -ar 48000 -ac 2 \
             -c:a libmp3lame -b:a "$BITRATE" -content_type audio/mpeg \
             -f mp3 "$ICECAST_URL"
  fi
elif [[ "$MODE" == "am" || "$MODE" == "nfm" ]]; then
  # AM via am_stream.py: reads IQ via SoapySDR (driver=remote, forced onto TCP),
  # narrow 2-stage channel filter + FFT-locked synchronous demod. am_stream picks
  # the device + HW rate from SOURCE in active.env: dx-r2 (2 MHz -> 50k out, ports
  # A/B/C) or hf-plus (the YouLoop on :55002, 768k -> 48k out). Match ffmpeg's
  # input rate to the source. Reads FREQ/GAIN/ANTENNA/SOURCE from active.env. No
  # RDS on AM. ffmpeg trims subsonics, telephone-bands the audio, encodes to mp3.
  AR=50000
  [ "$${SOURCE:-dx-r2}" = "hf-plus" ] && AR=48000
  python3 /opt/sdr-tuner/am_stream.py | \
    ffmpeg -hide_banner -loglevel warning -f s16le -ar "$AR" -ac 1 -i - \
           -af 'highpass=f=50,lowpass=f=4800' \
           -ar 48000 -ac 1 \
           -c:a libmp3lame -b:a "$BITRATE" -content_type audio/mpeg \
           -f mp3 "$ICECAST_URL"
else
  echo "MODE=$MODE not supported on radio-compute yet (HD is radio-repo v2 work)" >&2
  exit 78
fi
EOF
chmod +x /opt/sdr-tuner/stream.sh
chown radio:radio /opt/sdr-tuner/stream.sh

echo "==> sudoers: the tuner UI may control sdr-fm@active"
cat > /etc/sudoers.d/radio-tuner <<'EOF'
radio ALL=(root) NOPASSWD: /usr/bin/systemctl start sdr-fm@active, /usr/bin/systemctl stop sdr-fm@active, /usr/bin/systemctl restart sdr-fm@active, /usr/bin/systemctl start sdr-scan.service, /usr/bin/systemctl stop sdr-scan.service, /usr/bin/systemctl start sdr-am-scan.service, /usr/bin/systemctl stop sdr-am-scan.service, /usr/bin/systemctl start am-compare-a.service, /usr/bin/systemctl stop am-compare-a.service, /usr/bin/systemctl start am-compare-b.service, /usr/bin/systemctl stop am-compare-b.service, /usr/bin/systemctl start fm-watch.timer, /usr/bin/systemctl stop fm-watch.timer
EOF
chmod 0440 /etc/sudoers.d/radio-tuner

echo "==> live A/B comparison units (HF+ vs dx-R2/B -> /am-{a,b}.mp3; app.py /api/abcompare/*)"
put_managed /opt/sdr-tuner/am-compare.sh <<'EOF'
#!/bin/bash
# Live A/B side: AM-demod one station on one device -> /am-$1.mp3 (a=HF+ YouLoop
# 48k, b=dx-R2 Antenna B 50k). app.py /api/abcompare/* writes the per-side env
# (SOURCE/FREQ/GAIN/ANTENNA) read via AM_ACTIVE_ENV; ICECAST_PASS from active.env.
set -euo pipefail
SIDE="$1"
[[ "$SIDE" == "a" || "$SIDE" == "b" ]] || exit 2
ENVF="/etc/sdr-streams/am-compare-$SIDE.env"
ICECAST_PASS=""
while IFS= read -r line || [[ -n "$line" ]]; do
  line="$${line%$'\r'}"
  if [[ "$line" == ICECAST_PASS=* ]]; then
    ICECAST_PASS="$${line#ICECAST_PASS=}"
    ICECAST_PASS="$${ICECAST_PASS#\"}"
    ICECAST_PASS="$${ICECAST_PASS%\"}"
    ICECAST_PASS="$${ICECAST_PASS#\'}"
    ICECAST_PASS="$${ICECAST_PASS%\'}"
  fi
done < /etc/sdr-streams/active.env
SRC=""
while IFS= read -r line || [[ -n "$line" ]]; do
  line="$${line%$'\r'}"
  if [[ "$line" == SOURCE=* ]]; then
    SRC="$${line#SOURCE=}"
    SRC="$${SRC#\"}"
    SRC="$${SRC%\"}"
    SRC="$${SRC#\'}"
    SRC="$${SRC%\'}"
  fi
done < "$ENVF"
[[ "$SRC" == "hf-plus" || "$SRC" == "dx-r2" ]] || exit 2
AR=50000; [ "$SRC" = "hf-plus" ] && AR=48000
export AM_ACTIVE_ENV="$ENVF"
python3 /opt/sdr-tuner/am_stream.py 2>"/tmp/am-compare-$SIDE.log" | \
  ffmpeg -hide_banner -loglevel error -f s16le -ar "$AR" -ac 1 -i - \
    -af 'highpass=f=300:p=2,lowpass=f=3800,dynaudnorm=framelen=500:gausssize=11:maxgain=6' \
    -ar 48000 -ac 1 -c:a libmp3lame -b:a 64k -content_type audio/mpeg \
    -f mp3 "icecast://source:$${ICECAST_PASS}@${icecast_host}:${icecast_port}/am-$SIDE.mp3"
EOF
chmod +x /opt/sdr-tuner/am-compare.sh
cat > /etc/systemd/system/am-compare-a.service <<'EOF'
[Unit]
Description=AM A/B compare side a (HF+ YouLoop) -> /am-a.mp3
After=network-online.target
[Service]
Type=simple
User=radio
Group=radio
ExecStart=/opt/sdr-tuner/am-compare.sh a
Restart=on-failure
RestartSec=6
# A SoapyRemote client wedged in C ignores SIGTERM; don't wait 90s to SIGKILL.
TimeoutStopSec=10s
EOF
cat > /etc/systemd/system/am-compare-b.service <<'EOF'
[Unit]
Description=AM A/B compare side b (dx-R2 Antenna B, preempts FM) -> /am-b.mp3
Conflicts=sdr-fm@active.service
After=network-online.target
[Service]
Type=simple
User=radio
Group=radio
ExecStart=/opt/sdr-tuner/am-compare.sh b
Restart=on-failure
RestartSec=6
# A SoapyRemote client wedged in C ignores SIGTERM; don't wait 90s to SIGKILL.
TimeoutStopSec=10s
EOF

echo "==> ATC recording: recorder unit + scheduler tick (1-min timer) + retention"
# The app's /api/atc-rec/* write the schedule to here; the tick reconciles it
# against the clock (tune ATC -> record /scanner-atc.mp3 -> back to NOAA -> prune).
# atc-rec-tick.py + atc-record.sh ship with the app payload (deploy.sh).
install -d -o radio -g radio /var/lib/sdr-streams/atc-rec
cat > /etc/systemd/system/atc-record.service <<'EOF'
[Unit]
Description=ATC scheduled recording (icecast mount -> file)
[Service]
Type=simple
User=radio
Group=radio
EnvironmentFile=/var/lib/sdr-streams/atc-rec/record.env
ExecStart=/opt/sdr-tuner/atc-record.sh
Restart=no
EOF
cat > /etc/systemd/system/atc-rec.service <<'EOF'
[Unit]
Description=ATC recording scheduler tick
After=network-online.target
[Service]
Type=oneshot
User=radio
Group=radio
ExecStart=/usr/bin/python3 /opt/sdr-tuner/atc-rec-tick.py
EOF
cat > /etc/systemd/system/atc-rec.timer <<'EOF'
[Unit]
Description=Run the ATC recording scheduler every minute
[Timer]
OnBootSec=45
OnUnitActiveSec=60
AccuracySec=10s
[Install]
WantedBy=timers.target
EOF
# the tick (User=radio) drives the recorder via sudo
cat > /etc/sudoers.d/atc-rec <<'EOF'
radio ALL=(root) NOPASSWD: /usr/bin/systemctl start atc-record.service, /usr/bin/systemctl stop atc-record.service, /usr/bin/systemctl restart atc-record.service
EOF
chmod 0440 /etc/sudoers.d/atc-rec
systemctl daemon-reload
systemctl enable atc-rec.timer >/dev/null 2>&1 || true
systemctl start atc-rec.timer || true

echo "==> systemd units (laid down + reloaded; enable/start is a manual switch step)"
cat > /etc/systemd/system/sdr-fm@.service <<'EOF'
[Unit]
Description=SDR FM stream %i (rack, remote dx-R2)
After=network-online.target
Wants=network-online.target
# Never give up retrying — a transient server-side wedge self-heals on a
# later open; start-limit death just strands the mount.
StartLimitIntervalSec=0

[Service]
Type=simple
User=radio
Group=radio
WorkingDirectory=/opt/sdr-tuner
EnvironmentFile=/etc/sdr-streams/%i.env
# UI tunes restart this unit. The remote sdrplay session wedges if rx_fm is
# killed mid-stream without deactivating its SoapyRemote stream (then every
# reopen fails / decodes garbage until a server-side bounce). SIGINT lets
# rx_fm tear down cleanly; the pre-start sleep lets the server finish
# releasing the device before the reopen.
KillSignal=SIGINT
TimeoutStopSec=15
ExecStartPre=/bin/sleep 2
ExecStart=/opt/sdr-tuner/stream.sh
Restart=always
RestartSec=5
RestartPreventExitStatus=78
# A STOP is not a failure. The main process is the shell pipeline that ends in
# ffmpeg, and ffmpeg exits 255 when it is signalled, so every stop used to end
# "Failed with result 'exit-code'". A tune hides that (the unit starts again at
# once); in multi mode fm-multi's Conflicts= stops this unit for good and it sat
# in `failed` (PlatformUnitFailed). Restart=always still restarts the unit on
# an unprompted 255, and the mount watchdog judges the stream, not this code.
SuccessExitStatus=255
[Install]
WantedBy=multi-user.target
EOF

# Priority for the FM DSP (2026-08-24): wbfm_stream must sustain 2 Msps; when it
# loses the CPU to the Flask UI / captions / a crash-looping sibling it drops IQ
# (audible clicks). 4x cgroup share + negative nice for the whole pipeline.
mkdir -p /etc/systemd/system/sdr-fm@.service.d
cat > /etc/systemd/system/sdr-fm@.service.d/cpu.conf <<'EOF'
[Service]
CPUWeight=400
Nice=-5
EOF

cat > /etc/systemd/system/sdr-tuner.service <<'EOF'
[Unit]
Description=SDR Tuner Web UI (Flask, rack)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=radio
WorkingDirectory=/opt/sdr-tuner
EnvironmentFile=/etc/sdr-streams/tuner.env
ExecStart=/usr/bin/python3 -m gunicorn --workers 1 --threads 4 --bind 0.0.0.0:8080 --timeout 60 --access-logfile - app:app
PrivateTmp=true
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/sdr-captions.service <<'EOF'
[Unit]
Description=SDR caption + lyrics orchestrator (rack)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=radio
WorkingDirectory=/opt/sdr-tuner
EnvironmentFile=/etc/sdr-streams/captions.env
ExecStart=/usr/bin/python3 /opt/sdr-tuner/caption_orchestrator.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

# Mount watchdog: ffmpeg can zombie in CLOSE-WAIT when icecast drops the
# source during a restart race (mount 404 while the unit looks active,
# observed 2026-06-10). Two consecutive missing-mount checks -> unit restart.
# 2026-10-01: also covers a crash-looping ("activating") unit and a stale
# SDRplay driver on the Pi ("no available RSP devices") - the script then
# bounces the Pi's sdrplay + sdr-source@dx-r2 over SSH (forced-command key
# id_fm_bounce, authorised once on rgardner@radio.srvr) before the restart.
# Source: modules/radio-compute/fm_watch.sh (platform-managed, always rewritten).
cat > /opt/radio-compute/fm-watch.sh <<'FMWATCHEOF'
${fm_watch_sh}
FMWATCHEOF
chmod +x /opt/radio-compute/fm-watch.sh

# Scoped key for the Pi bounce (keep-if-absent). NEEDS a one-time
# authorized_keys entry on rgardner@radio.srvr (printed on first run) locked to
# /usr/local/sbin/fm-source-bounce (installed by the pi-acquisition module).
if [ ! -f /root/.ssh/id_fm_bounce ]; then
  install -d -m 0700 /root/.ssh
  ssh-keygen -t ed25519 -N "" -C "fm-bounce@radio-compute" -f /root/.ssh/id_fm_bounce >/dev/null
  echo "    ONE-TIME: on rgardner@radio.srvr add to ~/.ssh/authorized_keys (forced command):"
  echo "      command=\"/usr/local/sbin/fm-source-bounce\",restrict,from=\"$(hostname -I | awk '{print $1}')\" $(cat /root/.ssh/id_fm_bounce.pub)"
fi

cat > /etc/systemd/system/fm-watch.service <<'EOF'
[Unit]
Description=FM watchdog (mount presence + RDS content; restart/bounce sdr-fm@active)

[Service]
Type=oneshot
Environment=FM_WATCH_ICECAST_URL=http://${icecast_host}:${icecast_port}
ExecStart=/opt/radio-compute/fm-watch.sh
EOF

cat > /etc/systemd/system/fm-watch.timer <<'EOF'
[Unit]
Description=Run the FM mount watchdog every minute

[Timer]
OnBootSec=3min
OnUnitActiveSec=1min

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable fm-watch.timer >/dev/null 2>&1 || true
systemctl start fm-watch.timer || true

echo "==> fm-multi (several FM stations from one dx-R2 slice; opt-in, see fm-mode)"
# ka9q-radio's radiod channelizes ONE 8 Msps slice with a single shared FFT;
# fm_multi.py supervises it, publishes one Icecast mount per station (the
# primary stays on /fm.mp3), runs redsea + rds_watcher per station and serves
# the station-grid UI on :8092. NOT enabled here: `fm-mode multi` switches to
# it, `fm-mode single` goes back to sdr-fm@active. The two units Conflict
# (one client per device), so starting either stands the other down.
KA9Q_COMMIT=095ab864c4c76a53dd15620452ed919ebfc45fad
# Bump the suffix whenever the platform patches below change: it forces a rebuild.
KA9Q_BUILD="$KA9Q_COMMIT-p2"
if [ -f "/opt/ka9q/.platform-built-$KA9Q_BUILD" ]; then
  echo "    ka9q-radio $KA9Q_BUILD already built - keeping it"
else
  apt-get install -y -qq --no-install-recommends build-essential pkg-config git \
    libfftw3-dev libopus-dev libogg-dev libiniparser-dev libusb-1.0-0-dev libbsd-dev \
    libncurses-dev libavahi-client-dev libsoapysdr-dev
  tmp="$(mktemp -d)"
  git clone -q https://github.com/ka9q/ka9q-radio.git "$tmp/ka9q-radio"
  git -C "$tmp/ka9q-radio" checkout -q "$KA9Q_COMMIT"
  # Platform patch: upstream opens the Soapy stream with no args, and SoapyRemote
  # then defaults to UDP. SOAPY_STREAM_ARGS lets us force remote:prot=tcp.
  python3 - "$tmp/ka9q-radio/src/soapy.c" <<'PATCHEOF'
import sys
p = sys.argv[1]
s = open(p).read()
old = "  sdr->stream = SoapySDRDevice_setupStream(sdr->device,SOAPY_SDR_RX,sdr->format,&stream_channel,1,NULL);\n"
new = ("  char const *sa_text = getenv(\"SOAPY_STREAM_ARGS\");\n"
       "  SoapySDRKwargs sa = SoapySDRKwargs_fromString(sa_text != NULL ? sa_text : \"\");\n"
       "  sdr->stream = SoapySDRDevice_setupStream(sdr->device,SOAPY_SDR_RX,sdr->format,&stream_channel,1,&sa);\n"
       "  SoapySDRKwargs_clear(&sa);\n")
assert s.count(old) == 1, "ka9q soapy.c changed upstream - re-derive the stream-args patch"
open(p, "w").write(s.replace(old, new))
PATCHEOF
  # Platform patch 2 (2026-11-21): the stereo decoder normalises the pilot with
  # pilot^2/|pilot|^2. One exactly-zero pilot sample (filter start-up) is 0/0 =
  # NaN, which enters the de-emphasis IIR state and stays there: that channel
  # then sends all-zero audio until radiod restarts (seen on 96.3/96.5, random
  # per start). Guard the division and never let a non-finite value live in
  # the filter state.
  python3 - "$tmp/ka9q-radio/src/wfm.c" <<'PATCHEOF'
import sys
p = sys.argv[1]
s = open(p).read()
for old, new in (
    ("float complex const subc_phasor = (pilot_phasor * pilot_phasor) / cnrmf(pilot_phasor);",
     "float const pilot_norm = cnrmf(pilot_phasor); "
     "float complex const subc_phasor = pilot_norm > 0 ? (pilot_phasor * pilot_phasor) / pilot_norm : 0;"),
    ("s = stereo_deemph += fm_rate * (fm_gain * s - stereo_deemph);",
     "{ stereo_deemph += fm_rate * (fm_gain * s - stereo_deemph); "
     "if(!isfinite(crealf(stereo_deemph)) || !isfinite(cimagf(stereo_deemph))) stereo_deemph = 0; "
     "s = stereo_deemph; }"),
):
    assert s.count(old) == 1, "ka9q wfm.c changed upstream - re-derive the stereo NaN patch"
    s = s.replace(old, new)
open(p, "w").write(s)
PATCHEOF
  ( cd "$tmp/ka9q-radio/src" && make -j2 prefix=/opt/ka9q confdir=/opt/ka9q/etc \
      localstatedir=/opt/ka9q/var ENABLE_SOAPY=1 radiod soapy.so tune ) > "$tmp/build.log" 2>&1 \
    || { tail -30 "$tmp/build.log"; echo "    WARN: ka9q-radio build failed (fm-multi unavailable; the rest continues)"; }
  if [ -x "$tmp/ka9q-radio/src/radiod" ] && [ -f "$tmp/ka9q-radio/src/soapy.so" ]; then
    mkdir -p /opt/ka9q/sbin /opt/ka9q/bin /opt/ka9q/lib/ka9q-radio /opt/ka9q/share/ka9q-radio \
             /opt/ka9q/var/lib/ka9q-radio /opt/ka9q/stub /opt/ka9q/etc
    install -m 0755 "$tmp/ka9q-radio/src/radiod" /opt/ka9q/sbin/radiod
    install -m 0755 "$tmp/ka9q-radio/src/tune" /opt/ka9q/bin/tune
    install -m 0644 "$tmp/ka9q-radio/src/soapy.so" /opt/ka9q/lib/ka9q-radio/soapy.so
    cp -r "$tmp/ka9q-radio/share/." /opt/ka9q/share/ka9q-radio/
    rm -f /opt/ka9q/.platform-built-*
    touch "/opt/ka9q/.platform-built-$KA9Q_BUILD"
    echo "    ka9q-radio $KA9Q_BUILD built into /opt/ka9q"
  fi
  rm -rf "$tmp"
fi
# radiod shells out to avahi-publish-* to announce its streams; we keep them on
# loopback, so give it stubs that just stay alive.
mkdir -p /opt/ka9q/stub /opt/ka9q/var/lib/ka9q-radio
for a in avahi-publish-address avahi-publish-service; do
  printf '#!/bin/sh\nexec sleep infinity\n' > "/opt/ka9q/stub/$a"
  chmod 0755 "/opt/ka9q/stub/$a"
done
chown -R radio:radio /opt/ka9q/var

mkdir -p /opt/radio-compute
put_managed /opt/radio-compute/fm_multi.py <<'PYEOF'
${fm_multi_py}
PYEOF
put_managed /opt/radio-compute/fm_multi.html <<'HTMLEOF'
${fm_multi_html}
HTMLEOF
if [ -f /etc/radio-compute/fm-multi.env ]; then
  echo "    fm-multi.env exists - keeping it"
else
  cat > /etc/radio-compute/fm-multi.env <<'EOF'
# fm-multi tunables (all optional; defaults are in fm_multi.py). The station
# list and the primary are edited from the UI and live in
# /var/lib/radio-compute/fm-multi.json - these two only SEED a fresh install.
# FM_MULTI_STATIONS=96.3,96.5,96.7,99.3,100.7,100.9
# FM_MULTI_PRIMARY=100.7
# FM_MULTI_SAMPRATE=8000000     # slice width: 8 Msps = ~7.5 MHz (the dx-R2 ceiling on one
#                              # hub); 6000000 = ~5.6 MHz and ~10% less radiod CPU
# FM_MULTI_TUNER_AGC=yes       # tuner AGC on, no fixed gain. no = fixed gain, which
#                              # started deaf 3 times in 4 (2026-11-21)
# FM_MULTI_GAIN=30             # only used with FM_MULTI_TUNER_AGC=no
# FM_MULTI_BITRATE=128k         # every station except the primary
# FM_MULTI_PRIMARY_BITRATE=256k
# FM_MULTI_RDS=all              # all | primary | off
# Deaf guard: nothing is published until one station shows a carrier.
# FM_MULTI_DEAF_SNR_DB=8        # best station must reach this; -99 = guard off
# FM_MULTI_DEAF_TRIES=3         # bad starts (in 15 min) before falling back to single
# FM_MULTI_DEAD_TRIES=10        # starts with NO samples (source unreachable/wedged, in
#                               # 15 min) before the same fallback + Pi source bounce; 0 = off
# FM_MULTI_SILENT_SEC=20        # primary all-zero audio this long = bad start
# Now-playing StreamTitle on the side mounts (/fm.mp3 stays with icy-pusher).
# FM_MULTI_TITLE_SEC=5          # how often to look for a changed title; 0 = off
# Behind an NPM host (HTTPS): the page plays <its own origin>/<mount>, which the
# NPM host must forward to Icecast; set a base here to play from somewhere else.
# FM_MULTI_PROXIED_BASE=
TRUSTED_PROXIES=127.0.0.1/32,192.168.40.49/32
EOF
fi
grep -q '^TRUSTED_PROXIES=' /etc/radio-compute/fm-multi.env || echo 'TRUSTED_PROXIES=127.0.0.1/32,192.168.40.49/32' >> /etc/radio-compute/fm-multi.env
cat > /etc/systemd/system/fm-multi.service <<'EOF'
[Unit]
Description=FM multi-station (ka9q radiod on the dx-R2 slice -> one Icecast mount per station + UI :8092)
After=network-online.target
Wants=network-online.target
# One client per device: this and the single-station chain exclude each other.
Conflicts=sdr-fm@active.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=radio
Group=radio
RuntimeDirectory=fm-multi
WorkingDirectory=/opt/radio-compute
EnvironmentFile=/etc/sdr-streams/tuner.env
EnvironmentFile=/etc/radio-compute/source-dx-r2.env
EnvironmentFile=-/etc/radio-compute/fm-multi.env
Environment=ICECAST_HOST=${icecast_host} ICECAST_PORT=${icecast_port}
ExecStartPre=/bin/sleep 2
ExecStart=/usr/bin/python3 /opt/radio-compute/fm_multi.py
Restart=always
# fm_multi.py exits 75 after repeated deaf starts (radiod hearing no station):
# stop retrying and hand FM back to the single-station chain. NOT OnFailure=:
# systemd 255 fires that on EVERY failed exit, even one Restart= is about to
# retry, so the first deaf start fell back (2026-11-21).
RestartPreventExitStatus=75
ExecStopPost=+/bin/sh -c 'if [ "$$EXIT_STATUS" = 75 ]; then systemctl start --no-block fm-multi-fallback.service; fi'
RestartSec=5
TimeoutStopSec=15
CPUWeight=400
Nice=-5

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/fm-multi-fallback.service <<'EOF'
[Unit]
Description=fm-multi gave up (deaf radiod or dead source): back to the single-station FM chain + ntfy

[Service]
Type=oneshot
EnvironmentFile=-/etc/radio-compute/fm-multi.env
ExecStart=/usr/local/sbin/fm-mode fallback
EOF
put_managed /usr/local/sbin/fm-mode <<'EOF'
#!/bin/bash
# fm-mode multi|single|status - which program owns the dx-R2 for FM.
#   multi    = fm-multi.service (several stations, UI on :8092)
#   single   = sdr-fm@active    (the classic one-station tuner chain)
#   fallback = what fm-multi-fallback.service runs when fm-multi gives up:
#              fresh Pi source, then single, then an ntfy push
# The units Conflict, so starting one stops the other; this also moves the
# boot-time enablement so the choice survives a reboot.
# The mode that is deliberately off must read `inactive`, never `failed` (the
# metrics alert on failed units): each switch clears the other unit's old
# failed state. `fallback` leaves fm-multi's failure showing - that one is real.
set -u
single() {
  systemctl disable fm-multi >/dev/null 2>&1
  systemctl enable sdr-fm@active >/dev/null 2>&1
  systemctl stop fm-multi
  systemctl restart sdr-fm@active
  systemctl start fm-watch.timer
}
case "$${1:-status}" in
  fallback)
    systemctl stop fm-multi
    # A source that has just served a failed client is not trusted: bounce it
    # before the single-station chain attaches (same scoped key as fm-watch).
    timeout 40 ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new \
      -i "$${FM_WATCH_KEY:-/root/.ssh/id_fm_bounce}" "$${FM_WATCH_PI:-rgardner@radio.srvr}" bounce \
      || echo "fm-mode: WARN Pi source bounce failed"
    single
    topic="$${FM_MULTI_NTFY_TOPIC-sdr-critical}"
    why="$(head -c 300 /var/lib/radio-compute/fm-multi.giveup 2>/dev/null)"
    : "$${why:=ka9q radiod kept starting deaf (no station above the signal threshold), so nothing was published.}"
    if [ -n "$topic" ]; then
      curl -fsS -m 8 -H "Title: FM multi-station mode gave up" -H "Tags: radio,warning" \
        -H "Priority: high" \
        -d "$why The Pi source was bounced and FM is back on the single-station chain. Evidence: journalctl -u fm-multi on radio-compute. Retry with: fm-mode multi" \
        "$${FM_MULTI_NTFY_URL:-https://ntfy.bobgardner.org}/$topic" >/dev/null 2>&1 || true
    fi ;;
  multi)
    systemctl disable sdr-fm@active >/dev/null 2>&1
    systemctl enable fm-multi >/dev/null 2>&1
    systemctl restart fm-multi
    systemctl reset-failed sdr-fm@active >/dev/null 2>&1 ;;
  single)
    single
    systemctl reset-failed fm-multi >/dev/null 2>&1 ;;
  status) ;;
  *) echo "usage: fm-mode multi|single|fallback|status" >&2; exit 2 ;;
esac
echo "fm-multi: $(systemctl is-active fm-multi) ($(systemctl is-enabled fm-multi 2>/dev/null))"
echo "sdr-fm@active: $(systemctl is-active sdr-fm@active) ($(systemctl is-enabled sdr-fm@active 2>/dev/null))"
EOF
chmod 0755 /usr/local/sbin/fm-mode
systemctl daemon-reload
# Converge a RUNNING fm-multi on new code; never start or enable it from here.
# While it runs, the single-station unit is off on purpose: clear the failed
# state its last stop left behind (before SuccessExitStatus=255, see above).
if systemctl is-active --quiet fm-multi; then
  systemctl restart fm-multi || true
  systemctl reset-failed sdr-fm@active >/dev/null 2>&1 || true
fi

echo "==> band-scan units (oneshot; the tuner admin page triggers these)"
# fm_scan.py / am_scan.py open the dx-R2 REMOTELY (driver=remote from
# source-dx-r2.env) and write stations.json / stations_am.json. The dx-R2 is
# single-client, so a scan must take it from the live FM: stop fm-watch + FM
# first, restore both after (ExecStopPost runs on success OR failure, so FM
# always comes back even if the scan errors). The +prefix runs those systemctl
# calls as root regardless of User=radio. ~1–2 min FM interruption per FM scan.
cat > /etc/systemd/system/sdr-scan.service <<'EOF'
[Unit]
Description=FM band scan (writes stations.json; interrupts FM for the sweep)
After=network-online.target

[Service]
Type=oneshot
User=radio
Group=radio
TimeoutStartSec=900
ExecStartPre=+/usr/bin/systemctl stop fm-watch.timer
ExecStartPre=+/usr/bin/systemctl stop sdr-fm@active
ExecStart=/usr/bin/python3 /opt/sdr-tuner/fm_scan.py --antennas "Antenna A,Antenna B,Antenna C"
ExecStopPost=+/usr/bin/systemctl start sdr-fm@active
ExecStopPost=+/usr/bin/systemctl start fm-watch.timer
EOF

cat > /etc/systemd/system/sdr-am-scan.service <<'EOF'
[Unit]
Description=AM antenna survey (dx-R2 A/B/C + HF+ YouLoop -> stations_am.json; interrupts FM)
After=network-online.target

[Service]
Type=oneshot
User=radio
Group=radio
TimeoutStartSec=900
ExecStartPre=+/usr/bin/systemctl stop fm-watch.timer
ExecStartPre=+/usr/bin/systemctl stop sdr-fm@active
ExecStart=/bin/bash /opt/sdr-tuner/am_scan_all.sh
ExecStopPost=+/usr/bin/systemctl start sdr-fm@active
ExecStopPost=+/usr/bin/systemctl start fm-watch.timer
EOF
systemctl daemon-reload

echo "==> NOAA Weather Radio (HF+ NBFM -> rack Icecast /wx.mp3)"
# Continuous NBFM demod of the local NWR transmitter (162.550 MHz, validated
# ~60 dB SNR on the HF+ whip 2026-06-17). noaa_stream.py is the wbfm_stream.py
# pattern for narrowband (reads the HF+ over SoapyRemote, prot=tcp stream arg —
# rx_fm mangles SoapyRemote partial reads). Continuous source, so plain ffmpeg
# (no liquidsoap/mksafe). Independent of the dx-R2/FM path — the HF+ is its own
# device. Scripts are always rewritten from the repo; env carries the secret.
put_managed /opt/sdr-tuner/noaa_stream.py <<'PYEOF'
${noaa_stream_py}
PYEOF
chmod +x /opt/sdr-tuner/noaa_stream.py
if [ -f /etc/radio-compute/wx.env ]; then
  echo "    wx.env exists - keeping it"
else
  cat > /etc/radio-compute/wx.env <<'EOF'
# NOAA Weather Radio (NBFM) on the Airspy HF+ -> rack Icecast /wx.mp3.
# 162.550 MHz = the local Cape Girardeau NWR transmitter. Continuous.
WX_FREQ=162550000
WX_GAIN=32
MOUNT=wx.mp3
ICECAST_HOST=${icecast_host}
ICECAST_PORT=${icecast_port}
ICECAST_PASS=${icecast_source_password}
SOAPY_ARGS=driver=remote,remote=tcp://${pi_host}:55002,remote:driver=airspyhf
EOF
  chmod 0640 /etc/radio-compute/wx.env
  chown root:radio /etc/radio-compute/wx.env 2>/dev/null || true
fi
put_managed /opt/sdr-tuner/wx-stream.sh <<'EOF'
#!/usr/bin/env bash
# NOAA Weather Radio: HF+ NBFM (noaa_stream.py) -> mp3 -> rack Icecast /wx.mp3.
set -euo pipefail
. /etc/radio-compute/wx.env
export SOAPY_ARGS WX_FREQ WX_GAIN
exec bash -c "LD_LIBRARY_PATH=/usr/local/lib python3 /opt/sdr-tuner/noaa_stream.py | \
  ffmpeg -hide_banner -loglevel error -f s16le -ar 16000 -ac 1 -i - \
    -codec:a libmp3lame -b:a 32k -content_type audio/mpeg \
    -ice_name 'NOAA Weather Radio' -f mp3 \
    icecast://source:$ICECAST_PASS@$ICECAST_HOST:$ICECAST_PORT/$MOUNT"
EOF
chmod +x /opt/sdr-tuner/wx-stream.sh
cat > /etc/systemd/system/wx-stream.service <<'EOF'
[Unit]
Description=NOAA Weather Radio (HF+ NBFM 162.550 -> rack Icecast /wx.mp3)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=radio
Group=radio
ExecStart=/opt/sdr-tuner/wx-stream.sh
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
# 2026-07-11: HF+ NOAA RETIRED — HF+ is now the YouLoop/AM receiver. NOAA moved to
# the indoor whip (NWR001 - on poolpi since 2026-11-21, was sdr-indoor), which publishes the canonical /wx.mp3 via
# the wx-test-stream chain provisioned just below. wx-stream is kept (rollback) but
# DISABLED and inert (never-met Condition) so it can't re-grab /wx.mp3.
# Revive HF+ NOAA: touch /etc/radio-compute/hfplus-noaa-enabled.
mkdir -p /etc/systemd/system/wx-stream.service.d
cat > /etc/systemd/system/wx-stream.service.d/retired.conf <<'EOF'
[Unit]
ConditionPathExists=/etc/radio-compute/hfplus-noaa-enabled
EOF
systemctl disable wx-stream.service >/dev/null 2>&1 || true
systemctl stop wx-stream.service >/dev/null 2>&1 || true

echo "==> wx-test-stream — the DEDICATED NOAA (indoor whip -> canonical /wx.mp3)"
# 2026-07-11: promoted from audition to production (HF+ wx-stream retired above).
# NWR001 (Nooelec v5) on the 162.5 whip, on poolpi (.63; sdr-indoor .90 until 2026-11-21), served over
# rtl_tcp :55006. RTL2832 has no legal rate in 300-900k -> 960k decimated by 20.
# Reuses the same noaa_stream.py as wx-stream (shipped above).
if [ -f /etc/radio-compute/wx-test.env ]; then
  echo "    wx-test.env exists - keeping it"
else
  cat > /etc/radio-compute/wx-test.env <<'EOF'
# Dedicated NOAA Weather Radio: indoor 162.5 whip (NWR001 on poolpi .63 since
# 2026-11-21; was sdr-indoor .90) -> /wx.mp3.
WX_FREQ=162550000
WX_GAIN=32
WX_HW_RATE=960000
WX_DECIM1=20
MOUNT=wx.mp3
ICECAST_HOST=${icecast_host}
ICECAST_PORT=${icecast_port}
ICECAST_PASS=${icecast_source_password}
SOAPY_ARGS=driver=remote,remote=tcp://192.168.6.63:55006,remote:driver=rtlsdr,remote:serial=NWR001
EOF
  chmod 0640 /etc/radio-compute/wx-test.env
  chown root:radio /etc/radio-compute/wx-test.env 2>/dev/null || true
fi
put_managed /opt/sdr-tuner/wx-test-stream.sh <<'EOF'
#!/usr/bin/env bash
# Dedicated NOAA: indoor whip NBFM (noaa_stream.py) -> mp3 -> rack Icecast /wx.mp3.
set -euo pipefail
. /etc/radio-compute/wx-test.env
export SOAPY_ARGS WX_FREQ WX_GAIN WX_HW_RATE WX_DECIM1
exec bash -c "LD_LIBRARY_PATH=/usr/local/lib python3 /opt/sdr-tuner/noaa_stream.py | \
  ffmpeg -hide_banner -loglevel error -f s16le -ar 16000 -ac 1 -i - \
    -codec:a libmp3lame -b:a 32k -content_type audio/mpeg \
    -ice_name 'NOAA Weather Radio (indoor whip)' -f mp3 \
    icecast://source:$ICECAST_PASS@$ICECAST_HOST:$ICECAST_PORT/$MOUNT"
EOF
chmod +x /opt/sdr-tuner/wx-test-stream.sh
cat > /etc/systemd/system/wx-test-stream.service <<'EOF'
[Unit]
Description=NOAA Weather Radio (NWR001 whip via poolpi -> /wx.mp3)
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=radio
Group=radio
ExecStart=/opt/sdr-tuner/wx-test-stream.sh
Restart=always
RestartSec=10s
# A SoapyRemote client wedged in C ignores SIGTERM; don't wait 90s to SIGKILL.
TimeoutStopSec=10s
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable wx-test-stream.service >/dev/null 2>&1 || true
systemctl restart wx-test-stream.service || true
# wx-alert (production, reads /wx.mp3) covers the whip now; the log-only
# wx-alert-test (old /wx-test.mp3 chain) is redundant — disable it if present.
systemctl disable --now wx-alert-test.service >/dev/null 2>&1 || true

echo "==> wx-watch (NWR mount-presence watchdog + ntfy escalation)"
# noaa_stream can stall with the unit active — including a spin INSIDE the
# SoapyRemote client library (readStream never returns; no in-process guard
# can catch it; bit us 2026-07-05 for 15 h). The mount vanishing from
# Icecast covers every failure shape: absent 3 checks with the unit running
# (active/activating/failed — a crash loop is "activating", which the old
# gate skipped as maintenance; that blind spot cost 16 days in Aug 2026)
# -> restart. Restarts that don't cure it escalate to ntfy after 3 cycles
# (self-hosted ntfy.bobgardner.org, topic weather-cape) + recovery push.
cat > /usr/local/sbin/wx-watch.sh <<'WXWATCHEOF'
${wx_watch_sh}
WXWATCHEOF
chmod +x /usr/local/sbin/wx-watch.sh

if [ -f /etc/radio-compute/wx-watch.env ]; then
  echo "    wx-watch.env exists - keeping it"
else
  cat > /etc/radio-compute/wx-watch.env <<'EOF'
# keep-if-absent: wx-watch overrides (bash-sourced — QUOTE every value)
# WX_WATCH_NTFY_TOPIC="weather-cape"    # empty = journal-only, no push
# WX_WATCH_NTFY_URL="https://ntfy.bobgardner.org"
# WX_WATCH_THRESHOLD="3"                # missed checks -> restart
# WX_WATCH_ESCALATE_RESTARTS="3"        # failed restart cycles -> ntfy
# WX_WATCH_REMIND_RESTARTS="120"        # cycles between reminders (~6 h)
# WX_WATCH_CRIT_TOPIC="sdr-critical"    # hardware-needs-hands channel; empty = off
# WX_WATCH_URGENT_AFTER_RESTARTS="480"  # cycles (~24 h) before reminders go max priority
EOF
fi

cat > /etc/systemd/system/wx-watch.service <<'EOF'
[Unit]
Description=NWR mount-presence watchdog (restarts a stalled wx chain)

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/wx-watch.sh
EOF

cat > /etc/systemd/system/wx-watch.timer <<'EOF'
[Unit]
Description=Run the NWR mount watchdog every minute

[Timer]
OnBootSec=3min
OnUnitActiveSec=1min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable wx-watch.timer >/dev/null 2>&1 || true
systemctl restart wx-watch.timer || true
echo "    wx-watch.timer enabled+restarted"

echo "==> NOAA Weather Radio SAME alert decoder + page (wx.rg2.io)"
# Decodes SAME/EAS alerts off /wx.mp3 (ffmpeg | multimon-ng EAS), serves a weather
# page with a live alert banner, and on an alert fires a webhook (Home Assistant)
# + logs it. NPM wx.rg2.io -> this host:8090. Set HA_WEBHOOK_URL in wx-alert.env.
if ! command -v multimon-ng >/dev/null 2>&1; then
  apt-get install -y -qq multimon-ng || echo "    WARN: multimon-ng install failed (SAME decode disabled)"
fi
mkdir -p /var/lib/radio-compute && chown radio:radio /var/lib/radio-compute
put_managed /opt/sdr-tuner/wx_alert.py <<'PYEOF'
${wx_alert_py}
PYEOF
chmod +x /opt/sdr-tuner/wx_alert.py
if [ -f /etc/radio-compute/wx-alert.env ]; then
  echo "    wx-alert.env exists - keeping it"
else
  cat > /etc/radio-compute/wx-alert.env <<'EOF'
# wx.rg2.io page + SAME alert decoder. Set HA_WEBHOOK_URL to a Home Assistant
# webhook (e.g. https://ha.rg2.io/api/webhook/<id>) to announce alerts on house
# speakers / push. Empty = banner + log only.
# The webhook JSON includes a 3-tier "tier" field (extreme|severe|advisory) and a
# "category" (warning|watch|statement|test) so a single HA automation can branch
# the house response by severity (extreme = whole-house, severe = lesser, advisory
# = no action). It also carries event_code and, once enriched, nws.severity/
# urgency/certainty from api.weather.gov.
# WX_FIPS_FILTER: comma-separated SAME area allowlist (matched on the trailing 5
# digits). The KPAH transmitter carries the whole tri-state region; this keeps us
# to Cape Girardeau County, MO (029031). Empty = alert on every county it sends.
WX_PORT=8090
WX_DECODE_URL=http://192.168.6.82:8000/wx.mp3
WX_PUBLIC_URL=https://icecast.rg2.io/wx.mp3
HA_WEBHOOK_URL=
WX_FIPS_FILTER=029031
TRUSTED_PROXIES=127.0.0.1/32,192.168.40.49/32
EOF
  chmod 0640 /etc/radio-compute/wx-alert.env
  chown root:radio /etc/radio-compute/wx-alert.env 2>/dev/null || true
fi
grep -q '^TRUSTED_PROXIES=' /etc/radio-compute/wx-alert.env || echo 'TRUSTED_PROXIES=127.0.0.1/32,192.168.40.49/32' >> /etc/radio-compute/wx-alert.env
cat > /etc/systemd/system/wx-alert.service <<'EOF'
[Unit]
Description=NOAA Weather Radio page + SAME alert decoder (wx.rg2.io)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=radio
Group=radio
EnvironmentFile=/etc/radio-compute/wx-alert.env
ExecStart=/usr/bin/python3 /opt/sdr-tuner/wx_alert.py
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable wx-alert.service >/dev/null 2>&1 || true
systemctl restart wx-alert.service || true

%{ if wxsat_enabled ~}
echo "==> Weather-sat (Meteor LRPT) rack decoder — records p24's rtl_tcp -> SatDump"
# The Nooelec (Meteor V-dipole) lives on the outdoor ADS-B Pi (p24) and is served
# over rtl_tcp; this rack backend records a pass to CU8 and decodes it with the
# local SatDump (build above). No SDR contention (dedicated dongle) -> no FM
# stop/restart, no listener check (unlike the Pi's wxsat). Code is provisioner-
# owned (overwritten from the repo); wxsat.env is keep-if-absent (hand-tunable).

# pyorbital is pip-only on noble (no apt package). numpy/scipy/requests come from
# apt (installed above). Guard so re-provisions don't reinstall.
if ! python3 -c 'import pyorbital' >/dev/null 2>&1; then
  command -v pip3 >/dev/null 2>&1 || apt-get install -y python3-pip >/dev/null 2>&1 || true
  echo "    installing pyorbital (pip)"
  pip3 install --break-system-packages pyorbital >/dev/null 2>&1 || \
    echo "    WARN: pyorbital install failed — scheduler will not predict passes"
fi

install -d -m 0755 /opt/wxsat
# SatDump 2.0-alpha (built above) resolves its plugin .so dir as ./plugins
# relative to cwd — the build bakes no absolute path. Give it a working dir whose
# ./plugins points at the real install so the capture script can `cd` here.
install -d -o radio -g radio -m 0755 /opt/wxsat/sdwd
ln -sfn /usr/lib/satdump/plugins /opt/wxsat/sdwd/plugins
# celestrak.org is unreachable from here (same as the Pi); SatDump's TLE
# auto-update otherwise blocks ~134s per run. Fast-fail it (we seed TLEs in the
# capture script). Idempotent.
if ! grep -q 'celestrak.org' /etc/hosts; then
  echo '127.0.0.1 celestrak.org celestrak.com' >> /etc/hosts
  echo "    /etc/hosts: celestrak fast-fail added (SatDump TLE auto-update)"
fi
cat > /opt/wxsat/wxsat_record_rtltcp.py <<'PYEOF'
${wxsat_record_py}
PYEOF
cat > /opt/wxsat/wxsat_predict.py <<'PYEOF'
${wxsat_predict_py}
PYEOF
cat > /opt/wxsat/wxsat_scheduler.py <<'PYEOF'
${wxsat_scheduler_py}
PYEOF
cat > /opt/wxsat/wxsat_capture_rack.sh <<'EOF'
${wxsat_capture_sh}
EOF
cat > /opt/wxsat/wxsat_live.py <<'PYEOF'
${wxsat_live_py}
PYEOF
cat > /opt/wxsat/wxsat_notify.py <<'PYEOF'
${wxsat_notify_py}
PYEOF
cat > /opt/wxsat/wxsat_sync.py <<'PYEOF'
${wxsat_sync_py}
PYEOF
cat > /opt/wxsat/wxsat_live_relay.py <<'PYEOF'
${wxsat_live_relay_py}
PYEOF
chmod +x /opt/wxsat/wxsat_record_rtltcp.py /opt/wxsat/wxsat_scheduler.py /opt/wxsat/wxsat_capture_rack.sh /opt/wxsat/wxsat_live.py /opt/wxsat/wxsat_notify.py /opt/wxsat/wxsat_sync.py /opt/wxsat/wxsat_live_relay.py

# Storage lives on the rack: products + the captures index + the TLE cache.
install -d -o radio -g radio -m 0755 /var/lib/sdr-streams/wxsat /var/lib/sdr-streams/wxsat/tle

# wxsat.env — keep-if-absent (operator tunes gain/DRY_RUN). DRY_RUN=1 is the safe
# default: predicts + lists passes but never records, until the operator flips it.
if [ -f /etc/radio-compute/wxsat.env ]; then
  echo "    wxsat.env exists - keeping it"
else
  cat > /etc/radio-compute/wxsat.env <<EOF
# Weather-sat (Meteor-M2 LRPT) capture on the rack, off p24's rtl_tcp Nooelec.
# systemd EnvironmentFile: '#' only at line start; no inline comments after values.
DRY_RUN=1
WXSAT_RTLTCP_HOST=${wxsat_rtltcp_host}
WXSAT_RTLTCP_PORT=${wxsat_rtltcp_port}
WXSAT_FREQ_HZ=${wxsat_freq_hz}
WXSAT_SAMPLERATE=${wxsat_samplerate}
# Tenths of dB; empty = AGC. KEEP LOW: a powered Sawbird+ NOAA LNA (~40 dB,
# filtered) is upstream, so the RTL must run near-minimum — it provides the gain.
# 40 dB RTL gain STACKED on the LNA clipped ~19% of samples (overload, mean|IQ|
# ~110) and killed the LRPT decode 2026-06-18. 7.2 dB gives clean IQ (0% clip,
# mean|IQ|~40). Don't raise without re-checking clip% at 137.9.
WXSAT_GAIN_TENTHS=72
FREQ_MHZ=137.9
# Validation phase: operator lowers MIN_ELEV_DEG (e.g. 8) + confirms DRY_RUN=0 live.
MIN_ELEV_DEG=20
PREDICT_HOURS=48
M2_4_ENABLED=1
M2_3_ENABLED=1
LAT=37.31
LON=-89.55
ALT_KM=0.1
LRPT_PIPELINE=meteor_m2-x_lrpt
WXSAT_BB_FORMAT=u8
WXSAT_KEEP_IQ_ON_FAIL=1
WXSAT_KEEP_IQ_ALWAYS=0
WXSAT_MIN_FREE_GB=2
AOS_BUFFER_S=45
POST_LOS_S=15
REFRESH_INTERVAL_S=1800
# ntfy pass/decode alerts (best-effort; empty = disabled). The SELF-HOSTED
# instance (ntfy.bobgardner.org, shared with homelab-monitor) — never ntfy.sh:
# its anonymous per-IP daily quota is consumed by the self-host's own iOS
# upstream forwarding, so direct ntfy.sh pushes 429 (found 2026-07-02).
NTFY_URL=https://ntfy.bobgardner.org
NTFY_TOPIC=meteor-cape
# Pi-local pipeline (2026-07-02): where wxsat-sync pulls captures from and the
# live relay's source.
WXSAT_PI_HOST=${wxsat_rtltcp_host}
WXSAT_PI_USER=rgardner
WXSAT_PI_CAPTURES=/var/lib/wxsat/captures
WXSAT_PI_LIVE_URL=http://${wxsat_rtltcp_host}:8078/live/wxsat_live.json
EOF
  chmod 0644 /etc/radio-compute/wxsat.env
fi

# Dedicated pull key for wxsat-sync (radio user). ONE-TIME: authorise the
# printed pubkey on goes.srvr as rgardner (goes-archive id_goes pattern).
install -d -m 0700 -o radio -g radio /var/lib/sdr-streams/wxsat/.ssh
if [ ! -f /var/lib/sdr-streams/wxsat/.ssh/id_wxsat ]; then
  sudo -u radio ssh-keygen -t ed25519 -N "" -C "wxsat-sync" \
    -f /var/lib/sdr-streams/wxsat/.ssh/id_wxsat >/dev/null
  echo "    ONE-TIME: authorise on goes.srvr (rgardner):"
  echo "      restrict,from=\"$(hostname -I | awk '{print $1}')\" $(cat /var/lib/sdr-streams/wxsat/.ssh/id_wxsat.pub)"
fi

# The streaming scheduler is superseded by the Pi-local pipeline (2026-07-02):
# the Pi captures autonomously; this box pulls + decodes on a timer and relays
# live telemetry. Retire the old unit if present.
if [ -f /etc/systemd/system/wxsat-scheduler.service ]; then
  systemctl disable --now wxsat-scheduler.service >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/wxsat-scheduler.service
  echo "    retired wxsat-scheduler.service (replaced by wxsat-sync)"
fi

cat > /etc/systemd/system/wxsat-sync.service <<'EOF'
[Unit]
Description=wxsat sync — pull Pi Meteor captures, decode, index, notify
After=network-online.target

[Service]
Type=oneshot
User=radio
Group=radio
Environment=HOME=/var/lib/sdr-streams/wxsat
EnvironmentFile=/etc/radio-compute/wxsat.env
ExecStart=/usr/bin/python3 /opt/wxsat/wxsat_sync.py
# One clean worst-case run = a slow-link rsync (up to 1800 s) + a no-lock
# decode grind (2100 s backstop) — 3600 SIGKILLed mid-decode, skipping the
# marker cleanup AND decode.done (the 2026-07-05 perpetual-redecode loop).
TimeoutStartSec=7200
EOF

cat > /etc/systemd/system/wxsat-sync.timer <<'EOF'
[Unit]
Description=wxsat sync every 5 min

[Timer]
OnBootSec=2min
OnUnitInactiveSec=5min
# NO Persistent=true here (removed 2026-09-15). Persistent only matters for
# OnCalendar timers, but it restores last-trigger from the stamp file — and in
# an LXC the monotonic clock is the HOST's, so after a thebeast reboot the
# OnBootSec deadline is already in the past when this unit activates; with a
# restored last-trigger systemd disables it as a spent one-shot, and
# OnUnitInactiveSec never arms because the service hasn't run this boot. The
# timer then sits "elapsed" forever (2026-09-13 → 15: two days of Meteor passes
# never pulled). Same monotonic-only shape as fm-watch/wx-watch, which survive.

[Install]
WantedBy=timers.target
EOF

cat > /etc/systemd/system/wxsat-live-relay.service <<'EOF'
[Unit]
Description=wxsat live-pass telemetry relay (Pi wxsat-http -> /run/sdr-streams)
After=network-online.target

[Service]
Type=simple
User=radio
Group=radio
EnvironmentFile=/etc/radio-compute/wxsat.env
ExecStart=/usr/bin/python3 /opt/wxsat/wxsat_live_relay.py
Restart=always
RestartSec=10
Nice=10

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable wxsat-sync.timer wxsat-live-relay.service >/dev/null 2>&1 || true
systemctl restart wxsat-sync.timer wxsat-live-relay.service || true

# GALLERY: the tuner.env block above already disabled WXSAT_UPSTREAM, so
# radio.rg2.io/wxsat serves the rack captures wxsat-sync pulls + decodes
# (upcoming passes show at once; images fill in as passes land).
echo "    wxsat: sync.timer=$(systemctl is-active wxsat-sync.timer 2>/dev/null) live-relay=$(systemctl is-active wxsat-live-relay.service 2>/dev/null)"
%{ endif ~}

echo "==> provisioning complete (toolchain staged; no units, nothing started)"
echo "    csdr=$(command -v csdr || echo missing) nrsc5=$(command -v nrsc5 || echo missing) satdump=$(command -v satdump || echo missing)"
%{ for id, dev in devices ~}
echo "    device '${id}' -> ${dev.endpoint} (remote:driver=${dev.remote_driver}, ${dev.wire_format} @ ${dev.sample_rate})"
%{ endfor ~}
