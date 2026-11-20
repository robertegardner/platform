# Tier 3 (extra) — wx-radar: rack LXC that serves the LibreWXR web clients and
# reverse-proxies the LibreWXR API. LibreWXR (a self-hosted RainViewer-API
# replacement) runs on rtx-ai.srvr (192.168.6.94:8080) over plain HTTP; this box
# runs nginx that (a) serves three static front-ends (Leaflet / MapLibre / React)
# + a shared core, and (b) proxies /v2, /public, /health to the upstream so the
# HTTPS page (radar.rg2.io via NPMplus) can load tiles without mixed-content/CORS.
# Container + nginx pattern copied from module.weather-compute; web-dir push +
# fileset hash trigger from module.goes-archive. No depends_on the upstream (a
# down LibreWXR is a runtime concern).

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

  name        = "wx-radar"
  description = "LibreWXR web clients + API reverse-proxy (radar.rg2.io) — managed by Terraform"
  tags        = ["radar", "platform"]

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
  from = proxmox_virtual_environment_container.wx_radar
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
    destination = "/tmp/provision-wx-radar.sh"
  }

  # The whole static web root (shared core + the three front-ends). bpg's file
  # provisioner copies the directory -> /tmp/web; the script rsyncs it into
  # /var/www/radar. (The React app's Vite SOURCE lives outside web/; only its
  # built dist is placed under web/react/ before apply — keeps node_modules out.)
  provisioner "file" {
    source      = "${path.module}/web"
    destination = "/tmp"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-wx-radar.sh && /tmp/provision-wx-radar.sh && rm -f /tmp/provision-wx-radar.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-wx-radar.sh.tpl", {
    librewxr_upstream = var.librewxr_upstream
    goes_upstream     = var.goes_upstream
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
