# Tier 3 (extra) — wx-page: unified LAN weather page (wx.rg2.io) unifying the Davis
# SDR live feed, HA helpers, forecasts, NWS alerts, LibreWXR radar, and self-received
# GOES imagery. nginx serves the static front-end + same-origin-proxies the LibreWXR
# (/v2, /public, /health) and GOES (/goes) APIs; wx.py (stdlib Python aggregator,
# MQTT + HA + alerts in, JSON/SSE/eink.png out) runs under systemd behind it.
# Container + nginx pattern copied from module.wx-radar; wx.py push + hash trigger
# alongside the existing web-dir push. No depends_on the upstreams: a down
# radar/GOES/HA is a runtime concern.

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
  query   = { ip = var.ip, self = "wx-page" }
}

resource "proxmox_virtual_environment_container" "wx_page" {
  node_name = var.node
  vm_id     = var.vmid
  pool_id   = var.pool_name

  description = "Unified weather page (wx.rg2.io) — managed by Terraform"
  tags        = ["weather", "platform"]

  initialization {
    hostname = "wx-page"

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
    # static web assets + a modest nginx proxy_cache for tiles.
    size = 8
  }

  cpu {
    cores        = 1
    architecture = "amd64"
  }

  memory {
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

  unprivileged  = true
  started       = true
  start_on_boot = true

  lifecycle {
    ignore_changes = [tags, initialization[0].user_account, operating_system[0].template_file_id]

    precondition {
      condition     = var.skip_ip_check ? true : data.external.ip_check[0].result.conflict == "false"
      error_message = "IP ${var.ip} already assigned in UniFi to ${try(data.external.ip_check[0].result.owner, "?")} — pick a free address or set skip_ip_check=true."
    }
  }
}

# --- Reserve the IP in UniFi once the container has a MAC --------------------
resource "terraform_data" "ip_reservation" {
  triggers_replace = [var.ip, proxmox_virtual_environment_container.wx_page.network_interface[0].mac_address]
  depends_on       = [proxmox_virtual_environment_container.wx_page]

  provisioner "local-exec" {
    command = "bash ${path.root}/scripts/ipam.sh reserve ${var.ip} ${proxmox_virtual_environment_container.wx_page.network_interface[0].mac_address} wx-page"
  }
}

resource "null_resource" "provision" {
  depends_on = [proxmox_virtual_environment_container.wx_page]

  triggers = {
    container_id   = proxmox_virtual_environment_container.wx_page.vm_id
    provision_hash = sha256(local.provision_script)
    # Re-push + re-deploy the static web root whenever any web asset changes.
    web_hash = sha256(join(",", [
      for f in fileset("${path.module}/web", "**") : filesha256("${path.module}/web/${f}")
    ]))
    # Re-push + restart wx.py whenever the aggregator source changes.
    wx_hash = filesha256("${path.module}/wx.py")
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
    destination = "/tmp/provision-wx-page.sh"
  }

  # The whole static web root. bpg's file provisioner copies the directory ->
  # /tmp/web; the script rsyncs it into /var/www/wx.
  provisioner "file" {
    source      = "${path.module}/web"
    destination = "/tmp"
  }

  # The wx.py aggregator; the script installs it to /opt/wx-page/wx.py.
  provisioner "file" {
    source      = "${path.module}/wx.py"
    destination = "/tmp/wx.py"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-wx-page.sh && /tmp/provision-wx-page.sh && rm -f /tmp/provision-wx-page.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-wx-page.sh.tpl", {
    librewxr_upstream = var.librewxr_upstream
    goes_upstream     = var.goes_upstream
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
  depends_on = [proxmox_virtual_environment_container.wx_page]

  triggers = {
    container_id = proxmox_virtual_environment_container.wx_page.vm_id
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
