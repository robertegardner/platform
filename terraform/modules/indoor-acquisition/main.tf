# indoor-acquisition — a second acquisition node, indoors on beelink-proxmox.
# Hosts USB RTL dongles on the least-utilized cluster node and serves their raw
# samples over the network (SoapyRemote source servers, one per device, ports
# from the registry) — the same acquisition/compute split as the attic Pi.
# First tenant: the Nooelec NESDR SMArt v5 on the 162.5 MHz quarter-wave whip
# (NOAA Weather Radio), auditioning indoors after its outdoor USB flakiness.
# The RTL-SDR Blog V4 (AIS) is on deck.
#
# PRIVILEGED — the one sanctioned exception to the "no privileged containers"
# rule (user decision 2026-07-03): unprivileged LXCs cannot take USB
# passthrough, and the user chose a dedicated LXC over a VM. USB reaches the
# container via two RAW LXC CONFIG LINES the Proxmox API cannot set — they must
# be appended to /etc/pve/lxc/<vmid>.conf ON THE NODE (root) after create:
#
#   lxc.cgroup2.devices.allow: c 189:* rwm
#   lxc.mount.entry: /dev/bus/usb dev/bus/usb none bind,optional,create=dir
#
# then `pct reboot <vmid>`. Bind-mounting the whole bus (not one /dev/bus/usb
# node) survives replugs and usb resets, which per-device passthrough does not.
# Terraform cannot manage those lines — if the container is ever recreated,
# re-add them by hand.
#
# Host-side gotcha: if the node's kernel grabs the dongle for DVB
# (dvb_usb_rtl28xxu in lsmod, /dev/dvb appears), blacklist it on the NODE:
#   echo "blacklist dvb_usb_rtl28xxu" > /etc/modprobe.d/blacklist-rtlsdr.conf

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
# self = "sdr-indoor" (the container's actual hostname literal below) — NOT the
# module directory name "indoor-acquisition".
data "external" "ip_check" {
  count   = var.skip_ip_check ? 0 : 1
  program = ["bash", "${path.root}/scripts/ipam.sh", "check"]
  query   = { ip = var.ip, self = "sdr-indoor" }
}

resource "proxmox_virtual_environment_container" "indoor_acquisition" {
  node_name = var.node
  vm_id     = var.vmid
  pool_id   = var.pool_name

  description = "Indoor SDR acquisition (NWR whip + on-deck AIS dongle) — managed by Terraform; see module for the manual USB raw-conf lines"
  tags        = ["acquisition", "platform"]

  initialization {
    hostname = "sdr-indoor"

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
    # OS + a few apt SDR packages; serves samples, stores nothing.
    size = 8
  }

  cpu {
    cores        = 2
    architecture = "amd64"
  }

  memory {
    # SoapySDRServer/rtl_tcp are tiny; 1 GiB leaves room for a debug SatDump/
    # rtl_power session without touching beelink's other guests (pulse4 stays).
    dedicated = 1024
    swap      = 512
  }

  operating_system {
    template_file_id = var.template
    type             = "ubuntu"
  }

  features {
    nesting = true
  }

  # See the header comment — the sanctioned USB exception.
  unprivileged  = false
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
  triggers_replace = [var.ip, proxmox_virtual_environment_container.indoor_acquisition.network_interface[0].mac_address]
  depends_on       = [proxmox_virtual_environment_container.indoor_acquisition]

  provisioner "local-exec" {
    command = "bash ${path.root}/scripts/ipam.sh reserve ${var.ip} ${proxmox_virtual_environment_container.indoor_acquisition.network_interface[0].mac_address} sdr-indoor"
  }
}

resource "null_resource" "provision" {
  depends_on = [proxmox_virtual_environment_container.indoor_acquisition]

  triggers = {
    container_id   = proxmox_virtual_environment_container.indoor_acquisition.vm_id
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
    destination = "/tmp/provision-indoor.sh"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-indoor.sh && /tmp/provision-indoor.sh && rm -f /tmp/provision-indoor.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-indoor.sh.tpl", {
    devices             = var.devices
    indoor_sdr_watch_py = file("${path.module}/indoor_sdr_watch.py")
  })
}

output "ip" {
  value = var.ip
}

output "vmid" {
  value = var.vmid
}

# Keys-only: appends extra public keys to /root/.ssh/authorized_keys (keep-if-absent).
# Separate from null_resource.provision so it never triggers a re-provision.
resource "null_resource" "extra_keys" {
  depends_on = [proxmox_virtual_environment_container.indoor_acquisition]

  triggers = {
    container_id = proxmox_virtual_environment_container.indoor_acquisition.vm_id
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
