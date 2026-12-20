# Tier 3 — Scanner compute (rack LXC 901, 192.168.6.83): P25 decode (op25) +
# later AIS/ACARS/ATC, consuming samples over SoapyRemote from the acquisition
# Pi. Interim source is the rtl-2838 (the dongle SDRTrunk used Pi-side); the
# Airspy R2 joins by flipping the registry — same transport, same client path.
# Pattern copied from module.distribution / homelab-monitor's module.monitoring.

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

  name        = "scanner-compute"
  description = "Scanner compute: op25 P25 decode + scanner domain jobs — managed by Terraform"
  tags        = ["platform", "scanner"]

  disk_gb   = 16
  cores     = 2
  memory_mb = 2048
  swap_mb   = 1024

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
  from = proxmox_virtual_environment_container.scanner_compute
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
    devices        = jsonencode(var.devices)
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
    destination = "/root/.provision/provision-scanner.sh"
  }

  # op25 pulls the gnuradio dev stack and compiles — allow a long first run.
  # Single && chain: inline lines run as one generated script WITHOUT set -e,
  # so an unchained failing script would be masked by the rm -f exiting 0 and
  # the resource would falsely report success (bit us 2026-06-10).
  provisioner "remote-exec" {
    inline = [
      "chmod 0700 /root/.provision/provision-scanner.sh && (trap 'rm -f /root/.provision/provision-scanner.sh' EXIT; /root/.provision/provision-scanner.sh)",
    ]
  }
}

locals {
  # remote:driver=<x> for each device, derived from the registry soapy_args
  # (e.g. "driver=rtlsdr" -> "rtlsdr"). Bare driver=remote would make the
  # server open its first enumerable device — always select explicitly.
  devices_rendered = {
    for id, d in var.devices : id => merge(d, {
      remote_driver = replace(d.soapy_args, "driver=", "")
      sample_rate   = try(d.sample_rate_default, try(d.sample_rate_max, 2400000))
    })
  }

  # The device the decode units bind to. Sorted-first is deliberate: when the
  # Airspy R2 flips present alongside the interim rtl-2838, "airspy-r2" sorts
  # first and the units retarget to it on re-apply.
  active_source = length(var.devices) > 0 ? sort(keys(var.devices))[0] : ""

  provision_script = templatefile("${path.module}/provision-scanner.sh.tpl", {
    devices                 = local.devices_rendered
    active_source           = local.active_source
    icecast_host            = var.icecast_host
    icecast_port            = var.icecast_port
    icecast_source_password = var.icecast_source_password
    whisper_token           = var.whisper_token
    rtltcp_bridge_py        = file("${path.module}/rtltcp_bridge.py")
    monitor_stream_py       = file("${path.module}/monitor_stream.py")
    acarsdec_soapy_c        = file("${path.module}/acarsdec-soapy.c")
    vdl2_feed_py            = file("${path.module}/vdl2_feed.py")
    ais_watch_sh            = file("${path.module}/ais_watch.sh")
    op25_watch_sh           = file("${path.module}/op25_watch.sh")
    r2_watch_sh             = file("${path.module}/r2_watch.sh")
    r2_mode_sh              = file("${path.module}/r2_mode.sh")
    r2_return_sh            = file("${path.module}/r2_return.sh")
    p25_db_py               = file("${path.module}/p25_db.py")
    p25_recorder_py         = file("${path.module}/p25_recorder.py")
    p25_archive_py          = file("${path.module}/p25_archive.py")
    live_filter_py          = file("${path.module}/live_filter.py")
    p25_archive_html        = file("${path.module}/p25_archive.html")
    moswin_inference_py     = file("${path.module}/moswin_inference.py")
    tg_overrides_py         = file("${path.module}/tg_overrides.py")
    tg_store_py             = file("${path.module}/tg_store.py")
    tg_activity_py          = file("${path.module}/tg_activity.py")
    rr_import_py            = file("${path.module}/rr_import.py")
    tg_export_py            = file("${path.module}/tg_export.py")
    tg_git_py               = file("${path.module}/tg_git.py")
    tg_http_py              = file("${path.module}/tg_http.py")
    tg_edit_js              = file("${path.module}/tg_edit.js")
    p25_talkgroups_html     = file("${path.module}/p25_talkgroups.html")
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
