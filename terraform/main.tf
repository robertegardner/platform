# Root — reads the device registry and wires the four modules.
#
# The device registry is the source of truth for what is plugged in, where it is
# served, and who owns it (it replaces the dead RF switch). The provisioner only
# iterates devices marked `present: true`, so flipping a device to present and
# re-applying is how each new tuner joins the platform.

locals {
  registry        = jsondecode(file("${path.root}/registry/devices.json"))
  present_devices = { for id, d in local.registry.devices : id => d if d.present }

  # Each device is owned by exactly one compute domain (architecture doc); the
  # compute modules render their client configs from their domain's devices.
  scanner_devices = { for id, d in local.present_devices : id => d if d.domain == "scanner" }
  radio_devices   = { for id, d in local.present_devices : id => d if d.domain == "radio" }
  # Weather-sat domain (Meteor LRPT) — its own domain so it stays out of the
  # radio-compute device loops. EMPTY since the 2026-11-17 decommission: that is
  # what switches pi_wxsat and radio_compute from provisioning to retiring.
  wxsat_devices = { for id, d in local.present_devices : id => d if d.domain == "wxsat" }
  # GOES geostationary downlink lives on a dedicated Pi (goes.srvr) that DECODES
  # live (SatDump goes_hrit) — its own domain so it stays out of the radio loops.
  # The rack LXC goes-archive pulls the products and serves the gallery + weather2.
  goes_devices = { for id, d in local.present_devices : id => d if d.domain == "goes" }
  # ADS-B lives on the standalone outdoor Pi (p24) that DECODES both bands
  # (readsb 1090 + dump978-fa 978) and ships Beast to the rack adsb-feeder LXC,
  # which runs ultrafeeder (the hub) — its own domain, out of the other loops.
  adsb_devices = { for id, d in local.present_devices : id => d if d.domain == "adsb" }
  # Weather: the Davis Vantage station on the Pi Zero (weather2). The Zero is a
  # thin serial-over-TCP bridge; the rack weather-compute LXC runs weewx + the
  # web + uploads. Own domain, out of the SDR loops.
  weather_devices = { for id, d in local.present_devices : id => d if d.domain == "weather" }
  # Indoor acquisition: dongles physically in beelink-proxmox's USB ports,
  # served by the sdr-indoor LXC. Selected by HOST (not domain) — the NWR and
  # on-deck AIS dongles belong to different consumer domains but share the box.
  indoor_devices = { for id, d in local.present_devices : id => d if lookup(d, "host", "") == "sdr-indoor" }
  # Dongles on poolpi served over SoapyRemote (the NOAA Weather Radio RTL since
  # 2026-11-21). Its retired rtl-tcp Meteor seat is not part of this set.
  poolpi_devices = { for id, d in local.present_devices : id => d if lookup(d, "host", "") == "poolpi.srvr" && lookup(d, "transport", "") == "soapy-remote" }
  # Extra dongles homed on the attic Pi itself (host == radio.srvr) outside the
  # radio/scanner domains — e.g. the staged V4/AIS attic seat (rtl-tcp served).
  pi_hosted_extras = { for id, d in local.present_devices : id => d if lookup(d, "host", "") == "radio.srvr" }
  # AIS temporarily relocated onto the GOES Pi (interim, 2026-07 — until the
  # attic 5120 split). Served by pi_goes as a LOCAL AIS-catcher decode that
  # forwards NMEA to the rack (goes.srvr's uplink is a wireless bridge, so no raw
  # IQ). Present-gated: empty until rtl-v4-ais-goes flips present:true.
  goes_ais_devices = { for id, d in local.present_devices : id => d if lookup(d, "host", "") == "goes.srvr" && d.domain == "ais" }
}

# Where each platform LXC lives RIGHT NOW. Containers float between cluster
# nodes (migrated for host reboots/maintenance), so no module pins a node: each
# resolves its vmid here and only falls back to var.pm_node for a container that
# does not exist yet (first create). The provider still reads a container at the
# node recorded in STATE, so after a migration run `tools/tf-follow-node.py` on
# thebeast first — otherwise the plan sees the container as deleted.
data "proxmox_virtual_environment_containers" "cluster" {}

locals {
  ct_node = { for c in data.proxmox_virtual_environment_containers.cluster.containers : tostring(c.vm_id) => c.node_name }
}

# Tier 1 — Acquisition (Pi, bare metal). NO container resource.
module "pi_acquisition" {
  source = "./modules/pi-acquisition"

  pi_host              = var.pi_host
  ssh_user             = var.pi_ssh_user
  ssh_private_key_path = var.ssh_private_key_path
  # ONLY the SoapyRemote SDR sources this Pi (radio.srvr) actually serves — the
  # radio + scanner domains (dx-r2/hf-plus/airspy-r2, each with a `port`). Handing
  # it ALL present_devices broke `templatefile` on any full plan/apply: the goes /
  # adsb-* / davis-vantage devices (served by pi_goes/pi_adsb/pi_weather) carry no
  # `port`, and provision-pi.sh.tpl dereferences `${dev.port}` unconditionally.
  devices = merge(local.radio_devices, local.scanner_devices, local.pi_hosted_extras)
}

# Tier 1 (extra) — Weather-sat (Meteor LRPT) acquisition. DECOMMISSIONED
# 2026-11-17: local.wxsat_devices is empty (nooelec-wx is present:false +
# retired), so the module provisions nothing and instead RETIRES the leftover
# wxsat-* units (stop + disable only) on each host in var.wxsat_retire_hosts —
# `-target='module.pi_wxsat.null_resource.retire["<name>"]'`. No apply of this
# module can re-enable Meteor while the registry says retired.
module "pi_wxsat" {
  source = "./modules/pi-wxsat"

  wxsat_host           = var.wxsat_host
  ssh_user             = var.wxsat_ssh_user
  ssh_private_key_path = var.ssh_private_key_path
  devices              = local.wxsat_devices
  retire_hosts         = var.wxsat_retire_hosts
}

# Tier 1 (extra) — SoapyRemote sources on poolpi (bare metal, no container):
# NWR001 -> radio-compute's wx-test-stream -> /wx.mp3. Independent of pi_wxsat
# (the decommissioned Meteor chain on the same Pi): applying this never touches it.
module "pi_source_poolpi" {
  source = "./modules/pi-source"

  host                 = var.poolpi_host
  ssh_user             = var.poolpi_ssh_user
  ssh_private_key_path = var.ssh_private_key_path
  devices              = local.poolpi_devices
}

# Tier 1 (extra) — GOES reception + LIVE decode on goes.srvr (dedicated Pi 5).
# Bare metal, no container. goes.service (keep-if-absent) decodes GOES-19 HRIT;
# a local prune timer keeps the small SD card from filling. No depends_on the
# rack: the archive pull is a runtime concern.
module "pi_goes" {
  source = "./modules/pi-goes"

  goes_host            = var.goes_host
  ssh_user             = var.goes_ssh_user
  ssh_private_key_path = var.ssh_private_key_path
  devices              = local.goes_devices
  # Interim AIS (present-gated): decode on the Pi, forward NMEA to scanner-compute.
  ais_devices   = local.goes_ais_devices
  ais_nmea_host = var.scanner_compute_ip
}

# NOTE: no proxmox_virtual_environment_pool here — the deploy API token lacks
# Pool.Allocate (verified: HTTP 403 on create). Platform LXCs are identified by
# their "platform" tag instead. If a pool is ever wanted, create it once as
# root on thebeast and pass pool_name through to the modules.

# Tier 2 — Distribution (rack Icecast). No depends_on pi-acquisition by design:
# a down source is a runtime concern; hard ordering would block -target re-provisions.
module "distribution" {
  source = "./modules/distribution"

  vmid                 = var.vmid_base + 0
  ip                   = var.distribution_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 0), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  icecast_hostname        = var.icecast_hostname
  icecast_source_password = var.icecast_source_password
  icecast_admin_password  = var.icecast_admin_password

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 3 — Compute (rack LXCs). Built ahead of the radio hardware upgrades
# (re-sequenced 2026-06-10): scanner-compute decodes P25 off the interim
# rtl-2838 source now; radio-compute is toolchain-staged so the dx-R2 cutover
# and the HF+/RTL-v4 joins are registry flips + re-apply. No depends_on
# pi-acquisition or distribution by design (runtime concerns; hard ordering
# would block -target re-provisions).
module "scanner_compute" {
  source = "./modules/scanner-compute"

  vmid                 = var.vmid_base + 1
  ip                   = var.scanner_compute_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 1), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  devices                 = local.scanner_devices
  icecast_host            = var.distribution_ip
  icecast_source_password = var.icecast_source_password
  whisper_token           = var.whisper_token

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

module "radio_compute" {
  source = "./modules/radio-compute"

  vmid                 = var.vmid_base + 2
  ip                   = var.radio_compute_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 2), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  devices                 = local.radio_devices
  wxsat_devices           = local.wxsat_devices
  icecast_host            = var.distribution_ip
  icecast_source_password = var.icecast_source_password
  pi_host                 = var.pi_host

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 3 (extra) — goes-archive LXC: pulls GOES products off goes.srvr, keeps a
# 7-day archive, serves the gallery + weather2 headline API (goes.rg2.io). No
# depends_on pi_goes (runtime concern; hard ordering would block -target).
module "goes_archive" {
  source = "./modules/goes-archive"

  vmid                 = var.vmid_base + 3
  ip                   = var.goes_archive_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 3), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  goes_host     = var.goes_host
  goes_ssh_user = var.goes_ssh_user
  # 3 days: the 63 GB volume can't hold the 7-day default (~13.3 GB/day HRIT
  # measured 2026-07 ⇒ ~96 GB steady state; 3 days ≈ 43 GB). Raise only after
  # growing the LXC disk.
  archive_retention_days = 3

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 3 (extra) — adsb-feeder LXC: the ultrafeeder ADS-B hub. Ingests p24's
# Beast/UAT, runs tar1090 (adsb.rg2.io), fans out to FA/FR24/ADSBx + MLAT, and
# re-serves Beast/SBS for local consumers. No depends_on pi_adsb (runtime).
module "adsb_feeder" {
  source = "./modules/adsb-feeder"

  vmid                 = var.vmid_base + 4
  ip                   = var.adsb_feeder_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 4), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  p24_host = var.adsb_host

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 1 (extra) — pi-adsb: p24 decode-only (readsb 1090 + dump978-fa 978),
# Beast/SBS to the rack. No depends_on the rack (runtime concern).
module "pi_adsb" {
  source = "./modules/pi-adsb"

  adsb_host            = var.adsb_host
  ssh_user             = var.adsb_ssh_user
  ssh_private_key_path = var.ssh_private_key_path
  devices              = local.adsb_devices
}

# Tier 3 (extra) — weather-compute LXC: weewx 5 for the Davis Vantage (read over
# the Pi Zero's ser2net bridge) + Belchertown + uploads + nginx (bobgardner.org).
module "weather_compute" {
  source = "./modules/weather-compute"

  vmid                 = var.vmid_base + 5
  ip                   = var.weather_compute_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 5), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 3 (extra) — dashboard LXC: the unified platform landing page (home.rg2.io).
# Polls every other service's status API server-side (HTTPS->HTTP mixed-content
# would block a browser fetch) and renders one MD3 tile per domain. No depends_on
# the other modules: a down backend is a runtime concern (the tile shows offline).
module "dashboard" {
  source = "./modules/dashboard"

  vmid                 = var.vmid_base + 6
  ip                   = var.dashboard_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 6), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  # Backend bases track the existing *_ip vars so a renumber stays consistent.
  radio_base   = "http://${var.radio_compute_ip}:8080"
  scanner_base = "http://${var.scanner_compute_ip}:8081"
  goes_base    = "http://${var.goes_archive_ip}:8095"
  wx_base      = "http://${var.radio_compute_ip}:8090"
  weather_base = "http://${var.weather_compute_ip}"
  adsb_base    = "http://${var.adsb_feeder_ip}:8080"
  icecast_base = "http://${var.distribution_ip}:8000"
  comics_base  = "http://${var.comics_display_ip}:8080"

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

module "wx_radar" {
  source = "./modules/wx-radar"

  vmid                 = var.vmid_base + 9
  ip                   = var.wx_radar_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 9), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  librewxr_upstream = var.librewxr_upstream

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 3 (extra) — comics-display LXC: scrapes a rotating pool of classic comics
# (XKCD, Calvin and Hobbes, The Far Side, or any og:image page) and renders each
# to the Seeed reTerminal E1002's 800x480 Spectra-6 palette, serving the current
# pick at a stable URL the panel pulls on each deep-sleep wake (comics.rg2.io).
# No depends_on anything: a down comic host degrades to the last good frame.
module "comics_display" {
  source = "./modules/comics-display"

  vmid                 = var.vmid_base + 7
  ip                   = var.comics_display_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 7), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 3 (extra) — rf-inventory LXC: the living RF-chain registry (rf.rg2.io).
# A stdlib-Python http.server with a Node-RED-style editor + an offline phone
# schematic over terraform/registry/rf_inventory.json (which references
# devices.json, unchanged, and flags drift). Pure documentation app — no
# depends_on anything. Git write-back to a dedicated branch needs a deploy key
# placed on-box (keep-if-absent); until then it serves + saves-to-disk.
module "rf_inventory" {
  source = "./modules/rf-inventory"

  vmid                 = var.vmid_base + 10
  ip                   = var.rf_inventory_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 10), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  repo_url = var.rf_inventory_repo_url

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 1 (extra) — indoor-acquisition: privileged LXC on beelink-proxmox
# hosting indoor USB dongles (NWR whip; AIS on deck) and serving raw samples
# over SoapyRemote — the acquisition/compute split, indoors. The one sanctioned
# privileged container (USB passthrough; user decision 2026-07-03). NOTE: the
# LXC template must exist on beelink's local storage (templates are node-local),
# and USB needs two raw lxc conf lines on the node post-create (module header).
module "indoor_acquisition" {
  source = "./modules/indoor-acquisition"

  vmid                 = var.vmid_base + 8
  ip                   = var.indoor_acquisition_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 8), var.pm_node_beelink)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check
  devices              = local.indoor_devices

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 1 (extra) — pi-weather: the LOCAL Davis collector on the Pi Zero (weather2).
# weewx collection stays here; the archive DB replicates to weather-compute via
# Litestream. `cutover` defaults false (install Litestream idle; nothing changes
# live). Flip true to disable on-Zero reports + start replication.
module "pi_weather" {
  source = "./modules/pi-weather"

  weather_host         = var.weather_host
  ssh_user             = var.weather_ssh_user
  ssh_private_key_path = var.ssh_private_key_path
  devices              = local.weather_devices
  rack_host            = var.weather_compute_ip
  cutover              = var.weather_cutover
}

# Rack tier — fleetd: the sdr-fleet state service (fleet.srvr → 192.168.6.93).
# Skeleton-only provisioning; the app deploys from the sibling sdr-fleet repo
# (deploy/deploy-fleetd.sh). No depends_on other modules: MQTT being down is a
# runtime concern.
module "fleetd" {
  source = "./modules/fleetd"

  vmid                 = var.vmid_base + 11
  ip                   = var.fleetd_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 11), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Tier 3 (extra) — wx-page: unified weather page (wx.rg2.io). No depends_on
# upstreams: a down radar/GOES/HA is a runtime concern.
module "wx_page" {
  source = "./modules/wx-page"

  vmid                 = var.vmid_base + 12
  ip                   = var.wx_page_ip
  prefix               = var.prefix
  gw                   = var.gw_server
  vlan_id              = var.vlan_server
  node                 = lookup(local.ct_node, tostring(var.vmid_base + 12), var.pm_node)
  storage              = var.lxc_storage
  template             = var.lxc_template
  bridge               = var.pve_bridge
  ssh_public_key       = var.ssh_public_key
  ssh_private_key_path = var.ssh_private_key_path
  skip_ip_check        = var.skip_ip_check

  librewxr_upstream = var.librewxr_upstream
  goes_upstream     = "${var.goes_archive_ip}:8095"

  extra_root_authorized_keys = var.extra_root_authorized_keys
}

# Metrics for every platform host: node_exporter (systemd + textfile collectors)
# + the platform-timers gauges. Its own module so adding metrics never re-runs a
# host's provisioner. Scraped by homelab-monitor's `platform_node` job — a host
# added here also needs a target line there (terraform/modules/monitoring).
# Not instrumented: weather2 (464 MB Pi Zero, already ICMP-probed). poolpi joined
# 2026-11-21 when it took the NOAA dongle (its WAN-monitor exporter is separate).
module "observability" {
  source = "./modules/observability"

  ssh_private_key_path = var.ssh_private_key_path
  hosts = {
    distribution    = { host = var.distribution_ip, user = "root" }
    scanner-compute = { host = var.scanner_compute_ip, user = "root" }
    radio-compute   = { host = var.radio_compute_ip, user = "root" }
    goes-archive    = { host = var.goes_archive_ip, user = "root" }
    adsb-feeder     = { host = var.adsb_feeder_ip, user = "root" }
    weather-compute = { host = var.weather_compute_ip, user = "root" }
    dashboard       = { host = var.dashboard_ip, user = "root" }
    comics-display  = { host = var.comics_display_ip, user = "root" }
    sdr-indoor      = { host = var.indoor_acquisition_ip, user = "root" }
    wx-radar        = { host = var.wx_radar_ip, user = "root" }
    rf-inventory    = { host = var.rf_inventory_ip, user = "root" }
    fleetd          = { host = var.fleetd_ip, user = "root" }
    wx-page         = { host = var.wx_page_ip, user = "root" }
    radio           = { host = var.pi_host, user = var.pi_ssh_user }
    goes            = { host = var.goes_host, user = var.goes_ssh_user }
    p24             = { host = var.adsb_host, user = var.adsb_ssh_user }
    poolpi          = { host = var.poolpi_host, user = var.poolpi_ssh_user }
  }
}
