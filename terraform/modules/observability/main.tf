# observability — metrics for every platform host, in ONE place.
#
# Each host gets the distro prometheus-node-exporter (systemd + textfile
# collectors) and the platform-timers gauge script. Deliberately separate from the
# per-host provisioners: adding metrics must not re-run a host's whole provision
# (several are stale and one must not be applied while AIS/Meteor are paused), and
# one host can be (re)done with
#   terraform apply -target='module.observability.null_resource.install["<name>"]'
#
# No container dependency and no depends_on: this only needs SSH. The scrape job
# and the alert rules live in homelab-monitor (job `platform_node`,
# monitoring/rules/platform.yml) — a new host here needs a target line there.

terraform {
  required_providers {
    null = {
      source = "hashicorp/null"
    }
  }
}

resource "null_resource" "install" {
  for_each = var.hosts

  triggers = {
    host         = each.value.host
    install_hash = filesha256("${path.module}/install-observability.sh")
    timers_hash  = filesha256("${path.module}/platform-timers.sh")
  }

  connection {
    type        = "ssh"
    host        = each.value.host
    user        = each.value.user
    private_key = file(pathexpand(var.ssh_private_key_path))
    timeout     = "5m"
  }

  provisioner "file" {
    source      = "${path.module}/install-observability.sh"
    destination = "/tmp/install-observability.sh"
  }

  provisioner "file" {
    source      = "${path.module}/platform-timers.sh"
    destination = "/tmp/platform-timers.sh"
  }

  # remote-exec runs WITHOUT set -e — one && chain so a failure isn't masked.
  provisioner "remote-exec" {
    inline = [
      "${each.value.user == "root" ? "" : "sudo "}bash /tmp/install-observability.sh && rm -f /tmp/install-observability.sh /tmp/platform-timers.sh",
    ]
  }
}
