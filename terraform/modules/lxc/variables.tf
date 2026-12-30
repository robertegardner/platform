variable "name" {
  description = "Hostname; also the name used for the UniFi IP check and reservation"
  type        = string
}

variable "description" {
  description = "Proxmox notes line"
  type        = string
}

variable "tags" {
  description = "Proxmox tags (always include \"platform\" — the deploy token cannot use pools)"
  type        = list(string)
}

variable "vmid" {
  type = number
}

variable "node" {
  description = "Cluster node. Root main.tf resolves this from where the container actually is (local.ct_node)"
  type        = string
}

variable "pool_name" {
  description = "Proxmox resource pool (null = none; deploy token lacks Pool.Allocate)"
  type        = string
  default     = null
}

variable "ip" {
  type = string
}

variable "prefix" {
  type    = number
  default = 24
}

variable "gw" {
  type = string
}

variable "vlan_id" {
  description = "0 = Server VLAN, native untagged. Never 1."
  type        = number
}

variable "bridge" {
  type = string
}

variable "storage" {
  type = string
}

variable "template" {
  type = string
}

variable "ssh_public_key" {
  description = "Injected into root's authorized_keys at create time; must pair with the provisioners' private key"
  type        = string
}

variable "disk_gb" {
  type = number
}

variable "cores" {
  type = number
}

variable "memory_mb" {
  type = number
}

variable "swap_mb" {
  type = number
}

variable "unprivileged" {
  description = "Leave true. sdr-indoor (USB passthrough) is the one sanctioned exception"
  type        = bool
  default     = true
}

variable "nesting" {
  description = "Ubuntu 24.04 systemd sandboxing (PrivateTmp, ProtectSystem) and Docker require nesting=true in unprivileged LXCs"
  type        = bool
  default     = true
}

variable "firewall" {
  description = "Proxmox NIC firewall flag (opt-in per LXC once PVE firewall rules are declared)"
  type        = bool
  default     = false
}

variable "skip_ip_check" {
  type    = bool
  default = false
}

variable "dns_servers" {
  description = "Resolvers written to the container's /etc/resolv.conf: the two AdGuards, never a public one"
  type        = list(string)
  default     = ["192.168.6.52", "192.168.6.53"]
}

variable "dns_domain" {
  description = "Search domain (bare names like emqx resolve as emqx.srvr)"
  type        = string
  default     = "srvr"
}
