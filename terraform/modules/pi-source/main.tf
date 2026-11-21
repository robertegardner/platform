locals {
  provision_script = templatefile("${path.module}/provision-source.sh.tpl", {
    devices            = var.devices
    pi_source_watch_py = file("${path.module}/pi_source_watch.py")
  })
}

# Empty device set = nothing to do (and nothing is torn down: a dongle moved off
# this host leaves its unit behind, serving no device, until removed by hand).
resource "null_resource" "provision" {
  count = length(var.devices) > 0 ? 1 : 0

  triggers = {
    provision_hash = sha256(local.provision_script)
  }

  connection {
    type        = "ssh"
    host        = var.host
    user        = var.ssh_user
    private_key = file(pathexpand(var.ssh_private_key_path))
    timeout     = "10m"
  }

  provisioner "remote-exec" {
    inline = ["echo 'SSH ready on '$(hostname)"]
  }

  provisioner "file" {
    content     = local.provision_script
    destination = "/tmp/provision-source.sh"
  }

  # remote-exec runs without `set -e`: chain so a failure is not masked.
  provisioner "remote-exec" {
    inline = [
      "chmod +x /tmp/provision-source.sh && sudo /tmp/provision-source.sh && rm -f /tmp/provision-source.sh",
    ]
  }
}
