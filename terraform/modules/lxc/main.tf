# lxc — the ONE definition of a platform container.
#
# Every platform LXC is the same Ubuntu container on the Server VLAN; until
# 2026-11-20 each of the 13 modules carried its own 70-line copy that differed
# only in name, size and (for sdr-indoor) the privileged flag. A host module now
# calls this as `module "ct"` and keeps only what is its own: the provisioner.
#
# Owns three things, in dependency order:
#   1. the UniFi IP-conflict check (refuses to create onto a taken address)
#   2. the container
#   3. the UniFi fixed-IP reservation, once the container has a MAC
#
# Hard rules that live here so no module can get them wrong: vlan_id comes from
# the caller (always 0 = Server, native untagged), firewall opt-in via
# var.firewall (default false until PVE rules are declared), nesting controlled
# via var.nesting (default true for systemd sandboxing and Docker), start on
# boot, and the create-only attributes are ignored so `taint + apply` and a
# state re-import never force a destroy/recreate.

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

data "external" "ip_check" {
  count   = var.skip_ip_check ? 0 : 1
  program = ["bash", "${path.root}/scripts/ipam.sh", "check"]
  query   = { ip = var.ip, self = var.name }
}

resource "proxmox_virtual_environment_container" "this" {
  node_name = var.node
  vm_id     = var.vmid
  pool_id   = var.pool_name

  description = var.description
  tags        = var.tags

  initialization {
    hostname = var.name

    # Without this block Proxmox copies the node's resolver list into the
    # container (the gateway, then 8.8.8.8). The gateway is one device that
    # reboots for updates, and the fallback is dropped by the "Block DNS Out"
    # firewall rule and raises DnsBypassNewDevice. The two AdGuards are on the
    # Server VLAN itself, so lookups also stop depending on the gateway.
    dns {
      domain  = var.dns_domain
      servers = var.dns_servers
    }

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
    firewall = var.firewall
  }

  disk {
    datastore_id = var.storage
    size         = var.disk_gb
  }

  cpu {
    cores        = var.cores
    architecture = "amd64"
  }

  memory {
    dedicated = var.memory_mb
    swap      = var.swap_mb
  }

  operating_system {
    template_file_id = var.template
    type             = "ubuntu"
  }

  features {
    nesting = var.nesting
  }

  unprivileged  = var.unprivileged
  started       = true
  start_on_boot = true

  lifecycle {
    # user_account.keys and template_file_id are create-only args the Proxmox
    # API never returns on read, so re-importing a container (e.g. after a lost
    # state file) would otherwise force a destroy/recreate. They don't change in
    # practice — ignore them so `taint + apply` stays safe.
    #
    # disk[0].datastore_id: a container's disk gets moved between storages on
    # the cluster (902 and 904 went local-lvm -> zfs-replicated when they moved
    # to the `proxmox` node). The provider can only "change" it by destroying
    # and recreating the container, so var.storage is where a NEW container is
    # created - never a reason to rebuild a live one.
    ignore_changes = [tags, initialization[0].user_account, operating_system[0].template_file_id, disk[0].datastore_id]

    precondition {
      condition     = var.skip_ip_check ? true : data.external.ip_check[0].result.conflict == "false"
      error_message = "IP ${var.ip} already assigned in UniFi to ${try(data.external.ip_check[0].result.owner, "?")} — pick a free address or set skip_ip_check=true."
    }
  }
}

resource "terraform_data" "ip_reservation" {
  triggers_replace = [var.ip, proxmox_virtual_environment_container.this.network_interface[0].mac_address]
  depends_on       = [proxmox_virtual_environment_container.this]

  provisioner "local-exec" {
    command = "bash ${path.root}/scripts/ipam.sh reserve ${var.ip} ${proxmox_virtual_environment_container.this.network_interface[0].mac_address} ${var.name}"
  }
}

output "vm_id" {
  value = proxmox_virtual_environment_container.this.vm_id
}

output "mac_address" {
  value = proxmox_virtual_environment_container.this.network_interface[0].mac_address
}
