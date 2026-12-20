#!/bin/bash
# platform pi-burn firstrun — rendered by tools/pi-burn/pi-burn.sh (@TOKEN@
# placeholders) and injected into the image's FAT boot partition. Runs ONCE on
# first boot via cmdline.txt `systemd.run=/boot/firstrun.sh` (the rpi-imager
# mechanism), then strips itself and reboots. Mirrors rpi-imager's generated
# firstrun.sh; keep `set +e` — a partial first boot that still reaches SSH
# beats a wedged one.
set +e

echo "platform-firstrun: start ($(date))" > /run/firstrun.log

# --- user: rename user 1000 -> @USERNAME@, set password (crypted) -----------
FIRSTUSER=$(getent passwd 1000 | cut -d: -f1)
if [ -f /usr/lib/userconf-pi/userconf ]; then
  /usr/lib/userconf-pi/userconf '@USERNAME@' '@PASSHASH@'
else
  echo "$FIRSTUSER:"'@PASSHASH@' | chpasswd -e
  if [ "$FIRSTUSER" != "@USERNAME@" ]; then
    usermod -l '@USERNAME@' "$FIRSTUSER"
    usermod -m -d '/home/@USERNAME@' '@USERNAME@'
    groupmod -n '@USERNAME@' "$FIRSTUSER"
    if grep -q "^autologin-user=" /etc/lightdm/lightdm.conf 2>/dev/null; then
      sed -i "s/^autologin-user=.*/autologin-user=@USERNAME@/" /etc/lightdm/lightdm.conf
    fi
    if [ -f /etc/systemd/system/getty@tty1.service.d/autologin.conf ]; then
      sed -i "s/$FIRSTUSER/@USERNAME@/" /etc/systemd/system/getty@tty1.service.d/autologin.conf
    fi
    if [ -f "/etc/sudoers.d/010_pi-nopasswd" ]; then
      sed -i "s/^$FIRSTUSER /@USERNAME@ /" "/etc/sudoers.d/010_pi-nopasswd"
    fi
  fi
fi

# --- passwordless sudo (the platform provisioning contract) -----------------
echo '@USERNAME@ ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/010-platform-nopasswd
chmod 440 /etc/sudoers.d/010-platform-nopasswd

# --- hostname ----------------------------------------------------------------
echo '@HOSTNAME@' > /etc/hostname
if grep -q '^127.0.1.1' /etc/hosts; then
  sed -i 's/^127.0.1.1.*/127.0.1.1\t@HOSTNAME@/' /etc/hosts
else
  printf '127.0.1.1\t@HOSTNAME@\n' >> /etc/hosts
fi

# --- ssh: enable + authorized_keys -------------------------------------------
systemctl enable ssh
install -d -m 700 -o '@USERNAME@' -g '@USERNAME@' '/home/@USERNAME@/.ssh'
cat > '/home/@USERNAME@/.ssh/authorized_keys' <<'KEYS_EOF'
@AUTHORIZED_KEYS@
KEYS_EOF
chmod 600 '/home/@USERNAME@/.ssh/authorized_keys'
chown '@USERNAME@:@USERNAME@' '/home/@USERNAME@/.ssh/authorized_keys'
install -d -m 755 /etc/ssh/sshd_config.d
cat > /etc/ssh/sshd_config.d/90-platform-hardening.conf <<'SSHD_EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
SSHD_EOF
chmod 644 /etc/ssh/sshd_config.d/90-platform-hardening.conf

# --- timezone (America/Chicago — the platform standard) ----------------------
ln -sf /usr/share/zoneinfo/America/Chicago /etc/localtime
echo America/Chicago > /etc/timezone

# --- network: static IP via NetworkManager keyfile ----------------------------
# net.mode from terraform/registry/hosts.json: wifi -> 'servers' SSID profile;
# eth -> wired profile AND wifi radio off (platform rule: wlan0 OFF on wired
# nodes — ARP flux).
NET_MODE='@NET_MODE@'
install -d -m 755 /etc/NetworkManager/system-connections
cat > '/etc/NetworkManager/system-connections/@CONN_NAME@.nmconnection' <<'NM_EOF'
@NMCONNECTION@
NM_EOF
chmod 600 '/etc/NetworkManager/system-connections/@CONN_NAME@.nmconnection'
if [ "$NET_MODE" = "wifi" ]; then
  rfkill unblock wifi 2>/dev/null
  for f in /var/lib/systemd/rfkill/*:wlan; do
    [ -e "$f" ] && echo 0 > "$f"
  done
  raspi-config nonint do_wifi_country US 2>/dev/null
else
  # persistently park the wifi radio (NM state survives reboots)
  install -d -m 755 /var/lib/NetworkManager
  printf '[main]\nNetworkingEnabled=true\nWirelessEnabled=false\n' \
    > /var/lib/NetworkManager/NetworkManager.state
  rfkill block wifi 2>/dev/null
fi

# --- platform-bootstrap: staged on the FAT next to this script ---------------
BOOTFS=/boot/firmware
[ -f "$BOOTFS/platform-bootstrap.sh" ] || BOOTFS=/boot
if [ -f "$BOOTFS/platform-bootstrap.sh" ]; then
  install -m 755 "$BOOTFS/platform-bootstrap.sh" /usr/local/sbin/platform-bootstrap.sh
  install -m 644 "$BOOTFS/platform-bootstrap.service" /etc/systemd/system/platform-bootstrap.service
  systemctl enable platform-bootstrap.service
fi

# --- self-cleanup (both boot-partition mount conventions) ---------------------
rm -f /boot/firstrun.sh /boot/firmware/firstrun.sh
for c in /boot/cmdline.txt /boot/firmware/cmdline.txt; do
  [ -f "$c" ] && sed -i 's| systemd.run.*||g' "$c"
done
echo "platform-firstrun: done ($(date))" >> /run/firstrun.log
exit 0
