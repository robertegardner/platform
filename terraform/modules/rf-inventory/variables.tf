# rf-inventory — rack LXC serving the living RF-chain registry (rf.rg2.io).
# A stdlib-Python http.server: a Node-RED-style editor (/) + an offline phone
# schematic (/view + exported docs/rf-inventory.html) over ONE data file
# (terraform/registry/rf_inventory.json). References devices.json (unchanged) and
# flags drift. Container pattern copied from modules/dashboard.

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

variable "rf_port" {
  description = "Port the rf-inventory HTTP service listens on"
  type        = number
  default     = 8080
}

variable "repo_url" {
  description = "Git remote the LXC clones + pushes to (SSH form; write-back needs a deploy key placed at /etc/rf-inventory/deploy_key). Empty = no repo checkout (save-to-disk only, no commit/push)."
  type        = string
  default     = "git@github.com:robertegardner/platform.git"
}

variable "git_branch" {
  description = "Branch the LXC commits + pushes RF-inventory changes to (never main)"
  type        = string
  default     = "rf-inventory"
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
