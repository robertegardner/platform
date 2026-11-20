# fleetd — rack LXC for the sdr-fleet state service (fleet.srvr, 192.168.6.93).
# Consumes sdr/fleet/# from emqx.srvr and serves the fleet UI / JSON API /
# Prometheus /metrics, publishing alert events to sdr/fleet/alerts. Standalone by
# design: no dependency on (or modification of) the homelab-monitor stack — it
# may scrape /metrics if the user wires that up later.
#
# This module provisions ONLY the container skeleton (deps, unit, env). The app
# payload (fleetd.py + fleet.yaml) deploys from the sibling sdr-fleet repo via
# deploy/deploy-fleetd.sh — the same platform-owns-TF / app-repo-owns-code split
# as radio-compute and scanner-compute. Container pattern copied from
# modules/dashboard.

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
# OS + a one-file app + a small SQLite history DB — 8 GB is ample.
module "ct" {
  source = "../lxc"

  name        = "fleetd"
  description = "sdr-fleet state service (fleet.srvr) — managed by Terraform"
  tags        = ["fleetd", "platform"]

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
  from = proxmox_virtual_environment_container.fleetd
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
    destination = "/tmp/provision-fleetd.sh"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-fleetd.sh && /tmp/provision-fleetd.sh && rm -f /tmp/provision-fleetd.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-fleetd.sh.tpl", {
    fleetd_port = var.fleetd_port
    mqtt_host   = var.mqtt_host
  })
}

output "ip" {
  value = var.ip
}

output "vmid" {
  value = var.vmid
}

output "fleetd_url" {
  value = "http://${var.ip}:${var.fleetd_port}/"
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
