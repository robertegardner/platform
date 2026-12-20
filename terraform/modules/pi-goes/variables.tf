# pi-goes — provisions the GOES-reception Pi (goes.srvr): Nooelec SmArTee +
# Sawbird GOES LNA + dish. UNLIKE every other tier-1 node, this Pi DECODES:
# GOES is geostationary/continuous, so SatDump runs `live goes_hrit` here. Bare
# metal, like pi-acquisition/pi-wxsat: no container. The rack LXC goes-archive
# rsync-pulls the products and serves the gallery + weather2 API.

variable "goes_host" {
  description = "Hostname/IP of the GOES Pi (goes.srvr)"
  type        = string
}

variable "ssh_user" {
  description = "SSH user on the GOES Pi (passwordless sudo for installs/systemctl)"
  type        = string
}

variable "ssh_private_key_path" {
  description = "Private key thebeast's deploy user uses to reach the GOES Pi"
  type        = string
}

variable "devices" {
  description = "The goes-domain device subset (exactly one: goes)"
  type        = any
}

variable "prune_retention_hours" {
  description = "FALLBACK retention: keep this many hours of goes_output when the rack's pull confirmation (.last-pull-ok stamp) is missing or stale — a rack outage must never lose unarchived products"
  type        = number
  default     = 24
}

variable "prune_synced_retention_hours" {
  description = "Fast retention for products a goes-pull stamp confirms the rack has already rsync'd (the 29G SD also hosts wxsat captures at ~478MB/pass — keep this short)"
  type        = number
  default     = 3
}

variable "goes_output_dir" {
  description = "SatDump live output dir on the Pi"
  type        = string
  default     = "/home/rgardner/goes_output"
}

variable "output_tmpfs_mb" {
  description = "Size in MiB for the tmpfs mount at goes_output_dir (eliminates ~13.3 GB/day microSD wear on Pi 5; 0 disables tmpfs)"
  type        = number
  default     = 2048
}

# --- AIS on the GOES Pi (temporary interim, 2026-07) ------------------------
# The AIS RTL v4 (serial AIS001) is being relocated outdoors onto goes.srvr as a
# stop-gap until the attic 5120-split seat (rtl-v4-ais-attic) is built. goes.srvr
# reaches the rack over a jittery ~40 Mbps wireless bridge, so unlike the indoor
# LXC we do NOT ship raw IQ (rtl_tcp) — AIS-catcher DECODES on the Pi and forwards
# tiny NMEA to the rack (mirrors how GOES itself decodes local + ships small).
# Present-gated: 0 devices (present:false) => the provisioner writes no AIS unit.
variable "ais_devices" {
  description = "The AIS device homed on goes.srvr (0 or 1: rtl-v4-ais-goes). Present-gated — empty means no AIS-catcher unit is laid down."
  type        = any
  default     = {}
}

variable "ais_nmea_host" {
  description = "Rack host (scanner-compute .83) that AIS-catcher on the Pi forwards decoded NMEA to over UDP"
  type        = string
  default     = ""
}

variable "ais_nmea_port" {
  description = "UDP port on ais_nmea_host that receives the Pi's decoded AIS NMEA"
  type        = number
  default     = 10110
}
