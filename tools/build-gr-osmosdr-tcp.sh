#!/usr/bin/env bash
# Opt-in attended-window helper for scanner-compute (.83):
# Build gr-osmosdr from source with remote:prot=tcp passed into SoapySDR's
# setupStream() so op25 can read the Airspy R2 directly over SoapyRemote TCP
# (full 12-bit CS16 dynamic range) and retire rtltcp_bridge.py.
#
# NOT wired into unattended `terraform apply` to avoid GNU Radio ABI drift.
# Run as root on .83 during an attended maintenance window.
set -euo pipefail

GR_OSMOSDR_REF="${GR_OSMOSDR_REF:-v0.2.5}"
BUILD_DIR="${BUILD_DIR:-/tmp/gr-osmosdr-tcp}"

echo "==> Checking prerequisites (gnuradio 3.10 + cmake + libsoapysdr-dev)"
for cmd in cmake g++ git pkg-config; do
  command -v "$cmd" >/dev/null 2>&1 || { echo "FATAL: missing $cmd" >&2; exit 1; }
done
pkg-config --exists gnuradio-runtime || { echo "FATAL: gnuradio-dev missing" >&2; exit 1; }
pkg-config --exists SoapySDR || { echo "FATAL: libsoapysdr-dev missing" >&2; exit 1; }

echo "==> Cloning gr-osmosdr ($GR_OSMOSDR_REF) into $BUILD_DIR"
rm -rf "$BUILD_DIR"
git clone --depth 1 --branch "$GR_OSMOSDR_REF" https://gitea.osmocom.org/sdr/gr-osmosdr.git "$BUILD_DIR"

echo "==> Patching lib/soapy/soapy_source_c.cc to pass remote:prot=tcp stream arg"
python3 - "$BUILD_DIR/lib/soapy/soapy_source_c.cc" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
src = path.read_text(encoding="utf-8")
needle = "setupStream(_direction, _format, _channels, _args)"
if "remote:prot" in src:
    print("    already patched")
    sys.exit(0)
if needle not in src:
    # Fall back to the member-variable style used by older/newer tags.
    alt = "_stream = _device->setupStream("
    idx = src.find(alt)
    if idx == -1:
        sys.exit(f"FATAL: could not locate setupStream call in {path}")
    inject = '  if (d_stream_args.find("remote:prot") == d_stream_args.end()) d_stream_args["remote:prot"] = "tcp";\n'
    line_start = src.rfind("\n", 0, idx) + 1
    src = src[:line_start] + inject + src[line_start:]
else:
    inject = '  if (_args.find("remote:prot") == _args.end()) _args["remote:prot"] = "tcp";\n'
    line_start = src.rfind("\n", 0, src.index(needle)) + 1
    src = src[:line_start] + inject + src[line_start:]
path.write_text(src, encoding="utf-8")
print("    patched successfully")
PY

echo "==> Configuring & building gr-osmosdr into /usr/local"
cmake -S "$BUILD_DIR" -B "$BUILD_DIR/build" \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX=/usr/local \
  -DENABLE_SOAPY=ON
cmake --build "$BUILD_DIR/build" -j"$(nproc)"

echo "==> Ready to install & test:"
echo "    sudo cmake --install $BUILD_DIR/build && sudo ldconfig"
echo "    Verify: python3 -c 'import osmosdr; print(osmosdr.source(\"soapy=0,driver=remote,remote=radio.srvr:55003\"))'"
echo "    After confirming op25 runs clean without overflows, disable rtltcp-bridge.service."
