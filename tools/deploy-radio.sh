#!/usr/bin/env bash
# Deploy radio-compute V2 app payload (/opt/sdr-tuner) and restart UI services.
# Infra (units, sudoers, stream.sh, ka9q radiod) stays Terraform-managed.
# Leaves sdr-fm@active / fm-multi running uninterrupted.
#
# Env:
#   RADIO_HOST   target host/IP (default: 192.168.6.84)
#   DEPLOY_JUMP  SSH jump host (default: deploy@192.168.6.163 - the LXCs only
#                authorize the homelab key, which lives there). Set it empty
#                to ssh straight to the target.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/terraform/modules/radio-compute/app"
TARGET="${RADIO_HOST:-192.168.6.84}"
JUMP="${DEPLOY_JUMP-deploy@192.168.6.163}"
SSH_KEY="${DEPLOY_SSH_KEY:-~/.ssh/id_ed25519_terraform}"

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

# One quoting layer per shell that will parse the command: the target's login
# shell gets `bash -c <script>`; the jump host's shell adds one more. (Passing
# the script unquoted to `bash -c` ran only its first word, without errexit.)
REMOTE="bash -c $(printf '%q' "$REMOTE_CMD")"

echo "Deploying radio-compute app payload to $TARGET..."
if [[ -n "$JUMP" ]]; then
  tar -czf - --exclude='__pycache__' -C "$SRC" . \
    | ssh "$JUMP" "ssh -i $SSH_KEY root@$TARGET $(printf '%q' "$REMOTE")"
else
  tar -czf - --exclude='__pycache__' -C "$SRC" . \
    | ssh "root@$TARGET" "$REMOTE"
fi
echo "UI: http://$TARGET:8080/radio"
