#!/bin/bash
# pi-burn — burn an SD card (or CM4 eMMC via rpiboot) that bootstraps a fresh
# Raspberry Pi into the platform as an SDR host.
#
#   pi-burn.sh <host> --device /dev/sdX     # write straight to a card reader
#   pi-burn.sh <host> --img-out spot1.img   # emit a portable image instead
#   pi-burn.sh <host> ... --os-image <file.img|file.img.xz|URL>   # pin the OS
#
# <host> is a key in terraform/registry/hosts.json (the recreate-any-host
# registry). The tool customizes ONLY the FAT boot partition of the official
# Raspberry Pi OS Lite image (the rpi-imager firstrun mechanism): first boot
# creates the user + SSH contract + static IP; the platform-bootstrap oneshot
# then apt-installs the SDR baseline and pings ntfy. Provisioning proper stays
# with terraform / sdr-fleet — see docs/pi-bootstrap.md.
#
# Secrets come from ~/.config/pi-burn/secrets.env (NEVER git):
#   WIFI_PSK=...            # required for net.mode=wifi hosts
#   WIFI_SSID=servers       # optional (default from hosts.json net_defaults)
#   USER_PASS_HASH='$6$..'  # optional crypted hash; prompted if absent
# shellcheck disable=SC2016  # single-quoted $h throughout is a jq variable, not shell
set -euo pipefail
PATH="$PATH:/usr/sbin:/sbin"   # losetup/partprobe live in sbin on Debian

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd)
REGISTRY="$REPO_ROOT/terraform/registry/hosts.json"
SECRETS="${PI_BURN_SECRETS:-$HOME/.config/pi-burn/secrets.env}"
CACHE_DIR="${PI_BURN_CACHE:-$HOME/.cache/pi-burn}"
OS_LATEST_URL="https://downloads.raspberrypi.com/raspios_lite_arm64_latest"
USERNAME=rgardner

die() { echo "pi-burn: ERROR: $*" >&2; exit 1; }
info() { echo "pi-burn: $*"; }

# ---------------------------------------------------------------- args -------
HOST="" DEVICE="" IMG_OUT="" OS_IMAGE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --device)   DEVICE="$2"; shift 2 ;;
    --img-out)  IMG_OUT="$2"; shift 2 ;;
    --os-image) OS_IMAGE="$2"; shift 2 ;;
    -h|--help)  sed -n '2,20p' "$0"; exit 0 ;;
    -*)         die "unknown flag $1" ;;
    *)          if [ -n "$HOST" ]; then die "one host only (got '$HOST' and '$1')"; fi
                HOST="$1"; shift ;;
  esac
done
[ -n "$HOST" ] || die "usage: pi-burn.sh <host> [--device /dev/sdX | --img-out file.img] [--os-image ...] (hosts: $(jq -r '.hosts | keys | join(", ")' "$REGISTRY" 2>/dev/null))"
{ [ -n "$DEVICE" ] || [ -n "$IMG_OUT" ]; } || die "need --device or --img-out"
if [ -n "$DEVICE" ] && [ -n "$IMG_OUT" ]; then die "--device and --img-out are exclusive"; fi

for dep in jq curl xz sha256sum losetup mount openssl uuidgen; do
  command -v "$dep" >/dev/null || die "missing dependency: $dep"
done

# ------------------------------------------------------------- registry ------
[ -f "$REGISTRY" ] || die "registry not found: $REGISTRY"
jq -e --arg h "$HOST" '.hosts[$h]' "$REGISTRY" >/dev/null \
  || die "host '$HOST' not in $REGISTRY (hosts: $(jq -r '.hosts | keys | join(", ")' "$REGISTRY"))"

# shellcheck disable=SC2016  # $h is a jq variable, not shell
hjq() { jq -r --arg h "$HOST" "$1" "$REGISTRY"; }
FQDN=$(hjq '.hosts[$h].fqdn')
HOSTNAME_SHORT=${FQDN%%.*}
MODEL=$(hjq '.hosts[$h].model')
NET_MODE=$(hjq '.hosts[$h].net.mode')
NET_IP=$(hjq '.hosts[$h].net.ip')
NET_GW=$(hjq '.hosts[$h].net.gateway // .net_defaults.gateway')
NET_DNS=$(hjq '(.hosts[$h].net.dns // .net_defaults.dns) | join(";")')
NET_SEARCH=$(hjq '.hosts[$h].net.search // .net_defaults.search')
WIFI_SSID_DEFAULT=$(hjq '.net_defaults.wifi_ssid')
case "$NET_MODE" in wifi|eth) ;; *) die "host '$HOST': net.mode must be wifi|eth (got '$NET_MODE')" ;; esac

info "host=$HOST fqdn=$FQDN model=$MODEL net=$NET_MODE ip=$NET_IP gw=$NET_GW dns=$NET_DNS"
if [ "$MODEL" = "pi-zero" ]; then
  echo "pi-burn: WARNING: '$HOST' is an armhf-only original Pi Zero — the default arm64 image will NOT boot it. Pass --os-image with an armhf Raspberry Pi OS Lite image." >&2
fi

# -------------------------------------------------------------- secrets ------
WIFI_SSID="" WIFI_PSK="" USER_PASS_HASH=""
if [ -f "$SECRETS" ]; then
  # shellcheck disable=SC1090  # user-local, untracked
  . "$SECRETS"
fi
WIFI_SSID=${WIFI_SSID:-$WIFI_SSID_DEFAULT}
if [ "$NET_MODE" = "wifi" ] && [ -z "$WIFI_PSK" ]; then
  die "net.mode=wifi but WIFI_PSK is not set — add it to $SECRETS (WIFI_PSK='...'; quote it)"
fi
if [ -z "$USER_PASS_HASH" ]; then
  info "USER_PASS_HASH not in $SECRETS — enter a password for user '$USERNAME' on $HOSTNAME_SHORT"
  read -r -s -p "password: " pw1; echo
  read -r -s -p "again:    " pw2; echo
  [ "$pw1" = "$pw2" ] || die "passwords do not match"
  [ -n "$pw1" ] || die "empty password"
  USER_PASS_HASH=$(openssl passwd -6 "$pw1")
fi

# ------------------------------------------------------------- OS image ------
mkdir -p "$CACHE_DIR"
fetch_os_image() {
  # resolves the latest-redirect, downloads .img.xz + sha256 into the cache,
  # verifies, decompresses once; echoes the cached .img path
  local url resolved base xz img
  url="${OS_IMAGE:-$OS_LATEST_URL}"
  if [ -n "$OS_IMAGE" ] && [ -f "$OS_IMAGE" ]; then
    case "$OS_IMAGE" in
      *.xz) img="$CACHE_DIR/$(basename "${OS_IMAGE%.xz}")"
            if [ ! -f "$img" ]; then
              xz -dkc "$OS_IMAGE" > "$img.tmp"
              mv "$img.tmp" "$img"
            fi
            echo "$img"; return ;;
      *)    echo "$OS_IMAGE"; return ;;
    esac
  fi
  resolved=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$url") \
    || die "could not resolve OS image URL: $url"
  base=$(basename "$resolved")
  xz="$CACHE_DIR/$base"
  img="$CACHE_DIR/${base%.xz}"
  if [ ! -f "$img" ]; then
    if [ ! -f "$xz" ]; then
      info "downloading $base ..." >&2
      curl -fSL -o "$xz.part" "$resolved" && mv "$xz.part" "$xz"
    fi
    info "verifying sha256 ..." >&2
    curl -fsSL -o "$xz.sha256" "$resolved.sha256" \
      || die "no published sha256 at $resolved.sha256"
    (cd "$CACHE_DIR" && sed "s|  .*|  $base|" "$xz.sha256" | sha256sum -c -) >&2 \
      || die "sha256 MISMATCH for $xz — delete it and retry"
    info "decompressing ..." >&2
    xz -dkc "$xz" > "$img.tmp" && mv "$img.tmp" "$img"
  fi
  echo "$img"
}
BASE_IMG=$(fetch_os_image)
[ -f "$BASE_IMG" ] || die "no OS image at $BASE_IMG"
info "OS image: $BASE_IMG"

# -------------------------------------------------- render firstrun.sh -------
render_firstrun() {
  local uuid nm out
  uuid=$(uuidgen)
  if [ "$NET_MODE" = "wifi" ]; then
    nm=$(cat <<EOF
[connection]
id=$WIFI_SSID
uuid=$uuid
type=wifi
interface-name=wlan0
autoconnect=true

[wifi]
mode=infrastructure
ssid=$WIFI_SSID

[wifi-security]
key-mgmt=wpa-psk
psk=$WIFI_PSK

[ipv4]
method=manual
address1=$NET_IP,$NET_GW
dns=$NET_DNS;
dns-search=$NET_SEARCH;

[ipv6]
method=auto
EOF
)
    CONN_NAME="$WIFI_SSID"
  else
    nm=$(cat <<EOF
[connection]
id=wired-static
uuid=$uuid
type=ethernet
autoconnect=true

[ethernet]

[ipv4]
method=manual
address1=$NET_IP,$NET_GW
dns=$NET_DNS;
dns-search=$NET_SEARCH;

[ipv6]
method=auto
EOF
)
    CONN_NAME="wired-static"
  fi
  shopt -u patsub_replacement 2>/dev/null || true  # Bash 5.2+: keep literal '&' in replacements
  out=$(cat "$SCRIPT_DIR/firstrun.sh.tpl")
  out=${out//@USERNAME@/$USERNAME}
  out=${out//@PASSHASH@/$USER_PASS_HASH}
  out=${out//@HOSTNAME@/$HOSTNAME_SHORT}
  out=${out//@AUTHORIZED_KEYS@/$(grep -v '^#' "$SCRIPT_DIR/authorized_keys")}
  out=${out//@NET_MODE@/$NET_MODE}
  out=${out//@CONN_NAME@/$CONN_NAME}
  out=${out//@NMCONNECTION@/$nm}
  printf '%s\n' "$out"
}

# ------------------------------------------------ boot partition inject ------
inject_boot() {
  # $1 = mounted FAT boot partition
  local boot="$1"
  [ -f "$boot/cmdline.txt" ] || die "$boot does not look like a Pi boot partition (no cmdline.txt)"
  sudo touch "$boot/ssh"
  render_firstrun | sudo tee "$boot/firstrun.sh" >/dev/null
  sudo install -m 644 "$SCRIPT_DIR/platform-bootstrap.sh" "$boot/platform-bootstrap.sh"
  sudo install -m 644 "$SCRIPT_DIR/platform-bootstrap.service" "$boot/platform-bootstrap.service"
  # idempotent cmdline hook (rpi-imager mechanism; firstrun strips it)
  if ! grep -q systemd.run "$boot/cmdline.txt"; then
    sudo sed -i \
      's|$| cfg80211.ieee80211_regdom=US systemd.run=/boot/firstrun.sh systemd.run_success_action=reboot systemd.unit=kernel-command-line.target|' \
      "$boot/cmdline.txt"
  fi
  info "injected: ssh userconf-firstrun platform-bootstrap (+cmdline hook)"
}

MNT=$(mktemp -d /tmp/pi-burn-mnt.XXXXXX)
LOOPDEV=""
# shellcheck disable=SC2317  # invoked via trap
cleanup() {
  sudo umount "$MNT" 2>/dev/null || true
  if [ -n "$LOOPDEV" ]; then sudo losetup -d "$LOOPDEV" 2>/dev/null || true; fi
  rmdir "$MNT" 2>/dev/null || true
}
trap cleanup EXIT

if [ -n "$IMG_OUT" ]; then
  # ------------------------------------------------------- image output ------
  info "copying image -> $IMG_OUT"
  (umask 077 && cp --reflink=auto "$BASE_IMG" "$IMG_OUT")
  chmod 0600 "$IMG_OUT"
  LOOPDEV=$(sudo losetup -Pf --show "$IMG_OUT")
  sudo mount "${LOOPDEV}p1" "$MNT"
  inject_boot "$MNT"
  sudo umount "$MNT"
  sudo losetup -d "$LOOPDEV"; LOOPDEV=""
  info "DONE: $IMG_OUT — flash it anywhere with rpi-imager ('use custom image',"
  info "SKIP the imager's own customization) or: dd if=$IMG_OUT of=/dev/sdX bs=4M conv=fsync"
else
  # ------------------------------------------------------ device output ------
  [ -b "$DEVICE" ] || die "$DEVICE is not a block device"
  DEVTYPE=$(lsblk -dno TYPE "$DEVICE" | tr -d ' ')
  [ "$DEVTYPE" = "disk" ] || die "$DEVICE is a '$DEVTYPE', not a whole disk — pass the device, not a partition"
  SIZE_B=$(lsblk -bdno SIZE "$DEVICE")
  [ "$SIZE_B" -ge $((7*1024*1024*1024)) ] || die "$DEVICE is smaller than 8GB"
  [ "$SIZE_B" -le $((2*1024*1024*1024*1024)) ] || die "$DEVICE is larger than 2TB — wrong disk?"
  REMOVABLE=$(lsblk -dno RM "$DEVICE" | tr -d ' ')
  echo
  lsblk -o NAME,SIZE,RM,TYPE,MOUNTPOINTS,MODEL "$DEVICE"
  echo
  if [ "$REMOVABLE" != "1" ]; then
    echo "pi-burn: WARNING: $DEVICE is NOT flagged removable (CM4 eMMC via rpiboot looks like this — but so does your system disk)." >&2
  fi
  read -r -p "ERASE $DEVICE and write $HOSTNAME_SHORT? type 'yes': " CONFIRM
  [ "$CONFIRM" = "yes" ] || die "aborted"
  # unmount anything auto-mounted from the target
  for p in $(lsblk -lno NAME "$DEVICE" | tail -n +2); do
    sudo umount "/dev/$p" 2>/dev/null || true
  done
  info "writing $(du -h "$BASE_IMG" | cut -f1) image to $DEVICE ..."
  sudo dd if="$BASE_IMG" of="$DEVICE" bs=4M status=progress conv=fsync
  sudo partprobe "$DEVICE" 2>/dev/null || true; sleep 2
  BOOT_PART="${DEVICE}1"; [ -b "$BOOT_PART" ] || BOOT_PART="${DEVICE}p1"
  [ -b "$BOOT_PART" ] || die "cannot find boot partition after write ($DEVICE{1,p1})"
  sudo mount "$BOOT_PART" "$MNT"
  inject_boot "$MNT"
  sudo umount "$MNT"
  sync
  info "DONE: $DEVICE is ready — boot the board."
fi

echo
info "next steps for '$HOST' (from hosts.json):"
info "  1. boot; watch https://ntfy.bobgardner.org/platform-bootstrap for the ready ping"
info "  2. ssh $USERNAME@${NET_IP%%/*} 'hostname && sudo -n true'"
PROV=$(hjq '.hosts[$h].provisioning[]? // empty')
if [ -n "$PROV" ]; then
  echo "$PROV" | while IFS= read -r step; do info "  - $step"; done
else
  info "  - generic source host: add a device entry to terraform/registry/devices.json"
  info "    (present:true, host $FQDN) + terraform apply, or sdr-fleet deploy-agent.sh $FQDN"
fi
HANDBUILT=$(hjq '.hosts[$h].handbuilt // [] | join(", ")')
if [ -n "$HANDBUILT" ]; then
  info "  ! handbuilt gap (manual source builds needed): $HANDBUILT"
fi
exit 0
