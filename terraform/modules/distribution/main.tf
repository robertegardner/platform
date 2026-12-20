# Tier 2 — Distribution: rack Icecast hosting all audio mounts (mount registry:
# terraform/registry/mounts.json). NPMplus repoints icecast.rg2.io here at
# cutover — that is a manual, attended step documented in docs/deployment_notes.md,
# NOT something this module does. Pattern copied from homelab-monitor's
# module.monitoring.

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
# lost state file) would otherwise force a destroy/recreate. They don't
# change in practice — ignore them so `taint + apply` stays safe.
module "ct" {
  source = "../lxc"

  name        = "distribution"
  description = "Distribution tier: Icecast (all audio mounts) — managed by Terraform"
  tags        = ["distribution", "platform"]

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
  from = proxmox_virtual_environment_container.distribution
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
    provision_hash  = sha256(local.provision_script)
    fm_duck_hash    = filesha256("${path.module}/fm_duck.py")
    icy_pusher_hash = filesha256("${path.module}/icy_pusher.py")
  }

  connection {
    type        = "ssh"
    host        = var.ip
    user        = "root"
    private_key = file(pathexpand(var.ssh_private_key_path))
    timeout     = "10m"
  }

  provisioner "remote-exec" {
    inline = ["cloud-init status --wait || true", "install -d -m 0700 /root/.provision", "echo 'SSH ready'"]
  }

  provisioner "file" {
    content     = local.provision_script
    destination = "/root/.provision/provision-icecast.sh"
  }

  # The fm-duck daemon (talk-ducked /fm-duck.mp3 relay). Pushed as a plain
  # file — no template vars in it; the secret rides in /etc/fm-duck.env,
  # written by the provision script.
  provisioner "file" {
    source      = "${path.module}/fm_duck.py"
    destination = "/tmp/fm_duck.py"
  }

  # icy-pusher daemon (now-playing -> ICY StreamTitle for network streamers).
  provisioner "file" {
    source      = "${path.module}/icy_pusher.py"
    destination = "/tmp/icy_pusher.py"
  }

  # Single && chain so a failing script can't be masked by the rm -f exiting 0
  # (remote-exec inline runs without set -e — bit us on radio-compute 2026-06-10).
  provisioner "remote-exec" {
    inline = [
      "chmod 0700 /root/.provision/provision-icecast.sh && (trap 'rm -f /root/.provision/provision-icecast.sh' EXIT; /root/.provision/provision-icecast.sh)",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-icecast.sh.tpl", {
    icecast_hostname = var.icecast_hostname
    source_password  = var.icecast_source_password
    admin_password   = var.icecast_admin_password
  })
}

output "ip" {
  value = var.ip
}

output "vmid" {
  value = var.vmid
}

output "status_url" {
  value = "http://${var.ip}:8000/status-json.xsl"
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
