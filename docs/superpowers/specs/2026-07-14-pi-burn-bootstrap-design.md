# pi-burn: SD-card bootstrap workflow — design

**Date:** 2026-07-14 · **Status:** implemented (branch `feat/pi-burn-bootstrap`)

## Problem

Every platform Pi was hand-set-up (OS flash, `rgardner` + passwordless sudo,
deploy key, static IP) before Terraform / sdr-fleet could touch it. Nothing in
the repo could turn a blank SD card into a platform-ready host, and no host
was recreatable if its card died. The user has two idle boards (Pi Zero 2 W,
CM4-with-eMMC) wanted as generic antenna-spotting/spare SDR source hosts.

## Decision

Boot-partition customization of the **official Raspberry Pi OS Lite arm64**
image — the rpi-imager firstrun mechanism (`systemd.run=/boot/firstrun.sh` in
`cmdline.txt`, user via `/usr/lib/userconf-pi/userconf`) — driven by a new
host registry. Rejected: pi-gen golden image (hours to build, second artifact
to maintain); rpi-imager-config-only (not automatable from codeserver).

- **`terraform/registry/hosts.json`** — one entry per Pi host: fqdn, model,
  `net` (mode wifi|eth, static IP; defaults gw 192.168.6.1, DNS .53/.52,
  search `srvr`, SSID `servers`), `provisioning` (post-boot steps, doc-only),
  `handbuilt` (source-built toolchains terraform won't rebuild — the honest
  recreate gap). Seeded: radio/goes/p24/weather2 + new spot1 (.60, Zero 2 W,
  wifi) and cm4 (.61, eMMC → rpiboot).
- **`tools/pi-burn/pi-burn.sh <host> [--device /dev/sdX | --img-out f.img]
  [--os-image ...]`** — downloads + sha256-verifies + caches the OS image,
  loop-mounts ONLY the FAT boot partition, injects: `ssh`, rendered
  `firstrun.sh` (user/hash, authorized_keys [deploy+codeserver pubkeys,
  committed], NOPASSWD sudo, hostname, static-IP NetworkManager keyfile —
  wifi profile or wired + wifi radio parked, TZ America/Chicago), and a
  `platform-bootstrap.service` oneshot (apt baseline rtl-sdr/git/rsync/
  python3/jq, DVB blacklist + usbfs drop-ins mirroring the pi-goes/pi-adsb
  provisioner blocks, en_US.UTF-8, ntfy ready-ping to the SELF-HOSTED
  ntfy.bobgardner.org; retries every boot until the done-marker exists).
  Secrets (WIFI_PSK, USER_PASS_HASH) from untracked
  `~/.config/pi-burn/secrets.env`, values must be quoted (bash-sourced).
- **`docs/pi-bootstrap.md`** — runbook: blank-card flow, CM4 usbboot flow,
  recreate-a-dead-host flow (incl. handbuilt gaps + radio.srvr's manual
  forced-command keys), flash-elsewhere via `--img-out`.

Provisioning proper stays with `terraform apply` / sdr-fleet — pi-burn only
reaches the SSH contract + baseline.

## Verification

shellcheck-clean; dry-run built a real spot1 image (Trixie 2026-06-18) and a
radio (eth) image — boot partitions inspected: cmdline hook, rendered
firstrun bash-valid, wifi/wired keyfiles correct, 3 pubkeys, payloads staged.
Acceptance = burning the Zero 2 W: ntfy ping, `ssh rgardner@192.168.6.60
'hostname && sudo -n true'`, done-marker, `rtl_test -d 99` with a dongle.
