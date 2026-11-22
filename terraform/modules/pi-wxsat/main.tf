# Tier 1 (extra) — Weather-sat acquisition on the OUTDOOR ADS-B Pi (p24).
# Bare metal: null_resource + remote-exec over SSH, NO container. p24 is a live
# ADS-B feeder — never destroy/recreate; everything here is build-if-absent and
# selects the Nooelec strictly by its unique serial so the ADS-B dongles are
# never touched.
#
# DECOMMISSIONED 2026-11-17: the registry carries no present wxsat device, so
# `provision` below is count = 0 and `retire` (end of file) is what applies.

# --- Retirement ----------------------------------------------------------------
# The inverse of `provision`, and mutually exclusive with it: while no wxsat
# device is present, each host in var.retire_hosts gets its leftover wxsat-*
# units stopped + disabled (wxsat_retire.sh — nothing is deleted: captures, env
# files and unit files stay). Without this, present:false only made `provision`
# a no-op and left wxsat-http + wxsat-prune.timer running on the Pi. One host:
#   terraform apply -target='module.pi_wxsat.null_resource.retire["poolpi"]'
# The script refuses any unit that is not wxsat-*, so on poolpi the NOAA Weather
# Radio source (module.pi_source_poolpi) is never touched.
locals {
  retire_units = [
    "wxsat-scheduler.service",
    "wxsat-orbcomm.service",
    "wxsat-downtime.service",
    "wxsat-rtltcp.service",
    "wxsat-http.service",
    "wxsat-prune.timer",
    "wxsat-prune.service",
  ]
  retire_script = file("${path.module}/wxsat_retire.sh")
}

resource "null_resource" "retire" {
  for_each = length(var.devices) == 0 ? var.retire_hosts : {}

  triggers = {
    host        = each.value
    script_hash = sha256(local.retire_script)
    units       = join(" ", local.retire_units)
  }

  connection {
    type        = "ssh"
    host        = each.value
    user        = var.ssh_user
    private_key = file(pathexpand(var.ssh_private_key_path))
    timeout     = "5m"
  }

  provisioner "file" {
    content     = local.retire_script
    destination = "/tmp/wxsat-retire.sh"
  }

  # remote-exec runs WITHOUT set -e — chain so a failure isn't masked as success.
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/wxsat-retire.sh && sudo /tmp/wxsat-retire.sh ${join(" ", local.retire_units)} && rm -f /tmp/wxsat-retire.sh",
    ]
  }
}

# --- Provisioning (only while a wxsat device is present) -------------------------
locals {
  # The wxsat domain holds exactly one device (nooelec-wx). one() errors if that
  # ever stops being true, which is the signal we want.
  dev = one(values(var.devices))

  provision_script = templatefile("${path.module}/provision-wxsat.sh.tpl", {
    serial     = try(local.dev.serial, "wxsat0001")
    bind_addr  = var.rtltcp_bind
    port       = try(local.dev.port, 1234)
    gain       = var.rtltcp_gain
    radio_user = var.ssh_user
    # Pi-local capture stack (2026-07-02): shared modules come from
    # radio-compute so there is ONE source of truth for predict/record/live.
    wxsat_predict_py   = file("${path.module}/../radio-compute/wxsat_predict.py")
    wxsat_record_py    = file("${path.module}/../radio-compute/wxsat_record_rtltcp.py")
    wxsat_live_py      = file("${path.module}/../radio-compute/wxsat_live.py")
    wxsat_scheduler_py = file("${path.module}/wxsat_scheduler_pi.py")
    wxsat_capture_sh   = file("${path.module}/wxsat_capture_pi.sh")
    wxsat_downtime_py  = file("${path.module}/wxsat_downtime.py")
    orbcomm_predict_py = file("${path.module}/orbcomm_predict.py")
    wxsat_orbcomm_py   = file("${path.module}/wxsat_orbcomm.py")
  })
}

resource "null_resource" "provision" {
  # No-op when no wxsat device is present (e.g. shelved): don't touch p24.
  count = length(var.devices) > 0 ? 1 : 0

  triggers = {
    provision_hash = sha256(local.provision_script)
    devices        = jsonencode(var.devices)
  }

  connection {
    type        = "ssh"
    host        = var.wxsat_host
    user        = var.ssh_user
    private_key = file(pathexpand(var.ssh_private_key_path))
    timeout     = "20m"
  }

  provisioner "remote-exec" {
    inline = ["echo 'SSH ready on '$(hostname)"]
  }

  provisioner "file" {
    content     = local.provision_script
    destination = "/tmp/provision-wxsat.sh"
  }

  # remote-exec runs WITHOUT set -e — chain so a failure isn't masked as success.
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-wxsat.sh && sudo /tmp/provision-wxsat.sh && rm -f /tmp/provision-wxsat.sh",
    ]
  }
}
