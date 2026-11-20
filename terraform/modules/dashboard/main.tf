# dashboard — rack LXC serving the unified platform landing page (home.rg2.io).
# A small stdlib-Python http.server that polls every other service's status API
# server-side and renders one Material-Design-3 tile per domain. Container pattern
# copied from module.goes-archive (which copied module.distribution). No
# depends_on the other modules: a down backend is a runtime concern — the tile
# just shows "offline" and the page keeps serving.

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
# Stores nothing but the OS + a one-file app — 8 GB is ample.
module "ct" {
  source = "../lxc"

  name        = "dashboard"
  description = "Unified platform dashboard (home.rg2.io) — managed by Terraform"
  tags        = ["dashboard", "platform"]

  disk_gb   = 8
  cores     = 1
  memory_mb = 512
  swap_mb   = 256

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
  from = proxmox_virtual_environment_container.dashboard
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
    app_hash       = filesha256("${path.module}/dashboard.py")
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
    destination = "/tmp/provision-dashboard.sh"
  }

  # The dashboard service. Pushed as a plain file (no template vars in it; all
  # config rides in /etc/dashboard/dashboard.env, written by the provision script).
  provisioner "file" {
    source      = "${path.module}/dashboard.py"
    destination = "/tmp/dashboard.py"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-dashboard.sh && /tmp/provision-dashboard.sh && rm -f /tmp/provision-dashboard.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-dashboard.sh.tpl", {
    dashboard_port = var.dashboard_port
    site_title     = var.site_title
    radio_base     = var.radio_base
    scanner_base   = var.scanner_base
    goes_base      = var.goes_base
    wx_base        = var.wx_base
    weather_base   = var.weather_base
    adsb_base      = var.adsb_base
    icecast_base   = var.icecast_base
    comics_base    = var.comics_base
  })
}

output "ip" {
  value = var.ip
}

output "vmid" {
  value = var.vmid
}

output "dashboard_url" {
  value = "http://${var.ip}:${var.dashboard_port}/"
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
