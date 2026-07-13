#!/usr/bin/env bash
set -euo pipefail
TFVARS="${IPAM_TFVARS:-terraform.tfvars}"   # tfvars in the Terraform working dir (CWD)
export UNIFI_USER="$(grep -oP 'unifi_user\s*=\s*"\K[^"]+' "$TFVARS")"
export UNIFI_PASS="$(grep -oP 'unifi_pass\s*=\s*"\K[^"]+' "$TFVARS")"
exec python3 "$(dirname "$0")/unifi_ipam.py" "$@"
