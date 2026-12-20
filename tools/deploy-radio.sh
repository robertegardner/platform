#!/usr/bin/env bash
# Deploy radio-compute V2 app payload (/opt/sdr-tuner) and restart UI services.
# Infra (units, sudoers, stream.sh, ka9q radiod) stays Terraform-managed.
# Leaves sdr-fm@active / fm-multi running uninterrupted.
#
# Env:
#   RADIO_HOST   target host/IP (default: 192.168.6.84)
#   DEPLOY_JUMP  optional SSH jump host (e.g. deploy@192.168.6.163)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/terraform/modules/radio-compute/app"
TARGET="${RADIO_HOST:-192.168.6.84}"
JUMP="${DEPLOY_JUMP:-}"
SSH_KEY="${DEPLOY_SSH_KEY:-~/.ssh/id_rsa_homelab}"

[[ -d "$SRC" ]] || { echo "missing source dir: $SRC" >&2; exit 1; }

REMOTE_CMD='set -euo pipefail
tmp="$(mktemp -d)"
trap "rm -rf \"$tmp\"" EXIT
tar -xzf - -C "$tmp"
install -d -m 0755 -o radio -g radio /opt/sdr-tuner /opt/sdr-tuner/templates /opt/sdr-tuner/static
for f in "$tmp"/*.py "$tmp"/*.sh; do
  [[ -f "$f" ]] || continue
  install -m 0755 -o radio -g radio "$f" "/opt/sdr-tuner/$(basename "$f")"
done
for t in "$tmp"/templates/*.html; do
  [[ -f "$t" ]] || continue
  install -m 0644 -o radio -g radio "$t" "/opt/sdr-tuner/templates/$(basename "$t")"
done
for s in "$tmp"/static/*.js; do
  [[ -f "$s" ]] || continue
  install -m 0644 -o radio -g radio "$s" "/opt/sdr-tuner/static/$(basename "$s")"
done
id -nG radio 2>/dev/null | grep -qw systemd-journal || usermod -aG systemd-journal radio || true
systemctl restart sdr-tuner.service
systemctl list-unit-files sdr-captions.service >/dev/null 2>&1 && \
  systemctl restart sdr-captions.service 2>/dev/null || true
echo "radio-compute deploy done (sdr-fm@active / fm-multi left running)."
'

echo "Deploying radio-compute app payload to $TARGET..."
if [[ -n "$JUMP" ]]; then
  tar -czf - --exclude='__pycache__' -C "$SRC" . \
    | ssh "$JUMP" "ssh -i $SSH_KEY root@$TARGET bash -c $(printf '%q' "$REMOTE_CMD")"
else
  tar -czf - --exclude='__pycache__' -C "$SRC" . \
    | ssh "root@$TARGET" "$REMOTE_CMD"
fi
echo "UI: http://$TARGET:8080/radio"
