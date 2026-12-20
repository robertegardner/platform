# Tier 3 (extra) — adsb-feeder: rack LXC running the sdr-enthusiasts ultrafeeder
# (Docker) as the single ADS-B hub. Ingests p24's decoded Beast (1090) + UAT
# (978), aggregates with readsb, serves tar1090 (adsb.rg2.io), fans out to
# FlightAware/FR24/ADSBx + MLAT, and re-serves Beast (30005) + SBS (30003) for
# local consumers (the scoreboard LED matrix). No USB — network ingest only.
# Pattern copied from module.goes-archive / module.distribution. No depends_on
# the pi-adsb module (a down decoder is a runtime concern).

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
# tar1090 globe_history/graphs + Docker images + ultrafeeder state.
# apply stays safe (see the distribution module for the full rationale).
module "ct" {
  source = "../lxc"

  name        = "adsb-feeder"
  description = "ADS-B hub (ultrafeeder, adsb.rg2.io) — managed by Terraform"
  tags        = ["adsb", "platform"]

  disk_gb   = 16
  cores     = 2
  memory_mb = 2048
  swap_mb   = 512
  nesting   = true # Docker inside unprivileged LXC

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
  from = proxmox_virtual_environment_container.adsb_feeder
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
    compose_hash   = filesha256("${path.module}/docker-compose.yml")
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
    destination = "/tmp/provision-adsb-feeder.sh"
  }

  # The ultrafeeder compose file (no template vars; all runtime config rides in
  # /etc/adsb-feeder/feeders.env, written keep-if-absent by the provision script).
  provisioner "file" {
    source      = "${path.module}/docker-compose.yml"
    destination = "/tmp/docker-compose.yml"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-adsb-feeder.sh && /tmp/provision-adsb-feeder.sh && rm -f /tmp/provision-adsb-feeder.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-adsb-feeder.sh.tpl", {
    p24_host     = var.p24_host
    tar1090_port = var.tar1090_port
  })
}

output "ip" {
  value = var.ip
}

output "vmid" {
  value = var.vmid
}

output "tar1090_url" {
  value = "http://${var.ip}:${var.tar1090_port}/"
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
