#!/usr/bin/env bash
# wx-page provisioner — nginx (static page + /api -> wx.py + upstream proxies)
# + the wx.py aggregator under systemd. Finished in a later task.
set -uo pipefail
echo "==> wx-page on $(hostname) (librewxr=${librewxr_upstream} goes=${goes_upstream})"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null 2>&1 || echo "    WARN: apt update failed"
apt-get install -y nginx rsync python3-pillow python3-paho-mqtt python3-websockets >/dev/null 2>&1 || echo "    WARN: apt install failed"
