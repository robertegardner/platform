# Tier 3 (extra) — wx-page: unified LAN weather page (wx.rg2.io) unifying the Davis
# SDR live feed, HA helpers, forecasts, NWS alerts, LibreWXR radar, and self-received
# GOES imagery. nginx serves the static front-end + same-origin-proxies the LibreWXR
# (/v2, /public, /health) and GOES (/goes) APIs; wx.py (stdlib Python aggregator,
# MQTT + HA + alerts in, JSON/SSE/eink.png out) runs under systemd behind it.
# Container + nginx pattern copied from module.wx-radar; wx.py push + hash trigger
# alongside the existing web-dir push. No depends_on the upstreams: a down
# radar/GOES/HA is a runtime concern.

terraform {
  required_providers {
    proxmox = {
      source = "bpg/proxmox"
    }
    external = {
      source = "hashicorp/external"
    }
  }
}

# --- Container (shared modules/lxc: UniFi IP check, container, IP reservation) ---
# static web assets + a modest nginx proxy_cache for tiles.
module "ct" {
  source = "../lxc"

  name        = "wx-page"
  description = "Unified weather page (wx.rg2.io) — managed by Terraform"
  tags        = ["weather", "platform"]

  disk_gb   = 8
  cores     = 1
  memory_mb = 1024
  swap_mb   = 512

  vmid           = var.vmid
  node           = var.node
  pool_name      = var.pool_name
  ip             = var.ip
  prefix         = var.prefix
  gw             = var.gw
  vlan_id        = var.vlan_id
  bridge         = var.bridge
  storage        = var.storage
  template       = var.template
  ssh_public_key = var.ssh_public_key
  skip_ip_check  = var.skip_ip_check
}

# State addresses from before the shared module (2026-11-20).
moved {
  from = proxmox_virtual_environment_container.wx_page
  to   = module.ct.proxmox_virtual_environment_container.this
}

moved {
  from = terraform_data.ip_reservation
  to   = module.ct.terraform_data.ip_reservation
}

resource "null_resource" "provision" {
  depends_on = [module.ct]

  triggers = {
    container_id   = module.ct.vm_id
    provision_hash = sha256(local.provision_script)
    # Re-push + re-deploy the static web root whenever any web asset changes.
    web_hash = sha256(join(",", [
      for f in fileset("${path.module}/web", "**") : filesha256("${path.module}/web/${f}")
    ]))
    # Re-push + restart wx.py whenever the aggregator source changes.
    wx_hash = filesha256("${path.module}/wx.py")
  }

  connection {
    type        = "ssh"
    host        = var.ip
    user        = "root"
    private_key = file(pathexpand(var.ssh_private_key_path))
    timeout     = "10m"
  }

  provisioner "remote-exec" {
    inline = ["cloud-init status --wait || true", "echo 'SSH ready'"]
  }

  provisioner "file" {
    content     = local.provision_script
    destination = "/tmp/provision-wx-page.sh"
  }

  # The whole static web root. bpg's file provisioner copies the directory ->
  # /tmp/web; the script rsyncs it into /var/www/wx.
  provisioner "file" {
    source      = "${path.module}/web"
    destination = "/tmp"
  }

  # The wx.py aggregator; the script installs it to /opt/wx-page/wx.py.
  provisioner "file" {
    source      = "${path.module}/wx.py"
    destination = "/tmp/wx.py"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-wx-page.sh && /tmp/provision-wx-page.sh && rm -f /tmp/provision-wx-page.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-wx-page.sh.tpl", {
    librewxr_upstream = var.librewxr_upstream
    goes_upstream     = var.goes_upstream
    alert_upstream    = var.alert_upstream
  })
}

output "ip" {
  value = var.ip
}

output "vmid" {
  value = var.vmid
}

output "site_url" {
  value = "http://${var.ip}/"
}

# Keys-only: appends extra public keys to /root/.ssh/authorized_keys (keep-if-absent).
# Separate from null_resource.provision so it never triggers a re-provision.
resource "null_resource" "extra_keys" {
  depends_on = [module.ct]

  triggers = {
    container_id = module.ct.vm_id
    keys_hash    = sha256(join("\n", var.extra_root_authorized_keys))
  }

  connection {
    type        = "ssh"
    host        = var.ip
    user        = "root"
    private_key = file(pathexpand(var.ssh_private_key_path))
    timeout     = "10m"
  }

  provisioner "remote-exec" {
    inline = concat(
      [
        "install -d -m 0700 /root/.ssh",
        "touch /root/.ssh/authorized_keys && chmod 0600 /root/.ssh/authorized_keys",
      ],
      [for k in var.extra_root_authorized_keys : "grep -qxF '${k}' /root/.ssh/authorized_keys || echo '${k}' >> /root/.ssh/authorized_keys"],
      ["true"],
    )
  }
}
