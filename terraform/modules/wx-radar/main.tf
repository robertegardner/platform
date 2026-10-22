# Tier 3 (extra) — wx-radar: rack LXC that serves the LibreWXR web clients and
# reverse-proxies the LibreWXR API. LibreWXR (a self-hosted RainViewer-API
# replacement) runs on rtx-ai.srvr (192.168.6.94:8080) over plain HTTP; this box
# runs nginx that (a) serves three static front-ends (Leaflet / MapLibre / React)
# + a shared core, and (b) proxies /v2, /public, /health to the upstream so the
# HTTPS page (radar.rg2.io via NPMplus) can load tiles without mixed-content/CORS.
# Container + nginx pattern copied from module.weather-compute; web-dir push +
# fileset hash trigger from module.goes-archive. No depends_on the upstream (a
# down LibreWXR is a runtime concern).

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
  query   = { ip = var.ip, self = "wx-radar" }
}

resource "proxmox_virtual_environment_container" "wx_radar" {
  node_name = var.node
  vm_id     = var.vmid
  pool_id   = var.pool_name

  description = "LibreWXR web clients + API reverse-proxy (radar.rg2.io) — managed by Terraform"
  tags        = ["radar", "platform"]

  initialization {
    hostname = "wx-radar"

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
  triggers_replace = [var.ip, proxmox_virtual_environment_container.wx_radar.network_interface[0].mac_address]
  depends_on       = [proxmox_virtual_environment_container.wx_radar]

  provisioner "local-exec" {
    command = "bash ${path.root}/scripts/ipam.sh reserve ${var.ip} ${proxmox_virtual_environment_container.wx_radar.network_interface[0].mac_address} wx-radar"
  }
}

resource "null_resource" "provision" {
  depends_on = [proxmox_virtual_environment_container.wx_radar]

  triggers = {
    container_id   = proxmox_virtual_environment_container.wx_radar.vm_id
    provision_hash = sha256(local.provision_script)
    # Re-push + re-deploy the static web root whenever any web asset changes.
    web_hash = sha256(join(",", [
      for f in fileset("${path.module}/web", "**") : filesha256("${path.module}/web/${f}")
    ]))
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
    destination = "/tmp/provision-wx-radar.sh"
  }

  # The whole static web root (shared core + the three front-ends). bpg's file
  # provisioner copies the directory -> /tmp/web; the script rsyncs it into
  # /var/www/radar. (The React app's Vite SOURCE lives outside web/; only its
  # built dist is placed under web/react/ before apply — keeps node_modules out.)
  provisioner "file" {
    source      = "${path.module}/web"
    destination = "/tmp"
  }

  # Single && chain so a failing script can't be masked by rm -f exiting 0
  # (remote-exec inline runs without set -e).
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-wx-radar.sh && /tmp/provision-wx-radar.sh && rm -f /tmp/provision-wx-radar.sh",
    ]
  }
}

locals {
  provision_script = templatefile("${path.module}/provision-wx-radar.sh.tpl", {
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
  depends_on = [proxmox_virtual_environment_container.wx_radar]

  triggers = {
    container_id = proxmox_virtual_environment_container.wx_radar.vm_id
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
