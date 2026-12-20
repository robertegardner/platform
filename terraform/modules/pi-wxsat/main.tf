# pi-wxsat — Meteor LRPT retirement guard (provisioning code retired in PR 6).
# DECOMMISSIONED 2026-11-17: the registry carries no present wxsat device, so
# only `retire` (below) remains to stop + disable leftover wxsat-* units.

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
