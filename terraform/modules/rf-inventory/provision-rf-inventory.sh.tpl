#!/usr/bin/env bash
# rf-inventory provisioner — rack LXC (unprivileged). Serves the living RF-chain
# registry (rf.rg2.io): a stdlib-Python http.server with a Node-RED-style editor
# and an offline phone schematic, over terraform/registry/rf_inventory.json.
#
# Re-run safe / write-if-absent. NB: remote-exec runs WITHOUT `set -e`.
set -uo pipefail

REPO_DIR=/opt/rf-inventory/repo
KEY=/etc/rf-inventory/deploy_key

echo "==> rf-inventory provisioning on $(hostname) — port ${rf_port}"

# --- 1) Packages (stdlib python + git for write-back) -----------------------
NEED=""
command -v python3 >/dev/null 2>&1 || NEED="$${NEED} python3"
command -v git >/dev/null 2>&1     || NEED="$${NEED} git"
if [ -n "$${NEED}" ]; then
  apt-get update -qq
  apt-get install -y $${NEED} >/dev/null 2>&1 || echo "    WARN: apt install$${NEED} failed"
fi

# --- 2) App (provisioner-managed — hashed triggers re-push these) ------------
install -d -m 0755 /opt/rf-inventory /etc/rf-inventory
cp /tmp/rf_inventory.py /opt/rf-inventory/rf_inventory.py
cp /tmp/editor.html     /opt/rf-inventory/editor.html
chmod 0755 /opt/rf-inventory/rf_inventory.py

# --- 3) Repo checkout for read + git write-back -----------------------------
# Full functionality (commit/push) needs a GitHub deploy key with write access
# placed at $KEY by the user (keep-if-absent, NEVER in the repo). Without it we
# still serve + save-to-disk against a fallback copy of the registry files.
# NB: init+fetch (not `git clone`) so it works even though REPO_DIR is already
# populated by the fallback seed below from an earlier key-less provision.
git config --global --add safe.directory "$${REPO_DIR}" 2>/dev/null || true
if [ ! -d "$${REPO_DIR}/.git" ] && [ -f "$${KEY}" ] && [ -n "${repo_url}" ]; then
  echo "    wiring git remote ${repo_url} (deploy key present)"
  export GIT_SSH_COMMAND="ssh -i $${KEY} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
  install -d -m 0755 "$${REPO_DIR}"
  git -C "$${REPO_DIR}" init -q
  git -C "$${REPO_DIR}" remote add origin "${repo_url}" 2>/dev/null \
    || git -C "$${REPO_DIR}" remote set-url origin "${repo_url}"
  if git -C "$${REPO_DIR}" fetch -q --depth 1 origin 2>/dev/null; then
    # Base the write-back branch on the existing remote branch if present, else
    # main. Untracked fallback-seed files (rf_inventory.json) are preserved.
    git -C "$${REPO_DIR}" checkout -q -B "${git_branch}" "origin/${git_branch}" 2>/dev/null \
      || git -C "$${REPO_DIR}" checkout -q -B "${git_branch}" origin/main 2>/dev/null \
      || git -C "$${REPO_DIR}" checkout -q -B "${git_branch}" 2>/dev/null || true
    echo "    git remote ready (branch ${git_branch})"
  else
    echo "    WARN: git fetch failed (check the deploy key's repo access)"
  fi
  unset GIT_SSH_COMMAND
fi

# Ensure the data files exist even before a clone (fallback seed, keep-if-absent
# so a real checkout's versions always win).
install -d -m 0755 "$${REPO_DIR}/terraform/registry" "$${REPO_DIR}/docs"
[ -f "$${REPO_DIR}/terraform/registry/rf_inventory.json" ] || cp /tmp/rf_inventory.json "$${REPO_DIR}/terraform/registry/rf_inventory.json"
[ -f "$${REPO_DIR}/terraform/registry/devices.json" ]      || cp /tmp/devices.json      "$${REPO_DIR}/terraform/registry/devices.json"

# --- 4) Config (write-if-absent so on-box tuning survives a re-apply) --------
if [ ! -f /etc/rf-inventory/rf-inventory.env ]; then
  cat > /etc/rf-inventory/rf-inventory.env <<EOF
# rf-inventory config. Edit + 'systemctl restart rf-inventory' to apply.
RF_PORT=${rf_port}
RF_REPO_DIR=$${REPO_DIR}
RF_INVENTORY_PATH=$${REPO_DIR}/terraform/registry/rf_inventory.json
RF_DEVICES_PATH=$${REPO_DIR}/terraform/registry/devices.json
RF_PHONE_HTML_PATH=$${REPO_DIR}/docs/rf-inventory.html
RF_EDITOR_HTML=/opt/rf-inventory/editor.html
RF_GIT_BRANCH=${git_branch}
RF_DEPLOY_KEY=$${KEY}
RF_GIT_AUTHOR=rf-inventory <rf-inventory@rg2.io>
TRUSTED_PROXIES=127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,192.168.40.49/32
EOF
  echo "    wrote /etc/rf-inventory/rf-inventory.env"
else
  echo "    /etc/rf-inventory/rf-inventory.env present — keeping on-box tuning"
fi
grep -q '^TRUSTED_PROXIES=' /etc/rf-inventory/rf-inventory.env || echo 'TRUSTED_PROXIES=127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,192.168.40.49/32' >> /etc/rf-inventory/rf-inventory.env

# --- 5) Dedicated user + systemd unit ---------------------------------------
id -u rfinv >/dev/null 2>&1 || useradd --system --home-dir /var/lib/rf-inventory --create-home --shell /usr/sbin/nologin rfinv
install -d -m 0750 -o rfinv -g rfinv /var/lib/rf-inventory /var/lib/rf-inventory/.ssh
chown -R rfinv:rfinv "$${REPO_DIR}"
su -s /bin/sh rfinv -c "git config --global --add safe.directory '$${REPO_DIR}'" 2>/dev/null || true
if [ -f "$${KEY}" ]; then
  chown rfinv:rfinv "$${KEY}"
  chmod 0600 "$${KEY}"
fi
chown root:rfinv /etc/rf-inventory/rf-inventory.env
chmod 0640 /etc/rf-inventory/rf-inventory.env

cat > /etc/systemd/system/rf-inventory.service <<'EOF'
[Unit]
Description=RF-chain inventory (rf.rg2.io)
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=rfinv
Group=rfinv
EnvironmentFile=/etc/rf-inventory/rf-inventory.env
ExecStart=/usr/bin/python3 /opt/rf-inventory/rf_inventory.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/rf-inventory/repo /var/lib/rf-inventory
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true
[Install]
WantedBy=multi-user.target
EOF

# --- 6) Enable + (re)start --------------------------------------------------
systemctl daemon-reload
systemctl enable rf-inventory.service >/dev/null 2>&1 || true
systemctl restart rf-inventory.service || echo "    WARN: rf-inventory did not start"

echo "    rf-inventory: $(systemctl is-active rf-inventory.service 2>/dev/null)"
if [ ! -f "$${KEY}" ]; then
  echo "    NOTE: no deploy key at $${KEY} — commit/push disabled (save-to-disk still works)."
  echo "          Place a GitHub write deploy key there + re-provision to enable write-back."
fi
echo "==> rf-inventory done. Browse: http://$(hostname -I | awk '{print $$1}'):${rf_port}/"
