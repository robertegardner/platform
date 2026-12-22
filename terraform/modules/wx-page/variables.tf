# wx-page — rack LXC serving the unified weather page (wx.rg2.io): wx.py
# aggregator + static front-end behind nginx, which also same-origin-proxies
# the LibreWXR and GOES APIs. Container pattern copied from modules/wx-radar.

variable "vmid" {
  description = "Container vmid"
  type        = number
}

variable "ip" {
  description = "Static IPv4 of the container"
  type        = string
}

variable "prefix" {
  description = "IPv4 prefix length"
  type        = number
  default     = 24
}

variable "gw" {
  description = "IPv4 gateway"
  type        = string
}

variable "vlan_id" {
  description = "VLAN id (Server = 0, native untagged)"
  type        = number
}

variable "node" {
  description = "Proxmox node name"
  type        = string
}

variable "storage" {
  description = "Datastore for the root disk"
  type        = string
}

variable "template" {
  description = "LXC template file id"
  type        = string
}

variable "bridge" {
  description = "Proxmox bridge"
  type        = string
}

variable "pool_name" {
  description = "Proxmox resource pool (null = none; deploy token lacks Pool.Allocate)"
  type        = string
  default     = null
}

variable "ssh_public_key" {
  description = "Public key for the container root user"
  type        = string
}

variable "ssh_private_key_path" {
  description = "Private key used to provision over SSH"
  type        = string
}

variable "librewxr_upstream" {
  description = "host:port of the LibreWXR API that nginx reverse-proxies (rtx-ai.srvr)"
  type        = string
  default     = "192.168.6.94:8080"
}

variable "goes_upstream" {
  description = "host:port of the goes-archive gallery proxied at /api/goes/ (local GOES overlay layers)"
  type        = string
  default     = "192.168.6.85:8095"
}

variable "alert_upstream" {
  description = "host:port of the wx-alert server proxied at /api/alert (radio-compute)"
  type        = string
  default     = "192.168.6.84:8090"
}

variable "skip_ip_check" {
  type    = bool
  default = false
}

variable "extra_root_authorized_keys" {
  description = "Additional public keys appended to /root/.ssh/authorized_keys (keep-if-absent)."
  type        = list(string)
  default     = []
}
