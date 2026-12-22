# comics-display — rack LXC that scrapes a rotating pool of classic comics and
# renders each to the reTerminal E1002's 800x480 Spectra-6 palette, serving the
# current pick at a stable URL (the panel pulls /next.png on each deep-sleep
# wake). A small stdlib+Pillow http.server (comics.py) with a live source-
# management UI. Container pattern copied from module.dashboard. No depends_on:
# a down comic host is a runtime concern (source degrades to its last good frame).
#
# NOT wired into root main.tf yet — pick a vmid/ip and add a module block (see
# README). The app also runs standalone: `python3 comics.py`.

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
# OS + one-file app + a handful of cached 800x480 frames — 8 GB is ample.
# dashboard/goes-archive modules for the full rationale).
module "ct" {
  source = "../lxc"

  name        = "comics-display"
  description = "Rotating comics for the reTerminal E1002 — managed by Terraform"
  tags        = ["comics", "platform"]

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
  from = proxmox_virtual_environment_container.comics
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
    app_hash       = filesha256("${path.module}/comics.py")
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
    destination = "/tmp/provision-comics.sh"
  }

  # The comics service. Pushed as a plain file (no template vars in it; all
  # config rides in /etc/comics-display/comics.env, written by the provisioner).
  provisioner "file" {
    source      = "${path.module}/comics.py"
    destination = "/tmp/comics.py"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-comics.sh && /tmp/provision-comics.sh && rm -f /tmp/provision-comics.sh /tmp/comics.py",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-comics.sh.tpl", {
    comics_port      = var.comics_port
    refresh_sec      = var.refresh_sec
    auto_advance_sec = var.auto_advance_sec
    timezone         = var.timezone
    fetch_allow_hosts = join(",", var.fetch_allow_hosts)
  })
}

output "ip" {
  value = var.ip
}

output "vmid" {
  value = var.vmid
}

output "comics_url" {
  value = "http://${var.ip}:${var.comics_port}/"
}

output "device_url" {
  description = "The URL the reTerminal E1002 firmware fetches on each wake"
  value       = "http://${var.ip}:${var.comics_port}/next.png"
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
