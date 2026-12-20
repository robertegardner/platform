# Tier 3 — Radio compute (rack LXC 902, 192.168.6.84): FM mux/stereo + AM +
# Meteor/wxsat (SatDump), consuming samples over SoapyRemote from the Pi.
# This module provisions the TOOLCHAIN + registry-rendered source envs only;
# the radio repo's own deploy.sh owns app code (two-cadence rule). Nothing is
# started here — the dx-R2 is claimed by the live radio on the Pi until the
# radio-domain cutover, and the HF+ / RTL v4 join via registry flips when the
# hardware arrives. Pattern copied from module.distribution.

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

  name        = "radio-compute"
  description = "Radio compute: FM mux/stereo + AM + SatDump — managed by Terraform"
  tags        = ["platform", "radio"]

  disk_gb   = 32
  cores     = 4
  memory_mb = 4096
  swap_mb   = 2048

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
  from = proxmox_virtual_environment_container.radio_compute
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
    destination = "/root/.provision/provision-radio.sh"
  }

  # SatDump is a long source build on the first run. Single && chain: inline
  # lines run as one generated script WITHOUT set -e, so an unchained failing
  # script would be masked by the rm -f exiting 0 and the resource would
  # falsely report success (bit us 2026-06-10).
  provisioner "remote-exec" {
    inline = [
      "chmod 0700 /root/.provision/provision-radio.sh && (trap 'rm -f /root/.provision/provision-radio.sh' EXIT; /root/.provision/provision-radio.sh)",
    ]
  }
}

locals {
  devices_rendered = {
    for id, d in var.devices : id => merge(d, {
      remote_driver = replace(d.soapy_args, "driver=", "")
      sample_rate   = try(d.sample_rate_default, try(d.sample_rate_max, 2400000))
    })
  }

  # The wxsat domain holds exactly one device (the Nooelec on p24); null when absent.
  wxsat_dev = try(one(values(var.wxsat_devices)), null)

  provision_script = templatefile("${path.module}/provision-radio.sh.tpl", {
    devices                 = local.devices_rendered
    icecast_host            = var.icecast_host
    icecast_port            = var.icecast_port
    icecast_source_password = var.icecast_source_password
    pi_host                 = var.pi_host
    noaa_stream_py          = file("${path.module}/noaa_stream.py")
    wx_watch_sh             = file("${path.module}/wx_watch.sh")
    fm_watch_sh             = file("${path.module}/fm_watch.sh")
    wx_alert_py             = file("${path.module}/wx_alert.py")
    fm_multi_py             = file("${path.module}/fm_multi.py")
    fm_multi_html           = file("${path.module}/fm_multi.html")

    # Weather-sat (Meteor LRPT) — rack decode of p24's rtl_tcp. Empty wxsat
    # domain => wxsat_enabled false => the provisioner block is skipped.
    wxsat_enabled      = local.wxsat_dev != null
    wxsat_rtltcp_host  = try(local.wxsat_dev.host, "p24.srvr")
    wxsat_rtltcp_port  = try(local.wxsat_dev.port, 1234)
    wxsat_freq_hz      = try(local.wxsat_dev.freq_hz, 137900000)
    wxsat_samplerate   = try(local.wxsat_dev.sample_rate_default, 1024000)
    wxsat_record_py    = file("${path.module}/wxsat_record_rtltcp.py")
    wxsat_predict_py   = file("${path.module}/wxsat_predict.py")
    wxsat_scheduler_py = file("${path.module}/wxsat_scheduler.py")
    wxsat_capture_sh   = file("${path.module}/wxsat_capture_rack.sh")
    wxsat_live_py      = file("${path.module}/wxsat_live.py")
    wxsat_notify_py    = file("${path.module}/wxsat_notify.py")
    wxsat_sync_py       = file("${path.module}/wxsat_sync.py")
    wxsat_live_relay_py = file("${path.module}/wxsat_live_relay.py")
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

# Meteor decommissioned 2026-11-17: with no present wxsat device the provisioner's
# wxsat block is skipped, which left wxsat-sync.timer (ssh to poolpi every 5 min)
# and wxsat-live-relay running on the box. This stops + disables them and nothing
# else: /var/lib/sdr-streams/wxsat (the decoded imagery radio.rg2.io/wxsat serves),
# /opt/wxsat and wxsat.env stay. Separate from null_resource.provision so retiring
# Meteor never re-runs the radio provisioner (no FM / NOAA restart):
#   terraform apply -target='module.radio_compute.null_resource.wxsat_retire[0]'
# No depends_on / container trigger: like module.observability it only needs SSH.
locals {
  wxsat_retire_units  = ["wxsat-sync.timer", "wxsat-sync.service", "wxsat-live-relay.service"]
  wxsat_retire_script = file("${path.module}/../pi-wxsat/wxsat_retire.sh")
}

resource "null_resource" "wxsat_retire" {
  count = local.wxsat_dev == null ? 1 : 0

  triggers = {
    script_hash = sha256(local.wxsat_retire_script)
    units       = join(" ", local.wxsat_retire_units)
  }

  connection {
    type        = "ssh"
    host        = var.ip
    user        = "root"
    private_key = file(pathexpand(var.ssh_private_key_path))
    timeout     = "5m"
  }

  provisioner "file" {
    content     = local.wxsat_retire_script
    destination = "/tmp/wxsat-retire.sh"
  }

  # remote-exec runs WITHOUT set -e — chain so a failure isn't masked as success.
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/wxsat-retire.sh && /tmp/wxsat-retire.sh ${join(" ", local.wxsat_retire_units)} && rm -f /tmp/wxsat-retire.sh",
    ]
  }
}
