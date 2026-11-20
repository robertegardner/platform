# Tier 3 (extra) — weather-compute: rack LXC, the REPORT-ONLY half of the weather2
# fold. The Pi Zero keeps collecting (Vantage DMPAFT only works over local BT
# serial) and replicates its archive DB here via Litestream; this box restores a
# faithful copy on a timer + runs `weectl report run` (Belchertown + Seasons) +
# serves the site via nginx. weewxd is masked (never collects/uploads). Pattern
# copied from module.adsb-feeder / module.goes-archive. No depends_on pi-weather
# (a down collector/replica is a runtime concern).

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
# weewx archive DB (~0.4 GB + growth) + generated HTML/graphs + report gen.
module "ct" {
  source = "../lxc"

  name        = "weather-compute"
  description = "weewx report-only + Belchertown (weather.bobgardner.org) — managed by Terraform"
  tags        = ["weather", "platform"]

  disk_gb   = 16
  cores     = 2
  memory_mb = 2048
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
  from = proxmox_virtual_environment_container.weather_compute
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
    timeout     = "15m"
  }

  provisioner "remote-exec" {
    inline = ["cloud-init status --wait || true", "echo 'SSH ready'"]
  }

  provisioner "file" {
    content     = local.provision_script
    destination = "/tmp/provision-weather-compute.sh"
  }

  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-weather-compute.sh && /tmp/provision-weather-compute.sh && rm -f /tmp/provision-weather-compute.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-weather-compute.sh.tpl", {
    replica_path        = var.replica_path
    db_path             = var.db_path
    litestream_version  = var.litestream_version
    report_interval_min = var.report_interval_min
    radar_embed_url     = var.radar_embed_url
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
    timeout     = "15m"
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
