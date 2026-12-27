#!/usr/bin/env bash
# Deploy scanner-compute V2 app payload (scanner_api.py + transcribe.py).
# Infra (units, env, op25) stays Terraform-managed.
#
# Env:
#   SCANNER_HOST  target host/IP (default: 192.168.6.83)
#   DEPLOY_JUMP   SSH jump host (default: deploy@192.168.6.163); empty = direct
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/terraform/modules/scanner-compute/app"
TARGET="${SCANNER_HOST:-192.168.6.83}"
JUMP="${DEPLOY_JUMP-deploy@192.168.6.163}"
SSH_KEY="${DEPLOY_SSH_KEY:-~/.ssh/id_ed25519_terraform}"

[[ -f "$SRC/scanner_api.py" && -f "$SRC/transcribe.py" ]] || {
  echo "missing scanner app files in $SRC" >&2
  exit 1
}

run_ssh() {
  local cmd="$1"
  if [[ -n "$JUMP" ]]; then
    ssh "$JUMP" "ssh -i $SSH_KEY root@$TARGET $(printf '%q' "$cmd")"
  else
    ssh "root@$TARGET" "$cmd"
  fi
}

echo "Deploying scanner-compute app payload to $TARGET..."
run_ssh 'cat > /opt/scanner-compute/scanner_api.py && chown scanner:scanner /opt/scanner-compute/scanner_api.py && chmod 0755 /opt/scanner-compute/scanner_api.py' \
  < "$SRC/scanner_api.py"
run_ssh 'systemctl restart scanner-api && sleep 2 && systemctl is-active scanner-api'

run_ssh 'cat > /opt/scanner-compute/transcribe.py && chown scanner:scanner /opt/scanner-compute/transcribe.py && chmod 0755 /opt/scanner-compute/transcribe.py' \
  < "$SRC/transcribe.py"
run_ssh 'systemctl restart scanner-transcribe 2>/dev/null && sleep 2 && systemctl is-active scanner-transcribe || echo "scanner-transcribe not installed"'
echo "Done. API: http://$TARGET:8081/api/status"
