# --- Proxmox connection (used by compute/distribution modules in later phases;
#     declared now so the provider config and tfvars are stable). ----------------
variable "pm_api_url" {
  description = "Proxmox API URL e.g. https://192.168.6.163:8006/api2/json"
  type        = string
}

variable "pm_api_token_id" {
  description = "Proxmox API token id e.g. deploy@pve!terraform"
  type        = string
}

variable "pm_api_token_secret" {
  description = "Proxmox API token secret (UUID)"
  type        = string
  sensitive   = true
}

variable "pm_node" {
  description = "Proxmox node name (thebeast)"
  type        = string
}

variable "pm_tls_insecure" {
  description = "Skip TLS verification against the Proxmox API"
  type        = bool
  default     = true
}

# --- LXC base config (compute/distribution containers) ------------------------
variable "vmid_base" {
  description = "Base vmid for platform LXCs (900+; homelab-monitor owns 800-820)"
  type        = number
  default     = 900
}

variable "lxc_template" {
  description = "LXC template file id"
  type        = string
  default     = "local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst"
}

variable "lxc_storage" {
  description = "Datastore for LXC root disks"
  type        = string
  default     = "local-lvm"
}

variable "pve_bridge" {
  description = "Proxmox bridge"
  type        = string
  default     = "vmbr0"
}

variable "pool_name" {
  description = "Proxmox resource pool for platform LXCs"
  type        = string
  default     = "platform"
}

variable "vlan_server" {
  description = "Server VLAN id — native untagged, MUST stay 0 (never 1)"
  type        = number
  default     = 0
}

variable "gw_server" {
  description = "Server VLAN gateway"
  type        = string
  default     = "192.168.6.1"
}

variable "prefix" {
  description = "Server VLAN prefix length"
  type        = number
  default     = 24
}

variable "ssh_public_key" {
  description = "Public key injected as the LXC root authorized key (deploy's key)"
  type        = string
}

# --- Distribution tier (rack Icecast) ------------------------------------------
variable "distribution_ip" {
  description = "Static IP of the distribution LXC (platform block .82+)"
  type        = string
  default     = "192.168.6.82"
}

variable "icecast_hostname" {
  description = "Public hostname Icecast advertises in listen URLs"
  type        = string
  default     = "icecast.rg2.io"
}

variable "icecast_source_password" {
  description = "Icecast source-client password (reuses the Pi's existing one)"
  type        = string
  sensitive   = true
}

variable "whisper_token" {
  description = "Bearer token for the remote faster-whisper host (scanner EMS transcription; same token as the radio captions). Empty leaves transcribe.env for manual fill (it is keep-if-absent)."
  type        = string
  sensitive   = true
  default     = ""
}

variable "icecast_admin_password" {
  description = "Icecast admin UI password"
  type        = string
  sensitive   = true
}

# --- Compute tier (rack LXCs) --------------------------------------------------
variable "scanner_compute_ip" {
  description = "Static IP of the scanner-compute LXC"
  type        = string
  default     = "192.168.6.83"
}

variable "radio_compute_ip" {
  description = "Static IP of the radio-compute LXC"
  type        = string
  default     = "192.168.6.84"
}

# --- Pi acquisition node (bare metal, SSH target) -----------------------------
variable "pi_host" {
  description = "Hostname/IP of the radio acquisition Pi (resolves from thebeast)"
  type        = string
  default     = "radio.srvr"
}

variable "pi_ssh_user" {
  description = "SSH user on the Pi (passwordless sudo for apt/systemctl)"
  type        = string
  default     = "rgardner"
}

# --- Weather-sat acquisition node (outdoor ADS-B Pi, p24) ---------------------
variable "wxsat_host" {
  description = "Hostname/IP of the Pi hosting the Meteor SmarTee dongle. UNUSED while Meteor is decommissioned (2026-11-17; see wxsat_retire_hosts). MOVED to poolpi 2026-08-23 (pool-side = the proven Meteor sky view; goes.srvr keeps the GOES dish). Was goes.srvr 07-12→08-23. Use the IP (thebeast reaches it directly)."
  type        = string
  default     = "192.168.6.63"
}

variable "wxsat_retire_hosts" {
  description = "Pis (name => IP) that still carry wxsat-* units from when they hosted the Meteor chain. While Meteor is decommissioned (no present wxsat device) module.pi_wxsat stops + disables those units there; nothing is deleted. 2026-11-22 survey: poolpi and radio.srvr each still ran wxsat-http + wxsat-prune.timer; goes.srvr was already fully disabled."
  type        = map(string)
  default = {
    poolpi = "192.168.6.63"
    radio  = "192.168.6.18"
  }
}

variable "wxsat_ssh_user" {
  description = "SSH user on the wxsat host (passwordless sudo for installs/systemctl)"
  type        = string
  default     = "rgardner"
}

# --- poolpi (Pi 4, main level): SoapyRemote sources ----------------------------
variable "poolpi_host" {
  description = "IP of poolpi, which serves the NOAA Weather Radio dongle (NWR001) over SoapyRemote since 2026-11-21."
  type        = string
  default     = "192.168.6.63"
}

variable "poolpi_ssh_user" {
  description = "SSH user on poolpi (passwordless sudo for installs/systemctl)"
  type        = string
  default     = "rgardner"
}

# --- GOES acquisition + decode node (dedicated Pi 5, goes.srvr) ---------------
variable "goes_host" {
  description = "Hostname/IP of the GOES Pi. Use the IP since goes.srvr may not resolve from thebeast/LXC."
  type        = string
  default     = "192.168.6.134"
}

variable "goes_ssh_user" {
  description = "SSH user on the GOES Pi (passwordless sudo for installs/systemctl)"
  type        = string
  default     = "rgardner"
}

variable "goes_archive_ip" {
  description = "Static IP of the goes-archive LXC (vmid_base+3)"
  type        = string
  default     = "192.168.6.85"
}

# --- ADS-B acquisition node (standalone outdoor Pi, p24) ----------------------
variable "adsb_host" {
  description = "Hostname/IP of the ADS-B decoder Pi (p24). Use the IP since p24.srvr may not resolve from thebeast/LXC."
  type        = string
  default     = "192.168.6.141"
}

variable "adsb_ssh_user" {
  description = "SSH user on p24 (passwordless sudo for installs/systemctl)"
  type        = string
  default     = "rgardner"
}

variable "adsb_feeder_ip" {
  description = "Static IP of the adsb-feeder LXC (vmid_base+4)"
  type        = string
  default     = "192.168.6.86"
}

# --- Weather station node (Davis Vantage on the Pi Zero, weather2) ------------
variable "weather_host" {
  description = "Hostname/IP of the weather Pi Zero (weather2). Use the IP since weather2.srvr may not resolve from thebeast/LXC."
  type        = string
  default     = "192.168.6.32"
}

variable "weather_ssh_user" {
  description = "SSH user on weather2 (passwordless sudo for installs/systemctl)"
  type        = string
  default     = "rgardner"
}

variable "weather_compute_ip" {
  description = "Static IP of the weather-compute LXC (vmid_base+5)"
  type        = string
  default     = "192.168.6.87"
}

variable "wx_radar_ip" {
  description = "Static IP of the wx-radar LXC (vmid_base+9) — LibreWXR web clients + API proxy"
  type        = string
  default     = "192.168.6.91"
}

variable "librewxr_upstream" {
  description = "host:port of the LibreWXR API (rtx-ai.srvr) that wx-radar reverse-proxies"
  type        = string
  default     = "192.168.6.94:8080"
}

variable "weather_cutover" {
  description = "pi-weather cutover flag — false stages the bridge idle; true performs the single-master switch (stop local weewx, start ser2net). Flip only at the coordinated cutover."
  type        = bool
  default     = false
}

variable "ssh_private_key_path" {
  description = "Private key thebeast's deploy user uses to reach the Pi"
  type        = string
  default     = "~/.ssh/id_ed25519"
}

# --- Dashboard tier (unified landing page, home.rg2.io) -----------------------
variable "dashboard_ip" {
  description = "Static IP of the dashboard LXC (vmid_base+6)"
  type        = string
  default     = "192.168.6.88"
}

variable "comics_display_ip" {
  description = "Static IP of the comics-display LXC (vmid_base+7)"
  type        = string
  default     = "192.168.6.89"
}

variable "indoor_acquisition_ip" {
  description = "Static IP of the indoor-acquisition LXC (vmid_base+8, on beelink-proxmox)"
  type        = string
  default     = "192.168.6.90"
}

variable "rf_inventory_ip" {
  description = "Static IP of the rf-inventory LXC (vmid_base+10) — RF-chain registry, rf.rg2.io"
  type        = string
  default     = "192.168.6.92"
}

variable "rf_inventory_repo_url" {
  description = "Git remote the rf-inventory LXC clones + pushes to (SSH form). Write-back needs a deploy key placed on-box at /etc/rf-inventory/deploy_key."
  type        = string
  default     = "git@github.com:robertegardner/platform.git"
}

variable "pm_node_beelink" {
  description = "Proxmox node hosting the indoor-acquisition LXC (the dongles are in its USB ports)"
  type        = string
  default     = "beelink-proxmox"
}

# --- fleetd tier (sdr-fleet state service, fleet.srvr) ------------------------
variable "fleetd_ip" {
  description = "Static IP of the fleetd LXC (vmid_base+11)"
  type        = string
  default     = "192.168.6.93"
}

# --- wx-page tier (unified weather page, wx.rg2.io) ----------------------------
variable "wx_page_ip" {
  description = "Static IP of the wx-page LXC (vmid_base+12) — unified weather page, wx.rg2.io"
  type        = string
  # NB: .6.95 is authentik-vm (homelab-monitor repo), .6.94 is rtx-ai — both already
  # allocated on the Server VLAN. .6.96 is the next free slot after the .82–.93 block.
  default     = "192.168.6.96"
}

# --- UniFi IPAM guardrail (terraform/scripts/unifi_ipam.py) --------------------
variable "unifi_user" {
  type      = string
  sensitive = true
}

variable "unifi_pass" {
  type      = string
  sensitive = true
}

variable "skip_ip_check" {
  type    = bool
  default = false
}

variable "extra_root_authorized_keys" {
  description = "Additional public keys appended to each LXC's /root/.ssh/authorized_keys (keep-if-absent). Default: the homelab-monitor log-analyst probe key (read-only fleet inventory + Update Manager)."
  type        = list(string)
  default     = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBjKhmbw5EgIVTg4CyuTA8evOEMx+ZKXYMqUzz58RD6h log-analyst@monitoring"]
}
