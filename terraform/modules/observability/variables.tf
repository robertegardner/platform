variable "hosts" {
  description = "Hosts to instrument: name => { host = address, user = ssh user (root, or a user with passwordless sudo) }"
  type = map(object({
    host = string
    user = string
  }))
}

variable "ssh_private_key_path" {
  description = "Private key thebeast's deploy user uses to reach the hosts"
  type        = string
}
