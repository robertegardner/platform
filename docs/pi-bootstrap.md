# Pi bootstrap: blank SD card → platform SDR host

`tools/pi-burn/` turns a blank SD card (or a CM4's eMMC) into a Pi that boots
straight into the platform's provisioning contract: user `rgardner` +
passwordless sudo, the deploy/codeserver SSH keys authorized, a static IP on
the Server VLAN, sshd up, and the small SDR baseline installed (rtl-sdr, DVB
blacklist, usbfs headroom, en_US.UTF-8, America/Chicago). From there the
normal paths take over — `terraform apply` for a role module, and/or
`sdr-fleet/deploy/deploy-agent.sh` for serial-keyed fleet management.

Host identities live in **`terraform/registry/hosts.json`** — one entry per
bare-metal Pi (hostname, model, net mode, static IP, post-boot provisioning
list, hand-built-toolchain gaps). That file is the recreate-any-host source of
truth: if a card dies, burn a new one from the same entry.

How it works: the tool customizes ONLY the FAT boot partition of the official
Raspberry Pi OS Lite (arm64) image, using the same mechanism rpi-imager uses —
a `firstrun.sh` hooked via `systemd.run=` in `cmdline.txt` that configures the
host and deletes itself, plus a `platform-bootstrap.service` oneshot that runs
the apt baseline on the first *networked* boot and re-tries on subsequent
boots until it succeeds once (`/var/lib/platform-bootstrap.done`).

## One-time setup (per burn machine)

Create `~/.config/pi-burn/secrets.env` (mode 600, NEVER in git). **Quote every
value** — the file is bash-sourced and the hash contains `$`:

```bash
WIFI_PSK='<the servers-SSID passphrase>'      # required for wifi hosts
# optional — prompted at burn time if absent:
USER_PASS_HASH='$6$...'                       # openssl passwd -6
# optional — defaults to hosts.json net_defaults.wifi_ssid ("servers"):
# WIFI_SSID='servers'
```

Deps: `jq curl xz sha256sum losetup mount openssl uuidgen` + sudo (loop
mounts, dd). All present on codeserver.

## Burn a card

```bash
# straight to a reader passed through to codeserver:
tools/pi-burn/pi-burn.sh spot1 --device /dev/sdX

# or emit a portable image to flash elsewhere:
tools/pi-burn/pi-burn.sh spot1 --img-out spot1.img
```

- `--device` wants the WHOLE disk (`/dev/sdb`, not `/dev/sdb1`), shows an
  `lsblk` of the target, and requires typing `yes`. dd + inject, done.
- `--img-out` images can be flashed anywhere: `dd if=spot1.img of=/dev/sdX
  bs=4M conv=fsync`, or rpi-imager → "Use custom image" — **decline
  rpi-imager's own OS customization**, the image is already customized (its
  firstrun would fight ours).
- `--os-image <file|url>` pins/overrides the OS image (also how the armhf-only
  original Pi Zero `weather2` gets burned — the default is arm64, which won't
  boot it).
- The OS image is cached in `~/.cache/pi-burn/` (sha256-verified against the
  published checksum).

## First boot

1. Insert the card, power the board. Two automatic reboots happen (firstrun,
   then normal boot); on the first *networked* boot the bootstrap runs.
2. Watch `https://ntfy.bobgardner.org/platform-bootstrap` for
   "host <name> up at <ip> — ready for provisioning". (Wifi boards: Zero 2 W
   takes a couple of minutes on the apt step.)
3. Verify the contract:
   ```bash
   ssh rgardner@<ip> 'hostname && sudo -n true && ls /var/lib/platform-bootstrap.done'
   ```
4. If the ping never arrives: the board still comes up with SSH after
   firstrun even when apt failed — the bootstrap re-runs on every boot until
   it succeeds. Check `journalctl -u platform-bootstrap` on the host.

## Then: join the platform

The burn tool prints the host's `provisioning` list from hosts.json. For a
generic source host (spot1/cm4):

- Plug in a dongle, add/flip its entry in `terraform/registry/devices.json`
  (`present: true`, `host` = the new fqdn) and re-apply the owning module from
  thebeast — or bring it under fleet management:
  `sdr-fleet/deploy/deploy-agent.sh <host>` (the deploy key already works).
- `.srvr` DNS: the wildcard does NOT cover new LAN names — add a UniFi DNS
  entry for `<host>.srvr`, or just use the IP (everything in hosts.json is
  static).

## CM4 with eMMC (no SD slot in play)

The eMMC ignores the SD slot; flash it over USB instead — same image,
different write path:

1. Fit the carrier's **nRPIBOOT jumper** (aka "disable eMMC boot") and connect
   the carrier's USB slave port to the burn machine.
2. Run `rpiboot` (package `rpiboot`, or build
   github.com/raspberrypi/usbboot). The eMMC enumerates as a USB mass-storage
   block device (`lsblk` — it will NOT be flagged removable; pi-burn warns but
   proceeds after your `yes`).
3. `tools/pi-burn/pi-burn.sh cm4 --device /dev/sdX` as normal.
4. Remove the jumper, power-cycle — it boots the eMMC.

Note: wifi on a CM4 needs the wireless variant (and its antenna
selection/placement); if the module is non-wireless, switch the hosts.json
entry to `net.mode: "eth"` and re-burn.

## Recreate a dead host

Every production Pi has a hosts.json entry. `pi-burn.sh radio --device ...`
(etc.) reproduces the base host at the same IP — a replacement board's new MAC
doesn't matter because the IP is baked statically. Then run the entry's
`provisioning` list. **Mind the `handbuilt` gaps** — toolchains the terraform
provisioners deliberately never rebuild:

| host | handbuilt (manual source builds BEFORE terraform is useful) |
|---|---|
| radio | SoapySDR, SoapySDRPlay3, SatDump |
| goes | SatDump (pin one commit — see the satdump-version-drift note) |
| p24, weather2, spot1, cm4 | none |

Also manual after a radio.srvr rebuild: the forced-command authorized_keys
entries (r2-bounce, id_ais_bounce, id_wxsat) — they were hand-added and live
only in that host's `~/.ssh/authorized_keys`. Grep the scanner/radio module
templates and memory notes for the exact command= lines.

Other post-recreate steps encoded per host in hosts.json `notes` (goes:
`usb_max_current_enable=1`, restart `.85 goes-pull.timer`; weather2: re-pair
the Davis BT serial; p24: an OS jump from Raspbian 11 — re-verify readsb
packaging).

## Security notes

- The wifi PSK and password hash are embedded in `firstrun.sh` on the card
  until first boot completes (it deletes itself) — same trade-off rpi-imager
  makes. Treat an unbooted burned card like a credential.
- `tools/pi-burn/authorized_keys` holds PUBLIC keys only (thebeast deploy pair
  + codeserver) — safe in git; private keys never leave their hosts.
