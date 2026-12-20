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

# --- Container (shared modules/lxc: UniFi IP check, container, IP reservation) ---
# OS + a few apt SDR packages; serves samples, stores nothing.
# SoapySDRServer/rtl_tcp are tiny; 1 GiB leaves room for a debug SatDump/
# rtl_power session without touching beelink's other guests (pulse4 stays).
# See the header comment — the sanctioned USB exception.
module "ct" {
  source = "../lxc"

  name        = "sdr-indoor"
  description = "Indoor SDR acquisition (NWR whip + on-deck AIS dongle) — managed by Terraform; see module for the manual USB raw-conf lines"
  tags        = ["acquisition", "platform"]

  disk_gb   = 8
  cores     = 2
  memory_mb = 1024
  swap_mb   = 512
  # The ONE sanctioned privileged container (USB passthrough).
  # Future unprivileged migration path: configure host-side udev rules for RTL
  # USB nodes plus lxc.idmap entries on beelink-proxmox, then test USB replug
  # and usbreset recovery before flipping unprivileged = true.
  unprivileged = false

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
  from = proxmox_virtual_environment_container.indoor_acquisition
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
