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

# --- UniFi IP-conflict guardrail ---------------------------------------------
data "external" "ip_check" {
  count   = var.skip_ip_check ? 0 : 1
  program = ["bash", "${path.root}/scripts/ipam.sh", "check"]
  query   = { ip = var.ip, self = "fleetd" }
}

resource "proxmox_virtual_environment_container" "fleetd" {
  node_name = var.node
  vm_id     = var.vmid
  pool_id   = var.pool_name

  description = "sdr-fleet state service (fleet.srvr) — managed by Terraform"
  tags        = ["fleetd", "platform"]

  initialization {
    hostname = "fleetd"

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
    # OS + a one-file app + a small SQLite history DB — 8 GB is ample.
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
    # API never returns on read — ignore so taint + apply stays safe (see the
    # distribution/goes-archive modules for the full rationale).
    ignore_changes = [tags, initialization[0].user_account, operating_system[0].template_file_id]

    precondition {
      condition     = var.skip_ip_check ? true : data.external.ip_check[0].result.conflict == "false"
      error_message = "IP ${var.ip} already assigned in UniFi to ${try(data.external.ip_check[0].result.owner, "?")} — pick a free address or set skip_ip_check=true."
    }
  }
}

# --- Reserve the IP in UniFi once the container has a MAC --------------------
resource "terraform_data" "ip_reservation" {
  triggers_replace = [var.ip, proxmox_virtual_environment_container.fleetd.network_interface[0].mac_address]
  depends_on       = [proxmox_virtual_environment_container.fleetd]

  provisioner "local-exec" {
    command = "bash ${path.root}/scripts/ipam.sh reserve ${var.ip} ${proxmox_virtual_environment_container.fleetd.network_interface[0].mac_address} fleetd"
  }
}

resource "null_resource" "provision" {
  depends_on = [proxmox_virtual_environment_container.fleetd]

  triggers = {
    container_id   = proxmox_virtual_environment_container.fleetd.vm_id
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
  depends_on = [proxmox_virtual_environment_container.fleetd]

  triggers = {
    container_id = proxmox_virtual_environment_container.fleetd.vm_id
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
