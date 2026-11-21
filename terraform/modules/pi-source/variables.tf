# pi-source — SoapyRemote source servers on a bare-metal Pi that is NOT the attic
# radio Pi (that one has its own module with vendor drivers). One
# `sdr-source@<device>` per registry device homed on this host, on the registry
# port. RTL dongles only: everything is stock apt. No container; never
# destroy/recreate the host.

variable "host" {
  description = "IP of the Pi (thebeast reaches it directly)"
  type        = string
}

variable "ssh_user" {
  description = "SSH user on the Pi (passwordless sudo for installs/systemctl)"
  type        = string
}

variable "ssh_private_key_path" {
  description = "Private key thebeast's deploy user uses to reach the Pi"
  type        = string
}

variable "devices" {
  description = "Registry devices homed on this host with transport soapy-remote"
  type        = any
}
