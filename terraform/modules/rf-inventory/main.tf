# rf-inventory — rack LXC serving the living RF-chain registry (rf.rg2.io).
# A small stdlib-Python http.server: a Node-RED-style editor + an offline phone
# schematic over terraform/registry/rf_inventory.json. Container pattern copied
# from module.dashboard (which copied module.goes-archive). No depends_on the
# other modules — this is a pure documentation app, nothing runtime depends on it.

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
# OS + a repo checkout + a one-file app — 8 GB is ample.
# rationale as the dashboard/goes-archive modules).
module "ct" {
  source = "../lxc"

  name        = "rf-inventory"
  description = "RF-chain inventory (rf.rg2.io) — managed by Terraform"
  tags        = ["rf-inventory", "platform"]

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
  from = proxmox_virtual_environment_container.rf_inventory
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
    app_hash       = filesha256("${path.module}/rf_inventory.py")
    editor_hash    = filesha256("${path.module}/editor.html")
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
    destination = "/tmp/provision-rf-inventory.sh"
  }

  # The server (all config rides in /etc/rf-inventory/rf-inventory.env).
  provisioner "file" {
    source      = "${path.module}/rf_inventory.py"
    destination = "/tmp/rf_inventory.py"
  }

  # The Node-RED-style editor front-end (pure static, served at /).
  provisioner "file" {
    source      = "${path.module}/editor.html"
    destination = "/tmp/editor.html"
  }

  # Fallback seed of the data files so the app serves + saves even before a git
  # clone (the deploy key may not be placed yet). Copied keep-if-absent on-box,
  # so a real checkout's versions always win. These are the repo's registry files.
  provisioner "file" {
    source      = "${path.module}/../../registry/rf_inventory.json"
    destination = "/tmp/rf_inventory.json"
  }

  provisioner "file" {
    source      = "${path.module}/../../registry/devices.json"
    destination = "/tmp/devices.json"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-rf-inventory.sh && /tmp/provision-rf-inventory.sh && rm -f /tmp/provision-rf-inventory.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-rf-inventory.sh.tpl", {
    rf_port    = var.rf_port
    repo_url   = var.repo_url
    git_branch = var.git_branch
  })
}

output "ip" {
  value = var.ip
}

output "vmid" {
  value = var.vmid
}

output "rf_inventory_url" {
  value = "http://${var.ip}:${var.rf_port}/"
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
