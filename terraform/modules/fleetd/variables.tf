# fleetd — rack LXC for the sdr-fleet state service (fleet.srvr). Skeleton-only
# provisioning: the app deploys from the sdr-fleet repo. Pattern: modules/dashboard.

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
  description = "Datastore for the root disk (LVM-thin — snapshot-capable for vzdump)"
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

variable "fleetd_port" {
  description = "Port the fleetd HTTP service listens on"
  type        = number
  default     = 8080
}

variable "mqtt_host" {
  description = "MQTT broker the fleet publishes to"
  type        = string
  default     = "emqx.srvr"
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
