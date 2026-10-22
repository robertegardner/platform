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

# --- UniFi IP-conflict guardrail ---------------------------------------------
data "external" "ip_check" {
  count   = var.skip_ip_check ? 0 : 1
  program = ["bash", "${path.root}/scripts/ipam.sh", "check"]
  query   = { ip = var.ip, self = "rf-inventory" }
}

resource "proxmox_virtual_environment_container" "rf_inventory" {
  node_name = var.node
  vm_id     = var.vmid
  pool_id   = var.pool_name

  description = "RF-chain inventory (rf.rg2.io) — managed by Terraform"
  tags        = ["rf-inventory", "platform"]

  initialization {
    hostname = "rf-inventory"

    ip_config {
      ipv4 {
        address = "${var.ip}/${var.prefix}"
        gateway = var.gw
      }
    }

    user_account {
      keys = [trimspace(var.ssh_public_key)]
    }
  }

  network_interface {
    name     = "eth0"
    bridge   = var.bridge
    vlan_id  = var.vlan_id
    firewall = false
  }

  disk {
    datastore_id = var.storage
    # OS + a repo checkout + a one-file app — 8 GB is ample.
    size = 8
  }

  cpu {
    cores        = 1
    architecture = "amd64"
  }

  memory {
    dedicated = 512
    swap      = 256
  }

  operating_system {
    template_file_id = var.template
    type             = "ubuntu"
  }

  features {
    nesting = true
  }

  unprivileged  = true
  started       = true
  start_on_boot = true

  lifecycle {
    # user_account.keys and template_file_id are create-only args the Proxmox
    # API never returns on read — ignore so taint + apply stays safe (same
    # rationale as the dashboard/goes-archive modules).
    ignore_changes = [tags, initialization[0].user_account, operating_system[0].template_file_id]

    precondition {
      condition     = var.skip_ip_check ? true : data.external.ip_check[0].result.conflict == "false"
      error_message = "IP ${var.ip} already assigned in UniFi to ${try(data.external.ip_check[0].result.owner, "?")} — pick a free address or set skip_ip_check=true."
    }
  }
}

# --- Reserve the IP in UniFi once the container has a MAC --------------------
resource "terraform_data" "ip_reservation" {
  triggers_replace = [var.ip, proxmox_virtual_environment_container.rf_inventory.network_interface[0].mac_address]
  depends_on       = [proxmox_virtual_environment_container.rf_inventory]

  provisioner "local-exec" {
    command = "bash ${path.root}/scripts/ipam.sh reserve ${var.ip} ${proxmox_virtual_environment_container.rf_inventory.network_interface[0].mac_address} rf-inventory"
  }
}

resource "null_resource" "provision" {
  depends_on = [proxmox_virtual_environment_container.rf_inventory]

  triggers = {
    container_id   = proxmox_virtual_environment_container.rf_inventory.vm_id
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
  depends_on = [proxmox_virtual_environment_container.rf_inventory]

  triggers = {
    container_id = proxmox_virtual_environment_container.rf_inventory.vm_id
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
