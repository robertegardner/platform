#!/usr/bin/env bash
# Rendered by Terraform (templatefile), executed as root in the scanner-compute
# LXC. RE-RUN SAFE: source builds are guarded build-if-absent; platform CODE is
# always rewritten (put_managed); *.env tunables are written only if absent;
# registry-rendered envs are ALWAYS
# rewritten (they follow the device registry — that is the plug-and-play path
# for the Airspy R2: flip `present` in devices.json, re-apply, restart units).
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

echo "==> base packages (SoapyRemote client + gnuradio/gr-osmosdr + audio chain)"
apt-get update -qq
apt-get install -y -qq \
  soapysdr-tools soapysdr-module-remote python3-soapysdr \
  gnuradio gnuradio-dev gr-osmosdr \
  libhackrf-dev libitpp-dev libpcap-dev liborc-0.4-dev libsndfile1-dev \
  python3-numpy python3-waitress python3-requests python3-setuptools \
  ffmpeg sox liquidsoap \
  git cmake build-essential pkg-config curl

echo "==> verify gr-osmosdr carries the soapy plugin"
# This is the ONLY path to the remote source (no rtl_tcp fallback in V2; the
# Airspy R2 isn't RTL). Fail loudly if the distro build dropped it.
# NB: grep WITHOUT -q — under pipefail, grep -q exiting at first match can
# SIGPIPE the producer and fail the pipeline on a genuine match (bit us
# 2026-06-10: a correct soapy link reported FATAL).
OSMO_LIB="$(ldconfig -p | awk '/libgnuradio-osmosdr/ {print $NF; exit}')"
if [ -z "$OSMO_LIB" ] || ! ldd "$OSMO_LIB" | grep -i soapy >/dev/null; then
  echo "FATAL: gr-osmosdr has no SoapySDR support — op25 cannot reach the remote source"
  exit 1
fi
echo "    soapy plugin OK ($OSMO_LIB)"

echo "==> socket buffer headroom (informational)"
# net.core.rmem_max is host-global and read-only in an unprivileged LXC. The
# interim rtl-2838 stream (CU8 @ 2.4 Msps ~ 5 MB/s) fits the default; before
# high-rate phases (Airspy R2 at full rate, dx-R2 8 Msps into radio-compute)
# raise rmem_max/wmem_max on THEBEAST (host kernel) — see deployment_notes.md.
echo "    host net.core.rmem_max = $(sysctl -n net.core.rmem_max 2>/dev/null || echo 'unreadable')"

echo "==> scanner user + directories"
id -u scanner >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/scanner-compute --shell /usr/sbin/nologin scanner
mkdir -p /etc/scanner-compute /opt/scanner-compute /var/lib/scanner-compute
chown scanner:scanner /var/lib/scanner-compute

echo "==> registry-rendered source envs (ALWAYS rewritten — registry is the source of truth)"
%{ for id, dev in devices ~}
cat > /etc/scanner-compute/source-${id}.env <<'EOF'
# platform-managed (registry-rendered) — DO NOT hand-edit; terraform re-apply rewrites.
# Device '${id}' (${dev.role}) served from ${dev.endpoint}, wire ${dev.wire_format}.
# Bare driver=remote would open the server's first enumerable device — the
# explicit remote:driver selection below is load-bearing.
OSMOSDR_ARGS=soapy=0,driver=remote,remote=${dev.endpoint},remote:driver=${dev.remote_driver}
SOAPY_ARGS=driver=remote,remote=${dev.endpoint},remote:driver=${dev.remote_driver}
SAMPLE_RATE=${dev.sample_rate}
WIRE_FORMAT=${dev.wire_format}
EOF
echo "    wrote /etc/scanner-compute/source-${id}.env"
%{ endfor ~}

cat > /etc/scanner-compute/scanner.env <<'EOF'
# platform-managed (registry-rendered) — DO NOT hand-edit; terraform re-apply rewrites.
# The scanner-domain device the decode units bind to. When the Airspy R2 joins
# the registry this flips to it automatically (alphabetical preference is
# coincidence-proof: airspy-r2 sorts before rtl-2838).
ACTIVE_SOURCE=${active_source}
EOF
echo "    active scanner source: ${active_source}"

echo "==> Icecast publish env (written-if-absent; secret, mode 0600)"
if [ -f /etc/scanner-compute/icecast.env ]; then
  echo "    icecast.env exists - keeping it"
else
  cat > /etc/scanner-compute/icecast.env <<'EOF'
# Rack Icecast source-client credentials (same password as the Pi's Icecast by
# design — cutovers change only the host).
ICECAST_HOST=${icecast_host}
ICECAST_PORT=${icecast_port}
ICECAST_SOURCE_PASSWORD=${icecast_source_password}
EMS_MOUNT=/ems.mp3
EOF
  chmod 0600 /etc/scanner-compute/icecast.env
fi

echo "==> EMS transcription env (written-if-absent; carries the whisper token)"
# Captions the live rack op25 /ems.mp3 via the remote faster-whisper host
# (TRANSCRIBE_ALWAYS monitor mode). Keep-if-absent so a re-apply never clobbers a
# hand-set token. EMS_RECORDINGS_DIR points at a nonexistent path on purpose:
# op25 has no per-call recordings (that was SDRTrunk's job on the V1 Pi), so the
# call-watch loop must stay a no-op — pointing it at a real dir is what spun the
# Pi's CPU to 32%.
if [ -f /etc/scanner-compute/transcribe.env ]; then
  echo "    transcribe.env exists - keeping it"
else
  cat > /etc/scanner-compute/transcribe.env <<'EOF'
TRANSCRIBE_ENABLED=true
WHISPER_URL=http://gti-ai.srvr:8088
WHISPER_TOKEN=${whisper_token}
TRANSCRIBE_ALWAYS=false
TRANSCRIBE_MONITOR_URL=http://${icecast_host}:${icecast_port}/ems.mp3
TRANSCRIBE_CONTEXT=MOSWIN P25
TRANSCRIBE_WINDOW_SEC=8
TRANSCRIPTS_DIR=/var/lib/scanner-compute/transcripts
TRANSCRIBE_STATE_PATH=/run/scanner/transcribe.json
EMS_RECORDINGS_DIR=/var/lib/scanner-compute/_no_call_recordings
EOF
  chmod 0640 /etc/scanner-compute/transcribe.env
  chown root:scanner /etc/scanner-compute/transcribe.env
fi
# Per-call transcription moved to p25-archive (2026-10-02); the rolling 8 s
# window captions of /ems.mp3 are retired. Rollback: set it back to true.
TRANSCRIBE_MIGRATED=""
if grep '^TRANSCRIBE_ALWAYS=true' /etc/scanner-compute/transcribe.env >/dev/null; then
  sed -i 's/^TRANSCRIBE_ALWAYS=true/TRANSCRIBE_ALWAYS=false/' /etc/scanner-compute/transcribe.env
  TRANSCRIBE_MIGRATED=1
fi
install -d -o scanner -g scanner /var/lib/scanner-compute/transcripts

echo "==> op25 (boatbod) build-if-absent — slow on first run"
# Marker v2: set only after the installed python module imports (the first
# 2026-06-10 build configured before python3-setuptools was present, so cmake's
# distutils probe failed and the python install landed wrong — a bare
# "build completed" marker would have kept that broken tree forever).
if [ -f /opt/op25/.platform-built-v2 ]; then
  echo "    op25 already built - keeping it"
else
  rm -rf /opt/op25
  git clone --depth 1 --branch gr310 https://github.com/boatbod/op25.git /opt/op25
  cmake -S /opt/op25 -B /opt/op25/build -DCMAKE_BUILD_TYPE=Release
  cmake --build /opt/op25/build -j"$(nproc)"
  cmake --install /opt/op25/build
  ldconfig
  python3 -c "from gnuradio import op25, op25_repeater" \
    || { echo "FATAL: op25 python modules do not import after install"; exit 1; }
  touch /opt/op25/.platform-built-v2
fi

echo "==> op25 http console hardening (idempotent patch)"
# Upstream http_server.py calls sys.exit(1) on ANY malformed request — a
# proxy health-check or stray POST kills the web console while the decoder
# keeps running (bit us 2026-06-10: both UIs "waiting for data" behind NPM).
# Patch to log + answer 500 instead. Warn-only if upstream shape changed.
python3 - <<'PYEOF' || echo "    WARNING: http_server.py patch did not apply (upstream changed?)"
import sys
p = "/opt/op25/op25/gr-op25_repeater/apps/http_server.py"
s = open(p).read()
if "platform-patched" in s:
    print("    http_server.py already patched")
    sys.exit(0)
old = """    failed = False
    try:
        result = http_request(environ, start_response)
    except Exception:
        failed = True
        sys.stderr.write('application: request failed:\\n%s\\n' % traceback.format_exc())
        sys.exit(1)
    return result"""
new = """    # platform-patched: a malformed request must not kill the console
    # (upstream sys.exit(1) leaves the decoder running but the web UI dead).
    try:
        result = http_request(environ, start_response)
    except Exception:
        sys.stderr.write('application: request failed:\\n%s\\n' % traceback.format_exc())
        try:
            start_response('500 Internal Server Error', [('Content-type', 'text/plain')])
        except Exception:
            pass
        return [b'']
    return result"""
assert old in s
open(p, "w").write(s.replace(old, new, 1))
print("    http_server.py patched")
PYEOF

echo "==> MOSWIN P25 config (written-if-absent — hand-tuned on air, do not clobber)"
# Cape County MOSWIN, proven on air by the Pi SDRTrunk bring-up (2026-06):
# control channel 769.16875 MHz, NAC 0x1CC, system 0x1CE, WACN 0xBEE00,
# P25 Phase II, C4FM control modulation (CQPSK gives ~98% sync loss here).
if [ -f /opt/scanner-compute/moswin-trunk.tsv ]; then
  echo "    moswin-trunk.tsv exists - keeping it"
else
  printf '"%s"\t"%s"\t"%s"\t"%s"\t"%s"\t"%s"\t"%s"\t"%s"\t"%s"\n' \
    "Sysname" "Control Channel List" "Offset" "NAC" "Modulation" "TGID Tags File" "Whitelist" "Blacklist" "Center Frequency" \
    "MOSWIN Cape" "769.16875" "0" "0x1CC" "c4fm" "/opt/scanner-compute/moswin-tgid-tags.tsv" "" "" "" \
    > /opt/scanner-compute/moswin-trunk.tsv
fi

if [ -f /opt/scanner-compute/moswin-tgid-tags.tsv ]; then
  echo "    moswin-tgid-tags.tsv exists - keeping it"
else
  # Source of truth for labels: the Pi's /opt/scanner/p25/moswin_talkgroups.tsv
  # (RadioReference-seeded). Keep the two in sync by hand until scanner v2 owns it.
  cat > /opt/scanner-compute/moswin-tgid-tags.tsv <<'EOF'
4206	CGPD Events (Police)
4229	Jackson PD (Police)
4237	Sheriff / Law Disp (Police)
4242	Fire Paging (Fire)
4244	SEMO Univ Police (Police)
4246	Region E HSRT (Interop)
4249	Fire Dispatch (Fire)
4250	CGPD SWAT (Police)
EOF
fi

put_managed /opt/scanner-compute/run-op25.sh <<'EOF'
#!/usr/bin/env bash
# op25 trunk receiver — Cape County MOSWIN (P25 Phase II). Reads IQ from the
# LOCAL rtl_tcp bridge (rtltcp-bridge.service) on 127.0.0.1:1234, NOT directly
# from SoapyRemote. Why: op25's gr-osmosdr soapy-remote source cannot sustain a
# high-rate remote stream — the Airspy R2 at 2.5 Msps CS16 (~80 Mbps) stalls it
# after ~one buffer (it won't forward remote:prot=tcp to the stream, so the
# transport stays lossy UDP), and op25 won't trunk from a file source. The bridge
# tight-loops the R2 over SoapyRemote (forcing prot=tcp) and re-serves it as
# rtl_tcp CU8 (~40 Mbps, the profile op25 was happy with on the retired RTL);
# op25's SET_FREQ retunes propagate through it so trunk-following works.
# Gain is set SERVER-SIDE in the bridge (IQ_GAINS, /etc/scanner-compute/rtltcp-bridge.env).
# Platform-managed: always rewritten from the repo (edit the repo, not the box).
set -euo pipefail
. /etc/scanner-compute/scanner.env
. "/etc/scanner-compute/source-$ACTIVE_SOURCE.env"

cd /opt/op25/op25/gr-op25_repeater/apps
# -V -w (vocoder + UDP PCM out to 127.0.0.1:23456), NOT -U: -U additionally
# spawns op25's own UDP player, which BINDS the port that ems-stream's
# audio.py needs — a restart-order lottery (bit us 2026-06-10).
exec ./rx.py --nocrypt --args "rtl_tcp=127.0.0.1:1234" \
  -S "$SAMPLE_RATE" -q 0 -T /opt/scanner-compute/moswin-trunk.tsv \
  -2 -V -w -v 1 -l 'http:127.0.0.1:8080' \
  2>>/var/lib/scanner-compute/op25-stderr.log
EOF
chmod +x /opt/scanner-compute/run-op25.sh

echo "==> rtl_tcp bridge (remote Airspy R2 -> op25; managed script + keep-if-absent env)"
# The bridge that makes op25 work with the high-rate Airspy R2 (see run-op25.sh).
# Script is always rewritten from the repo; runtime knobs live in the env.
put_managed /opt/scanner-compute/rtltcp_bridge.py <<'PYEOF'
${rtltcp_bridge_py}
PYEOF
chmod +x /opt/scanner-compute/rtltcp_bridge.py
if [ -f /etc/scanner-compute/rtltcp-bridge.env ]; then
  echo "    rtltcp-bridge.env exists - keeping it"
else
  cat > /etc/scanner-compute/rtltcp-bridge.env <<'EOF'
# rtl_tcp bridge runtime knobs (hand-tunable; SOAPY_ARGS comes from the active
# source env via the unit's other EnvironmentFile). Airspy R2 gain elements are
# LNA/MIX/VGA (0-15). CU8_SHIFT scales CS16->CU8 (x>>shift +128); 8 = no clip.
# 2026-07-11: cut from 15/15/15 for the +~20dB LaNA now inline on the discone
# (no 4-way splitter yet). Adding the 4-way (-7dB) later -> nudge back up.
IQ_GAINS=LNA:3,MIX:9,VGA:9
CU8_SHIFT=8
RTLTCP_PORT=1234
IQ_FREQ=769168750
EOF
fi

echo "==> on-demand FM/AM monitor (the V1 tuner; preempts NOAA -> /scanner-atc.mp3)"
# monitor.service stops op25 + the bridge to free the R2, NFM/AM-demods one
# channel (monitor_stream.py — the wbfm_stream pattern, prot=tcp) per the runtime
# params scanner-api writes to /var/lib/scanner-compute/monitor.env, publishes
# /scanner-atc.mp3, and auto-returns to P25 after RuntimeMaxSec or on stop.
# (Supersedes the per-freq atc-listen@ template — clean it up on re-provision.)
systemctl stop 'atc-listen@*' 2>/dev/null || true
rm -f /etc/systemd/system/atc-listen@.service /etc/sudoers.d/scanner-atc \
      /opt/scanner-compute/atc-listen.sh /opt/scanner-compute/atc_stream.py \
      /etc/scanner-compute/atc.env
put_managed /opt/scanner-compute/monitor_stream.py <<'PYEOF'
${monitor_stream_py}
PYEOF
chmod +x /opt/scanner-compute/monitor_stream.py
put_managed /opt/scanner-compute/monitor-tune.sh <<'EOF'
#!/usr/bin/env bash
# On-demand FM/AM monitor: monitor_stream.py (R2) -> voice-band filter + denoise
# + compressor -> mp3 -> rack Icecast /scanner-atc.mp3. The compressor levels
# near/far aircraft (tens of dB apart on airband AM); threshold/makeup are
# linear (0.04 ~ -28 dB, 2 ~ +6 dB). MON_* (from monitor.env) + ICECAST_*
# (root-only icecast.env) are injected by the unit's EnvironmentFiles — do NOT
# source them here.
set -euo pipefail
exec bash -c "LD_LIBRARY_PATH=/usr/local/lib python3 /opt/scanner-compute/monitor_stream.py | \
  ffmpeg -hide_banner -loglevel error -f s16le -ar 12500 -ac 1 -i - \
    -af 'highpass=f=250,lowpass=f=2600,afftdn=nr=12:nf=-38,acompressor=threshold=0.04:ratio=4:attack=5:release=200:makeup=2' \
    -codec:a libmp3lame -b:a 32k -content_type audio/mpeg -ice_name 'Monitor' -f mp3 \
    icecast://source:$${ICECAST_SOURCE_PASSWORD}@$${ICECAST_HOST}:$${ICECAST_PORT}/scanner-atc.mp3"
EOF
chmod +x /opt/scanner-compute/monitor-tune.sh

cat > /etc/systemd/system/monitor.service <<'EOF'
[Unit]
Description=On-demand FM/AM monitor on the R2 (coordinator-managed -> /scanner-atc.mp3)
Conflicts=op25-ems.service rtltcp-bridge.service wx-on-r2.service
After=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
Environment=LD_LIBRARY_PATH=/usr/local/lib
EnvironmentFile=/etc/scanner-compute/icecast.env
EnvironmentFile=-/var/lib/scanner-compute/monitor.env
ExecStart=/opt/scanner-compute/monitor-tune.sh
Restart=on-failure
RestartSec=8
# A SoapyRemote client wedged in C ignores SIGTERM; don't wait 90s to SIGKILL.
TimeoutStopSec=10s
EOF
# NB: monitor.service no longer self-juggles op25 / auto-returns — the r2-mode
# coordinator (below) owns ALL R2 stop/start + the Pi source bounce. scanner-api's
# monitor_tune/stop delegate to r2-mode.sh (atc/noaa).

# scanner-api (User=scanner) writes monitor.env then restarts/stops the unit.
cat > /etc/sudoers.d/scanner-monitor <<'EOF'
scanner ALL=(root) NOPASSWD: /usr/bin/systemctl restart monitor.service, /usr/bin/systemctl stop monitor.service, /usr/bin/systemctl start monitor.service
EOF
chmod 0440 /etc/sudoers.d/scanner-monitor
visudo -cf /etc/sudoers.d/scanner-monitor >/dev/null || { echo "FATAL: bad scanner-monitor sudoers"; rm -f /etc/sudoers.d/scanner-monitor; exit 1; }

echo "==> R2-mode coordinator (NOAA 162.550 on the discone + single-authority switch)"
# The discone/R2 is single-tuner: NOAA / P25 / ATC are mutually exclusive.
# r2-mode.sh is the single authority — stop all R2 users, BOUNCE the Pi source
# fresh (it degrades on client switches: op25 runs deaf otherwise), then start the
# requested mode. wx-on-r2.service is NOAA (NFM 162.550 -> /wx.mp3) via the same
# monitor_stream the airband monitor uses. scanner-api exposes /api/r2/{state,mode}.
# NOTE (manual, not provisioned — security): the bounce SSHes .83 root -> the Pi as
# a FORCED-COMMAND key authorized only to `systemctl restart sdr-source@airspy-r2`
# (Pi ~rgardner/.ssh/authorized_keys + /etc/sudoers.d/r2-bounce on the Pi). Boot
# enablement (NOAA-default vs op25-default) is left as-is; flip deliberately.
put_managed /opt/scanner-compute/wx-on-r2.sh <<'E'
#!/usr/bin/env bash
# NOAA Weather Radio on the R2/discone -> rack Icecast /wx.mp3. SOAPY_ARGS/MON_*/
# ICECAST_* injected by the unit's env (Environment= + icecast.env).
set -euo pipefail
exec bash -c "LD_LIBRARY_PATH=/usr/local/lib python3 /opt/scanner-compute/monitor_stream.py | \
  ffmpeg -hide_banner -loglevel error -f s16le -ar 12500 -ac 1 -i - \
    -codec:a libmp3lame -b:a 24k -content_type audio/mpeg -ice_name 'NOAA WX (discone)' -f mp3 \
    icecast://source:$${ICECAST_SOURCE_PASSWORD}@$${ICECAST_HOST}:$${ICECAST_PORT}/wx.mp3"
E
chmod +x /opt/scanner-compute/wx-on-r2.sh
cat > /etc/systemd/system/wx-on-r2.service <<'E'
[Unit]
Description=NOAA Weather Radio on the R2/discone (NFM 162.550 -> /wx.mp3)
Conflicts=op25-ems.service rtltcp-bridge.service monitor.service
After=network-online.target
[Service]
Type=simple
User=scanner
Group=scanner
Environment=SOAPY_ARGS=driver=remote,remote=tcp://radio.srvr:55003,remote:driver=airspy
Environment=MON_FREQ=162550000
Environment=MON_MODE=nfm
Environment=MON_GAINS=LNA:4,MIX:10,VGA:10
Environment=MON_SQUELCH=0.0001
EnvironmentFile=/etc/scanner-compute/icecast.env
ExecStart=/opt/scanner-compute/wx-on-r2.sh
Restart=always
RestartSec=8
[Install]
WantedBy=multi-user.target
E
# r2_mode.sh, platform-owned (ALWAYS rewritten since 2026-10-02): stop-all ->
# Pi source bounce -> start, plus r2-state.json / r2-history.jsonl for
# r2-return and the P25 archive coverage strip, flock-serialized. scanner-api
# writes r2-latch.json before calling it (sudoers args unchanged).
# Atomic replace (write .new, mv over): bash reads a script incrementally, so
# an in-place rewrite under a running switch resumes at a byte offset in the
# new text.
cat > /opt/scanner-compute/r2-mode.sh.new <<'R2MODEEOF'
${r2_mode_sh}
R2MODEEOF
chmod +x /opt/scanner-compute/r2-mode.sh.new
mv -f /opt/scanner-compute/r2-mode.sh.new /opt/scanner-compute/r2-mode.sh
cat > /etc/sudoers.d/scanner-r2mode <<'E'
scanner ALL=(root) NOPASSWD: /opt/scanner-compute/r2-mode.sh noaa, /opt/scanner-compute/r2-mode.sh p25, /opt/scanner-compute/r2-mode.sh atc, /opt/scanner-compute/r2-mode.sh acars, /opt/scanner-compute/r2-mode.sh vdl2
E
chmod 0440 /etc/sudoers.d/scanner-r2mode
visudo -cf /etc/sudoers.d/scanner-r2mode >/dev/null || { echo "FATAL: bad scanner-r2mode sudoers"; rm -f /etc/sudoers.d/scanner-r2mode; exit 1; }
systemctl daemon-reload

echo "==> AIS (AIS-catcher, STANDALONE 24/7 on the dedicated indoor RTL v4)"
# AIS 161.975/162.025 decode off the sdr-indoor LXC's serial-pinned rtl_tcp
# (registry rtl-v4-ais, tcp://192.168.6.90:1234) — independent of the discone
# coordinator since 2026-07-04 (the old ais-on-r2 mode is retired; rollback =
# point ais.env back at the local rtltcp-bridge @2.5M and re-add the mode).
# Web UI/map on :8100. Community feed (aiscatcher.org) is ON by policy (user
# 2026-07-04) and env-tunable — AIS-catcher DEFAULTS it on, so -X is passed
# explicitly to keep the env authoritative. The live env carries the user's
# sharing key + station coords (keep-if-absent protects them). QUOTE every
# value in this SOURCED env — an unquoted space/paren executes as a command.
if ! command -v AIS-catcher >/dev/null 2>&1; then
  echo "    building AIS-catcher (source, install-if-absent)"
  apt-get install -y -qq git make g++ cmake pkg-config libssl-dev zlib1g-dev \
    libsoxr-dev libusb-1.0-0-dev >/dev/null
  [ -d /opt/ais-catcher-src ] || git clone --depth 1 \
    https://github.com/jvde-github/AIS-catcher.git /opt/ais-catcher-src >/dev/null
  mkdir -p /opt/ais-catcher-src/build
  (cd /opt/ais-catcher-src/build && cmake .. -DCMAKE_BUILD_TYPE=Release >/dev/null \
    && make -j"$(nproc)" >/dev/null && make install >/dev/null)
  command -v AIS-catcher >/dev/null || { echo "FATAL: AIS-catcher build failed"; exit 1; }
else
  echo "    AIS-catcher present - keeping it"
fi

if [ -f /etc/scanner-compute/ais.env ]; then
  echo "    ais.env exists - keeping it"
else
  cat > /etc/scanner-compute/ais.env <<'E'
# AIS decode settings (SOURCED by bash — quote anything with spaces/parens).
# Default input = the indoor RTL v4's rtl_tcp on sdr-indoor. Station lat/lon
# center the web-UI map. AIS_COMMUNITY_SHARE: on / off / <aiscatcher.org key>.
#
# AIS_INPUT_MODE: rtltcp (read a remote rtl_tcp SDR at AIS_SOURCE_*) or udp
# (ingest already-decoded NMEA over UDP — e.g. AIS-catcher running ON goes.srvr
# for the 2026-07 outdoor-whip trial, so raw IQ never crosses goes.srvr's flaky
# wireless bridge). In udp mode AIS_SOURCE_* are ignored: this box only
# aggregates the remote NMEA, feeds the community map, and serves the web UI.
AIS_INPUT_MODE=rtltcp
AIS_SOURCE_HOST=radio.srvr
AIS_SOURCE_PORT=1234
AIS_SOURCE_RATE=1536000
AIS_UDP_BIND=0.0.0.0
AIS_UDP_PORT=10110
AIS_WEB_PORT=8100
AIS_STATION_NAME="Cape Girardeau (RTL v4 @ attic)"
AIS_LAT=
AIS_LON=
AIS_COMMUNITY_SHARE=on
# UDP NMEA relay to the shipfeeder container on the adsb-feeder LXC (multi-
# service fan-out, see modules/adsb-feeder). Set AIS_RELAY_HOST empty to
# disable. Defaults (unset) = relay ON to 192.168.6.86:10110.
AIS_RELAY_HOST=192.168.6.86
AIS_RELAY_PORT=10110
E
  chmod 640 /etc/scanner-compute/ais.env
fi

put_managed /opt/scanner-compute/ais.sh <<'E'
#!/usr/bin/env bash
set -euo pipefail
. /etc/scanner-compute/ais.env
if [ "$${AIS_INPUT_MODE:-rtltcp}" = udp ]; then
  # Decode happens upstream (AIS-catcher on the receiver Pi); ingest its NMEA.
  IN=(-x "$${AIS_UDP_BIND:-0.0.0.0}" "$${AIS_UDP_PORT:-10110}")
else
  IN=(-t "$AIS_SOURCE_HOST" "$AIS_SOURCE_PORT" -s "$AIS_SOURCE_RATE")
fi
# Relay decoded NMEA to shipfeeder on the adsb-feeder LXC (fire-and-forget
# UDP; .86 down never affects local decode). `-` default (not `:-`) so an
# explicitly EMPTY AIS_RELAY_HOST disables the relay, while a live ais.env
# that predates the var still relays.
RELAY_HOST="$${AIS_RELAY_HOST-192.168.6.86}"
# NB: the -u relay clause must come LAST — LAT/LON/STATION are -N block
# sub-settings, and an interposed -u swallows them ("unknown option: lat").
exec AIS-catcher "$${IN[@]}" \
  -X "$${AIS_COMMUNITY_SHARE:-off}" -N "$AIS_WEB_PORT" \
  $${AIS_LAT:+LAT $AIS_LAT} $${AIS_LON:+LON $AIS_LON} \
  STATION "$${AIS_STATION_NAME:-Cape Girardeau}" \
  $${RELAY_HOST:+-u "$RELAY_HOST" "$${AIS_RELAY_PORT:-10110}"}
E
chmod +x /opt/scanner-compute/ais.sh

cat > /etc/systemd/system/ais.service <<'E'
[Unit]
StartLimitIntervalSec=0
Description=AIS decode (dedicated indoor RTL v4 via sdr-indoor rtl_tcp) — web UI :8100
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
ExecStart=/opt/scanner-compute/ais.sh
Restart=always
RestartSec=10s
[Install]
WantedBy=multi-user.target
E
systemctl daemon-reload
systemctl enable ais.service >/dev/null 2>&1
systemctl restart ais.service || true
echo "    ais.service enabled+restarted (24/7, source tcp://radio.srvr:1234)"

# --- AIS stall watchdog ------------------------------------------------------
# The attic rtl_tcp source (rtltcp@rtl-v4-ais-attic on radio.srvr) keeps a STALE
# USB handle when its dongle re-enumerates (hub reseat/glitch/re-apply): still
# "active", but 0 samples -> AIS-catcher loops "receive error 110 / Reconnecting"
# and never self-recovers (2026-07-11: AIS dark ~5h). ais-watch detects that
# error storm (a quiet-but-healthy decoder logs nothing) and runs the documented
# recovery: bounce the Pi source via a scoped forced-command key, then restart
# ais.service. NEEDS a one-time key authorised on rgardner@radio.srvr (printed
# below on first run) locked to `systemctl restart rtltcp@rtl-v4-ais-attic`.
if [ ! -f /root/.ssh/id_ais_bounce ]; then
  install -d -m 0700 /root/.ssh
  ssh-keygen -t ed25519 -N "" -C "ais-bounce@scanner-compute" -f /root/.ssh/id_ais_bounce >/dev/null
  echo "    ONE-TIME: on rgardner@radio.srvr add to ~/.ssh/authorized_keys (forced command):"
  echo "      command=\"sudo /usr/bin/systemctl restart rtltcp@rtl-v4-ais-attic\",restrict,from=\"$(hostname -I | awk '{print $1}')\" $(cat /root/.ssh/id_ais_bounce.pub)"
fi

put_managed /opt/scanner-compute/ais-watch.sh <<'AISWATCHEOF'
${ais_watch_sh}
AISWATCHEOF
chmod +x /opt/scanner-compute/ais-watch.sh

cat > /etc/systemd/system/ais-watch.service <<'E'
[Unit]
Description=AIS stall watchdog — bounce the attic rtl_tcp source + restart AIS-catcher
After=ais.service

[Service]
Type=oneshot
ExecStart=/opt/scanner-compute/ais-watch.sh
E

cat > /etc/systemd/system/ais-watch.timer <<'E'
[Unit]
Description=Run the AIS stall watchdog every 2 min

[Timer]
OnBootSec=90s
OnUnitActiveSec=120s
AccuracySec=15s

[Install]
WantedBy=timers.target
E
systemctl daemon-reload
systemctl enable ais-watch.timer >/dev/null 2>&1
systemctl restart ais-watch.timer || true
echo "    ais-watch.timer: $(systemctl is-active ais-watch.timer)"

echo "==> ACARS (acarsdec, discone/R2 direct SoapyRemote, coordinator mode 'acars')"
# acarsdec (airframesio fork) decodes the 4 US ACARS channels in one 2.5 Msps
# R2 slice (-m 200 = 12500*200), reading the remote R2 DIRECTLY over SoapyRemote.
# soapy.c is OVERWRITTEN with the platform-patched copy (repo
# acarsdec-soapy.c) which (a) forces remote:prot=tcp as a STREAM arg — the
# rx_fm garble lesson — and (b) retries readStream 0/TIMEOUT/OVERFLOW instead
# of dying: SoapyRemote returns instant 0-reads (thousands) until the first
# datagram lands, which upstream treats as fatal. MUST run with
# LD_LIBRARY_PATH=/usr/local/lib (source-built SoapySDR, matches the Pi server).
if ! command -v acarsdec >/dev/null 2>&1; then
  echo "    building acarsdec (source, install-if-absent)"
  apt-get install -y -qq git make gcc cmake pkg-config libusb-1.0-0-dev libsndfile1-dev >/dev/null
  [ -d /opt/acarsdec-src ] || git clone --depth 1 \
    https://github.com/airframesio/acarsdec.git /opt/acarsdec-src >/dev/null
fi
# Always lay down the patched soapy.c (idempotent; provisioner-owned file).
if [ -d /opt/acarsdec-src ]; then
  cat > /opt/acarsdec-src/soapy.c <<'ACARSSOAPYEOF'
${acarsdec_soapy_c}
ACARSSOAPYEOF
fi
if ! command -v acarsdec >/dev/null 2>&1; then
  mkdir -p /opt/acarsdec-src/build
  (cd /opt/acarsdec-src/build && cmake .. -Dsoapy=ON -DCMAKE_BUILD_TYPE=Release >/dev/null \
    && make -j"$(nproc)" >/dev/null && install -m755 acarsdec /usr/local/bin/)
  command -v acarsdec >/dev/null || { echo "FATAL: acarsdec build failed"; exit 1; }
else
  echo "    acarsdec present - keeping it"
fi

if [ -f /etc/scanner-compute/acars.env ]; then
  echo "    acars.env exists - keeping it"
else
  cat > /etc/scanner-compute/acars.env <<'E'
# ACARS decode settings (acarsdec on the discone/R2, coordinator mode 'acars').
# Frequencies in MHz; one 2.5 Msps slice must cover all (max span ~2.4 MHz).
# ACARS_GAIN: overall dB into the R2 (distributed over LNA/MIX/VGA); -10 = AGC
# (avoid: untested against this SoapyAirspy build). JSON goes to the LOCAL
# ACARS Hub on the adsb-feeder LXC (acars.rg2.io), which displays + relays
# upstream to airframes.io — set ACARS_STATION_ID (airframes id) so the relay
# attributes frames; leave ACARS_JSON_HOST empty to disable output entirely.
ACARS_FREQS="130.025 130.450 131.125 131.550"
ACARS_GAIN=26
ACARS_RATE_MULT=200
ACARS_STATION_ID=
ACARS_JSON_HOST=192.168.6.86
ACARS_JSON_PORT=5550
E
  chmod 640 /etc/scanner-compute/acars.env
fi

put_managed /opt/scanner-compute/acars-on-r2.sh <<'E'
#!/usr/bin/env bash
set -euo pipefail
. /etc/scanner-compute/source-airspy-r2.env   # SOAPY_ARGS (registry-rendered)
. /etc/scanner-compute/acars.env
FEED_ARGS=""
[ -n "$${ACARS_STATION_ID:-}" ] && FEED_ARGS="-i $${ACARS_STATION_ID}"
[ -n "$${ACARS_JSON_HOST:-}" ] && FEED_ARGS="$FEED_ARGS -j $${ACARS_JSON_HOST}:$${ACARS_JSON_PORT}"
exec env LD_LIBRARY_PATH=/usr/local/lib acarsdec \
  -m "$${ACARS_RATE_MULT}" -g "$${ACARS_GAIN}" $${FEED_ARGS} \
  -d "$${SOAPY_ARGS}" $${ACARS_FREQS}
E
chmod +x /opt/scanner-compute/acars-on-r2.sh

cat > /etc/systemd/system/acars-on-r2.service <<'E'
[Unit]
StartLimitIntervalSec=0
Description=ACARS decode on the discone/R2 (acarsdec, 4-channel, coordinator-managed)
After=network-online.target
[Service]
Type=simple
ExecStart=/opt/scanner-compute/acars-on-r2.sh
Restart=always
RestartSec=10s
# A SoapyRemote client wedged in C ignores SIGTERM; don't wait 90s to SIGKILL.
TimeoutStopSec=10s
[Install]
WantedBy=multi-user.target
E
systemctl daemon-reload

echo "==> VDL Mode 2 (dumpvdl2 + resampling feeder, coordinator mode 'vdl2')"
# dumpvdl2 needs an integer multiple of 105 kHz (--oversample 20 = 2.1 Msps);
# the Airspy R2 only does 2.5/10 Msps — no legal overlap. vdl2_feed.py reads
# the remote R2 at 2.5M (forced-TCP SoapyRemote) and polyphase-resamples
# x21/25 to 2.1M CS16 on stdout for `dumpvdl2 --iq-file -` (bit-exact vs a
# one-shot resample; scipy upfirdn with carried history). JSON goes to the
# ACARS Hub's VDLM port (.86:5555, ENABLE_VDLM=external), which relays
# upstream to airframes.io. NB the format string is S16_LE — dumpvdl2's help
# says S16LE but its parser wants the underscore.
if ! command -v dumpvdl2 >/dev/null 2>&1; then
  echo "    building libacars + dumpvdl2 (source, install-if-absent)"
  apt-get install -y -qq libglib2.0-dev libsqlite3-dev zlib1g-dev python3-scipy >/dev/null
  [ -d /opt/libacars ] || git clone --depth 1 https://github.com/szpajder/libacars.git /opt/libacars >/dev/null
  cmake -S /opt/libacars -B /opt/libacars/build -DCMAKE_BUILD_TYPE=Release >/dev/null
  make -C /opt/libacars/build -j"$(nproc)" >/dev/null && make -C /opt/libacars/build install >/dev/null && ldconfig
  [ -d /opt/dumpvdl2 ] || git clone --depth 1 https://github.com/szpajder/dumpvdl2.git /opt/dumpvdl2 >/dev/null
  cmake -S /opt/dumpvdl2 -B /opt/dumpvdl2/build -DCMAKE_BUILD_TYPE=Release >/dev/null
  make -C /opt/dumpvdl2/build -j"$(nproc)" >/dev/null && make -C /opt/dumpvdl2/build install >/dev/null
  command -v dumpvdl2 >/dev/null || { echo "FATAL: dumpvdl2 build failed"; exit 1; }
else
  echo "    dumpvdl2 present - keeping it"
  python3 -c 'import scipy' 2>/dev/null || apt-get install -y -qq python3-scipy >/dev/null
fi

# Provisioner-owned feeder code (always rewritten, like rtltcp_bridge.py).
cat > /opt/scanner-compute/vdl2_feed.py <<'PYEOF'
${vdl2_feed_py}
PYEOF

if [ -f /etc/scanner-compute/vdl2.env ]; then
  echo "    vdl2.env exists - keeping it"
else
  cat > /etc/scanner-compute/vdl2.env <<'E'
# VDL Mode 2 decode settings (SOURCED by bash — quote multi-word values).
# All four US channels fit one 2.1 Msps window around VDL2_CENTER.
VDL2_CENTER=136812500
VDL2_FREQS="136975000 136650000 136800000 136925000"
VDL2_GAINS=LNA:4,MIX:10,VGA:10
VDL2_STATION_ID=
VDL2_JSON_HOST=192.168.6.86
VDL2_JSON_PORT=5555
E
  chmod 640 /etc/scanner-compute/vdl2.env
fi

put_managed /opt/scanner-compute/vdl2-on-r2.sh <<'E'
#!/usr/bin/env bash
set -euo pipefail
. /etc/scanner-compute/vdl2.env
export VDL2_CENTER VDL2_GAINS
exec bash -c "LD_LIBRARY_PATH=/usr/local/lib python3 /opt/scanner-compute/vdl2_feed.py | \
  dumpvdl2 --iq-file - --sample-format S16_LE --oversample 20 \
    --centerfreq $${VDL2_CENTER} $${VDL2_STATION_ID:+--station-id $${VDL2_STATION_ID}} \
    --output decoded:json:udp:address=$${VDL2_JSON_HOST},port=$${VDL2_JSON_PORT} \
    $${VDL2_FREQS}"
E
chmod +x /opt/scanner-compute/vdl2-on-r2.sh

cat > /etc/systemd/system/vdl2-on-r2.service <<'E'
[Unit]
StartLimitIntervalSec=0
Description=VDL Mode 2 decode on the discone/R2 (dumpvdl2 via 2.1M resampling feed)
After=network-online.target
[Service]
Type=simple
ExecStart=/opt/scanner-compute/vdl2-on-r2.sh
Restart=always
RestartSec=10s
# A SoapyRemote client wedged in C ignores SIGTERM; don't wait 90s to SIGKILL.
TimeoutStopSec=10s
[Install]
WantedBy=multi-user.target
E
systemctl daemon-reload

# Liquidsoap, NOT bare ffmpeg: op25 emits UDP PCM only DURING calls, so a
# plain ffmpeg chain stalls between calls and Icecast drops the source
# (proven 2026-06-10). audio.py bridges the UDP audio to stdout and mksafe
# inserts silence, so the mount stays up. Based on op25's
# example_liquidsoap_V2.2.4-2 (matches noble's liquidsoap 2.2.4).
put_managed /opt/scanner-compute/ems.liq <<'EOF'
#!/usr/bin/liquidsoap
# EMS audio publish: op25 UDP PCM -> rack Icecast /ems.mp3 (platform-managed,
# always rewritten). Password arrives via the unit EnvironmentFile.

settings.log.stdout.set(true)
settings.log.file.set(false)
settings.log.level.set(2)
settings.frame.audio.size.set(8000)

input = input.external.rawaudio(buffer=0.25, channels=2, samplerate=8000,
  restart_on_error=false,
  "python3 /opt/op25/op25/gr-op25_repeater/apps/audio.py -u 23460 -x 1.35 -s")

input = compress(input, attack = 2.0, gain = 0.0, knee = 13.0, ratio = 2.0, release = 12.3, threshold = -18.0)
input = normalize(input, gain_max = 6.0, gain_min = -6.0, target = -16.0, threshold = -65.0)
input_safe = mksafe(input)

output.icecast(%mp3(bitrate=32, samplerate=22050, stereo=true, internal_quality=0),
  description="Cape County MOSWIN (op25)", genre="Public Safety", url="",
  fallible=false, host="${icecast_host}", port=${icecast_port}, mount="/ems.mp3",
  name="MOSWIN All",
  password=environment.get(default="", "ICECAST_SOURCE_PASSWORD"),
  input_safe)
EOF
chown scanner:scanner /opt/scanner-compute/ems.liq
# p25-recorder owns op25's audio ports (23456/23457) and forwards to
# 23460/23461; audio.py binds P and P+1. Migrate a hand-kept ems.liq in place.
EMS_LIQ_MIGRATED=""
if grep -E -- '-u[[:space:]]*23456([^0-9]|$)' /opt/scanner-compute/ems.liq >/dev/null; then
  sed -E -i 's/-u([[:space:]]*)23456([^0-9]|$)/-u\123460\2/' /opt/scanner-compute/ems.liq
  EMS_LIQ_MIGRATED=1
  echo "    ems.liq: audio.py moved to :23460 (p25-recorder tap)"
fi
# Never leave a port race for the next boot: audio.py on :23456 would fight
# p25-recorder for op25's audio port. Fail the provision loudly instead.
if grep -E -- '-u[[:space:]]*23456([^0-9]|$)' /opt/scanner-compute/ems.liq >/dev/null; then
  echo "FATAL: /opt/scanner-compute/ems.liq still binds -u 23456 (p25-recorder owns it); edit it to -u 23460"
  exit 1
fi
# /ems-filtered.mp3: p25-recorder's live-filter delay line (:23462/3) ->
# liquidsoap -> rack Icecast (spec 2026-10-07). Always rewritten, like ems.liq.
put_managed /opt/scanner-compute/ems-filtered.liq <<'EOF'
#!/usr/bin/liquidsoap
# Filtered EMS publish: p25-recorder delay line (:23462/3) -> rack Icecast
# /ems-filtered.mp3 (platform-managed, always rewritten). Filter lives in
# /var/lib/p25-archive/live_filter.json (edit at ems.rg2.io, P25 -> Filtered).

settings.log.stdout.set(true)
settings.log.file.set(false)
settings.log.level.set(2)
settings.frame.audio.size.set(8000)

input = input.external.rawaudio(buffer=0.25, channels=2, samplerate=8000,
  restart_on_error=false,
  "python3 /opt/op25/op25/gr-op25_repeater/apps/audio.py -u 23462 -x 1.35 -s")

input = compress(input, attack = 2.0, gain = 0.0, knee = 13.0, ratio = 2.0, release = 12.3, threshold = -18.0)
input = normalize(input, gain_max = 6.0, gain_min = -6.0, target = -16.0, threshold = -65.0)
input_safe = mksafe(input)

output.icecast(%mp3(bitrate=32, samplerate=22050, stereo=true, internal_quality=0),
  description="Cape County MOSWIN (op25) - live talkgroup filter", genre="Public Safety", url="",
  fallible=false, host="${icecast_host}", port=${icecast_port}, mount="/ems-filtered.mp3",
  name="MOSWIN Filtered",
  password=environment.get(default="", "ICECAST_SOURCE_PASSWORD"),
  input_safe)
EOF
chown scanner:scanner /opt/scanner-compute/ems-filtered.liq

echo "==> scanner-api env (platform-managed — ALWAYS rewritten)"
# The V1-contract REST bridge for the Android app / V1 clients (:8081, fed by
# op25's http terminal). App CODE (scanner_api.py) lives in ./app and ships
# with `make deploy-scanner` (two-cadence) — this lays down only the env + unit.
cat > /etc/scanner-compute/scanner-api.env <<'EOF'
# platform-managed — DO NOT hand-edit; terraform re-apply rewrites.
OP25_TERMINAL_URL=http://127.0.0.1:8080
API_PORT=8081
TGID_TAGS=/opt/scanner-compute/moswin-tgid-tags.tsv
EVENTS_PATH=/var/lib/scanner-compute/call-events.jsonl
# EMS transcripts surfaced by /api/transcribe + /api/transcript (must match
# scanner-transcribe's transcribe.env).
TRANSCRIPTS_DIR=/var/lib/scanner-compute/transcripts
TRANSCRIBE_STATE_PATH=/run/scanner/transcribe.json
# Reverse proxies allowed to assert X-Real-IP / X-authentik-* headers (NPMplus + radio-compute gateway).
TRUSTED_PROXIES=127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,192.168.40.49/32,192.168.6.84/32
EOF

echo "==> systemd units (laid down + reloaded; enable/start happens at cutover)"
cat > /etc/systemd/system/scanner-api.service <<'EOF'
[Unit]
Description=scanner-api: V1-contract REST bridge (op25 terminal -> :8081)
After=network-online.target op25-ems.service
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=scanner
Group=scanner
WorkingDirectory=/var/lib/scanner-compute
EnvironmentFile=/etc/scanner-compute/scanner-api.env
ExecStart=/usr/bin/python3 /opt/scanner-compute/scanner_api.py
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

# EMS transcription orchestrator (Whisper captions of the live /ems.mp3). App
# CODE (transcribe.py) lives in ./app and ships with `make deploy-scanner` (two-cadence);
# this lays down only the unit. Monitor-only on the rack (no SDRTrunk recordings).
cat > /etc/systemd/system/scanner-transcribe.service <<'EOF'
[Unit]
Description=Scanner transcription orchestrator (Whisper captions of the rack op25 /ems.mp3)
After=network-online.target ems-stream.service
Wants=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
WorkingDirectory=/opt/scanner-compute
EnvironmentFile=/etc/scanner-compute/transcribe.env
RuntimeDirectory=scanner
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
ExecStart=/usr/bin/python3 /opt/scanner-compute/transcribe.py
Restart=always
RestartSec=10s

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/op25-ems.service <<'EOF'
[Unit]
Description=op25 P25 trunk receiver (Cape County MOSWIN, remote source)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=scanner
Group=scanner
WorkingDirectory=/var/lib/scanner-compute
# SIGINT + settle: killing the SoapyRemote client mid-stream wedges the
# server-side device session (same pattern as the dx-R2/FM side) — rx.py
# tears down cleanly on SIGINT; the pre-start sleep lets the server finish
# releasing the dongle before the reopen.
KillSignal=SIGINT
TimeoutStopSec=15
ExecStartPre=/bin/sleep 2
ExecStart=/opt/scanner-compute/run-op25.sh
Restart=on-failure
RestartSec=10s

[Install]
WantedBy=multi-user.target
EOF

# rtl_tcp bridge: tight-loop SoapySDR reader (remote Airspy R2, prot=tcp) re-served
# to op25 as rtl_tcp CU8 (see run-op25.sh for why op25's own soapy-remote source
# can't read the R2). SOAPY_ARGS comes from the active source env; gain/port/shift
# from rtltcp-bridge.env. Runs as scanner (same as op25-ems).
cat > /etc/systemd/system/rtltcp-bridge.service <<'EOF'
[Unit]
Description=rtl_tcp bridge: remote Airspy R2 -> op25 (tight-loop SoapySDR reader, prot=tcp)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
Environment=LD_LIBRARY_PATH=/usr/local/lib
EnvironmentFile=/etc/scanner-compute/source-${active_source}.env
EnvironmentFile=/etc/scanner-compute/rtltcp-bridge.env
ExecStart=/usr/bin/python3 /opt/scanner-compute/rtltcp_bridge.py
Restart=on-failure
RestartSec=3s
# A SoapyRemote client wedged in C ignores SIGTERM; don't wait 90s to SIGKILL.
TimeoutStopSec=10s
# The bridge pings only while samples flow (or no client is attached). A remote
# reset can wedge SoapyRemote's readStream inside C++; the pings stop and systemd
# kills + restarts it. op25-watch then rebuilds the chain (r2-mode.sh p25).
WatchdogSec=30s
NotifyAccess=main

[Install]
WantedBy=multi-user.target
EOF

# op25 requires the bridge up first. A drop-in (not an edit) so it survives the
# op25-ems.service rewrite above on every re-apply. Requires= propagates the
# bridge's stall-exit auto-restart to op25 (verified on systemd 255, 2026-10-02:
# Pi source killed -> both back + decoding in ~21s), so op25 reconnects to the
# fresh bridge. Not BindsTo: that would stop op25 cleanly and make a dead chain
# look like a deliberate r2-mode switch to op25-watch (the backstop).
mkdir -p /etc/systemd/system/op25-ems.service.d
cat > /etc/systemd/system/op25-ems.service.d/10-rtltcp.conf <<'EOF'
[Unit]
After=rtltcp-bridge.service
Requires=rtltcp-bridge.service
EOF

cat > /etc/systemd/system/ems-stream.service <<'EOF'
[Unit]
Description=EMS audio publish: op25 UDP PCM -> rack Icecast /ems.mp3
After=op25-ems.service p25-recorder.service
Wants=op25-ems.service p25-recorder.service

[Service]
Type=simple
User=scanner
Group=scanner
# EnvironmentFile injects the Icecast password (icecast.env is root-readable
# only — the script/liq must NOT try to read it itself as the scanner user).
EnvironmentFile=/etc/scanner-compute/icecast.env
ExecStart=/usr/bin/liquidsoap /opt/scanner-compute/ems.liq
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/ems-filtered.service <<'EOF'
[Unit]
Description=Filtered EMS publish: p25-recorder live-filter delay line -> rack Icecast /ems-filtered.mp3
After=p25-recorder.service
Wants=p25-recorder.service

[Service]
Type=simple
User=scanner
Group=scanner
EnvironmentFile=/etc/scanner-compute/icecast.env
ExecStart=/usr/bin/liquidsoap /opt/scanner-compute/ems-filtered.liq
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

# Decode-starvation watchdog (op25_watch.sh, platform-owned — always rewritten).
# Every unit stays active and /ems.mp3 stays up (mksafe silence) when the chain
# starves, so it keys on op25's own TSBK counter and recovers via r2-mode.sh p25
# (fresh source bounce). See the script header for the 2026-09-29 incident.
cat > /opt/scanner-compute/op25-watch.sh <<'OP25WATCHEOF'
${op25_watch_sh}
OP25WATCHEOF
chmod +x /opt/scanner-compute/op25-watch.sh

cat > /etc/systemd/system/op25-watch.service <<'EOF'
[Unit]
Description=op25 decode watchdog (r2-mode p25 on frozen TSBKs / failed chain)

[Service]
Type=oneshot
ExecStart=/opt/scanner-compute/op25-watch.sh
EOF

cat > /etc/systemd/system/op25-watch.timer <<'EOF'
[Unit]
Description=Run the op25 decode watchdog every minute

[Timer]
OnBootSec=3min
OnUnitActiveSec=1min

[Install]
WantedBy=timers.target
EOF
# Enabled at boot and never stopped (2026-11-20): it used to be started only by
# `r2-mode.sh p25`, so a chain that came up any other way ran unwatched (P25 dark
# 5 days, 2026-11-15). It stands down by itself while another mode is running.
systemctl daemon-reload
systemctl enable op25-watch.timer >/dev/null 2>&1
systemctl restart op25-watch.timer || true
echo "    op25-watch.timer: $(systemctl is-active op25-watch.timer)"

# Dead-stream watchdog for the on-demand discone modes (atc/acars/vdl2) —
# r2_watch.sh, platform-owned (always rewritten). A Pi source reset can wedge a
# SoapyRemote client inside the C++ library with no output signal to watch
# (mksafe / UDP); its CLOSE-WAIT socket to the source port gives it away ->
# r2-mode.sh <mode>. P25 is left to the bridge + op25-watch. ENABLED at boot
# (unlike op25-watch): it is a no-op unless a discone mode is running/failed.
cat > /opt/scanner-compute/r2-watch.sh <<'R2WATCHEOF'
${r2_watch_sh}
R2WATCHEOF
chmod +x /opt/scanner-compute/r2-watch.sh

cat > /etc/systemd/system/r2-watch.service <<'EOF'
[Unit]
Description=discone dead-stream watchdog (r2-mode on CLOSE-WAIT to the R2 source)

[Service]
Type=oneshot
ExecStart=/opt/scanner-compute/r2-watch.sh
EOF

cat > /etc/systemd/system/r2-watch.timer <<'EOF'
[Unit]
Description=Run the discone dead-stream watchdog every minute

[Timer]
OnBootSec=3min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable r2-watch.timer >/dev/null 2>&1
systemctl restart r2-watch.timer || true
echo "    r2-watch.timer: $(systemctl is-active r2-watch.timer)"

echo "==> P25 archive (recorder tap + continuous + archive/timeline + auto-return)"
# op25 -> p25-recorder (:23456/7, forwards to liquidsoap :23460/1 FIRST) ->
# per-call clips; p25-continuous segments /ems.mp3; p25-archive transcribes,
# prunes (7 d clips / 48 h continuous / 4 GB cap) and serves the timeline on
# 127.0.0.1:8083, proxied by scanner-api at ems.rg2.io/archive. All code is
# platform-owned (always rewritten). Spec:
# docs/superpowers/specs/2026-10-02-p25-archive-timeline-design.md
install -d -o scanner -g scanner -m 0750 /var/lib/p25-archive
install -d -o scanner -g scanner -m 0750 /var/lib/p25-archive/clips /var/lib/p25-archive/continuous /var/lib/p25-archive/incidents
cat > /opt/scanner-compute/p25_db.py <<'P25DBEOF'
${p25_db_py}
P25DBEOF
cat > /opt/scanner-compute/p25_recorder.py <<'P25RECEOF'
${p25_recorder_py}
P25RECEOF
cat > /opt/scanner-compute/p25_archive.py <<'P25ARCHEOF'
${p25_archive_py}
P25ARCHEOF
cat > /opt/scanner-compute/live_filter.py <<'LIVEFILTEOF'
${live_filter_py}
LIVEFILTEOF
cat > /opt/scanner-compute/p25_archive.html <<'P25HTMLEOF'
${p25_archive_html}
P25HTMLEOF
cat > /opt/scanner-compute/moswin_inference.py <<'TGINFEOF'
${moswin_inference_py}
TGINFEOF
cat > /opt/scanner-compute/tg_overrides.py <<'TGOVEOF'
${tg_overrides_py}
TGOVEOF
cat > /opt/scanner-compute/tg_store.py <<'TGSTEOF'
${tg_store_py}
TGSTEOF
cat > /opt/scanner-compute/tg_activity.py <<'TGACTEOF'
${tg_activity_py}
TGACTEOF
cat > /opt/scanner-compute/rr_import.py <<'TGRREOF'
${rr_import_py}
TGRREOF
cat > /opt/scanner-compute/tg_export.py <<'TGEXEOF'
${tg_export_py}
TGEXEOF
cat > /opt/scanner-compute/tg_git.py <<'TGGITEOF'
${tg_git_py}
TGGITEOF
cat > /opt/scanner-compute/tg_http.py <<'TGHTTPEOF'
${tg_http_py}
TGHTTPEOF
cat > /opt/scanner-compute/tg_edit.js <<'TGJSEOF'
${tg_edit_js}
TGJSEOF
cat > /opt/scanner-compute/p25_talkgroups.html <<'TGHTMLEOF'
${p25_talkgroups_html}
TGHTMLEOF
chown scanner:scanner /opt/scanner-compute/moswin_inference.py /opt/scanner-compute/tg_overrides.py /opt/scanner-compute/tg_store.py /opt/scanner-compute/tg_activity.py /opt/scanner-compute/rr_import.py /opt/scanner-compute/tg_export.py /opt/scanner-compute/tg_git.py /opt/scanner-compute/tg_http.py /opt/scanner-compute/tg_edit.js /opt/scanner-compute/p25_talkgroups.html

# Talkgroup labels: p25-archive publishes the tags TSV (spec 2026-10-03). op25's
# trunk.tsv + scanner-api read /opt/scanner-compute/moswin-tgid-tags.tsv, so
# that path becomes a symlink to a scanner-writable file (temp+rename needs a
# writable DIRECTORY). The first move carries the hand labels across; p25-archive
# migrates them into talkgroup_overrides.csv on its first start.
if [ -f /opt/scanner-compute/moswin-tgid-tags.tsv ] && [ ! -L /opt/scanner-compute/moswin-tgid-tags.tsv ]; then
  mv /opt/scanner-compute/moswin-tgid-tags.tsv /var/lib/p25-archive/tgid-tags.tsv
fi
touch /var/lib/p25-archive/tgid-tags.tsv
chown scanner:scanner /var/lib/p25-archive/tgid-tags.tsv
ln -sfn /var/lib/p25-archive/tgid-tags.tsv /opt/scanner-compute/moswin-tgid-tags.tsv

# RadioReference creds (keep-if-absent; never committed). The app key is issued
# by RR separately from Premium; until it's filled in, CSV import still works.
if [ ! -f /etc/scanner-compute/rr.env ]; then
  cat > /etc/scanner-compute/rr.env <<'EOF'
# RadioReference web service (p25-archive talkgroup sync). Fill all three.
RR_USER=
RR_PASS=
RR_APP_KEY=
EOF
fi
chown scanner:scanner /etc/scanner-compute/rr.env
chmod 0600 /etc/scanner-compute/rr.env

# Deploy key for "Commit overrides to git" (branch talkgroup-overrides, never main).
# Generated once; add the .pub to GitHub (platform repo -> Deploy keys, WRITE).
if [ ! -f /etc/scanner-compute/p25-deploy_key ]; then
  ssh-keygen -q -t ed25519 -N "" -C "p25-archive@scanner-compute" -f /etc/scanner-compute/p25-deploy_key
  echo "    NEW deploy key - add to GitHub (write): $(cat /etc/scanner-compute/p25-deploy_key.pub)"
fi
chown scanner:scanner /etc/scanner-compute/p25-deploy_key /etc/scanner-compute/p25-deploy_key.pub
chmod 0600 /etc/scanner-compute/p25-deploy_key
install -d -o scanner -g scanner -m 0750 /var/lib/p25-archive/git
command -v git >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -q git
chmod 0755 /opt/scanner-compute/p25_recorder.py /opt/scanner-compute/p25_archive.py
chown scanner:scanner /opt/scanner-compute/p25_db.py /opt/scanner-compute/p25_recorder.py \
  /opt/scanner-compute/p25_archive.py /opt/scanner-compute/p25_archive.html \
  /opt/scanner-compute/live_filter.py

if [ ! -f /etc/scanner-compute/p25-archive.env ]; then
  cat > /etc/scanner-compute/p25-archive.env <<'EOF'
# P25 archive tuning (keep-if-absent). Defaults live in p25_archive.py /
# p25_recorder.py; uncomment to override.
#P25ARCH_CLIP_DAYS=7
#P25ARCH_CONT_HOURS=48
#P25ARCH_MAX_BYTES=4e9
#P25REC_GAP_SEC=1.5
#P25REC_MIN_SEC=0.5
#P25FILT_PATH=/var/lib/p25-archive/live_filter.json
#P25FILT_ENABLE=true
#P25FILT_DELAY_SEC=3.0
EOF
  chmod 0644 /etc/scanner-compute/p25-archive.env
fi

cat > /etc/systemd/system/p25-recorder.service <<'EOF'
[Unit]
Description=P25 archive recorder (op25 UDP audio tap -> per-call clips; forwards to liquidsoap)
After=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
EnvironmentFile=-/etc/scanner-compute/p25-archive.env
ExecStart=/usr/bin/python3 /opt/scanner-compute/p25_recorder.py
Restart=always
RestartSec=1s
TimeoutStopSec=10s

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/p25-continuous.service <<'EOF'
[Unit]
Description=P25 archive continuous recording (/ems.mp3 -> start-time-named segments)
After=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
Environment=TZ=UTC
ExecStart=/usr/bin/ffmpeg -hide_banner -loglevel warning -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 10 -i http://${icecast_host}:${icecast_port}/ems.mp3 -c copy -f segment -segment_time 3600 -segment_atclocktime 1 -reset_timestamps 1 -strftime 1 /var/lib/p25-archive/continuous/%%Y-%%m-%%d_%%H%%M%%S.mp3
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/p25-archive.service <<'EOF'
[Unit]
Description=P25 archive service (per-call Whisper transcripts, pruning, timeline API on 127.0.0.1:8083)
After=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
EnvironmentFile=/etc/scanner-compute/transcribe.env
EnvironmentFile=-/etc/scanner-compute/p25-archive.env
ExecStart=/usr/bin/python3 /opt/scanner-compute/p25_archive.py
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

# Atomic replace — r2-return.timer may be executing it right now.
cat > /opt/scanner-compute/r2-return.sh.new <<'R2RETURNEOF'
${r2_return_sh}
R2RETURNEOF
chmod +x /opt/scanner-compute/r2-return.sh.new
mv -f /opt/scanner-compute/r2-return.sh.new /opt/scanner-compute/r2-return.sh

cat > /etc/systemd/system/r2-return.service <<'EOF'
[Unit]
Description=discone auto-return to P25 (30 min unless latched / held)

[Service]
Type=oneshot
ExecStart=/opt/scanner-compute/r2-return.sh
EOF

cat > /etc/systemd/system/r2-return.timer <<'EOF'
[Unit]
Description=Check the discone auto-return to P25 every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable p25-recorder.service p25-continuous.service p25-archive.service r2-return.timer ems-filtered.service >/dev/null 2>&1
if [ -n "$EMS_LIQ_MIGRATED" ]; then
  # audio.py still holds :23456 — stop it, let the recorder bind, restart it on :23460.
  # Only restart ems-stream if it was running: it Wants op25-ems, so an
  # unconditional start would drag op25 onto the R2 during ATC/ACARS/VDL2.
  EMS_WAS_ACTIVE=$(systemctl is-active ems-stream.service || true)
  systemctl stop ems-stream.service || true
  systemctl restart p25-recorder.service
  sleep 1
  if [ "$EMS_WAS_ACTIVE" = active ]; then
    systemctl start ems-stream.service || true
  fi
else
  systemctl restart p25-recorder.service
fi
systemctl restart p25-continuous.service p25-archive.service r2-return.timer
systemctl restart ems-filtered.service
[ -n "$TRANSCRIBE_MIGRATED" ] && { systemctl restart scanner-transcribe.service || true; }
echo "    p25-recorder: $(systemctl is-active p25-recorder) · p25-continuous: $(systemctl is-active p25-continuous) · p25-archive: $(systemctl is-active p25-archive) · r2-return.timer: $(systemctl is-active r2-return.timer) · ems-filtered: $(systemctl is-active ems-filtered)"

systemctl daemon-reload
# Boot model (2026-07-11): NOAA is RETIRED from the discone (dedicated indoor-whip
# receiver serves /wx.mp3). Discone modes are P25/ATC/ACARS/VDL2, all on-demand via
# r2-mode.sh. Since 2026-10-02 P25 is the DEFAULT: r2-return.timer returns the
# discone to P25 at boot / when idle, and 30 min after any other mode unless
# that switch was latched (r2-latch.json). op25 units stay boot-disabled —
# r2-return starts them through r2-mode.sh (fresh source bounce first).
# wx-on-r2 is DISABLED and kept inert (a never-met Condition) so nothing can re-grab
# /wx.mp3. Revive discone NOAA: touch /etc/scanner-compute/discone-noaa-enabled.
mkdir -p /etc/systemd/system/wx-on-r2.service.d
cat > /etc/systemd/system/wx-on-r2.service.d/retired.conf <<'E'
[Unit]
ConditionPathExists=/etc/scanner-compute/discone-noaa-enabled
E
systemctl disable wx-on-r2.service >/dev/null 2>&1 || true
systemctl disable op25-ems.service rtltcp-bridge.service >/dev/null 2>&1 || true

echo "==> provisioning complete (units laid down, not started — cutover enables them)"
%{ for id, dev in devices ~}
echo "    device '${id}' -> ${dev.endpoint} (remote:driver=${dev.remote_driver}, ${dev.wire_format} @ ${dev.sample_rate})"
%{ endfor ~}
