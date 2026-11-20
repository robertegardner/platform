#!/usr/bin/env python3
"""indoor_sdr_watch.py — dongle-wedge watchdog for the sdr-indoor LXC.

The RTL dongles here fail by WEDGING: the device opens, the tuner enumerates,
but sampling never starts (rtl_test hangs; consumers see endless zero-reads).
The consumer-side stall guards (noaa_stream on .84, AIS-catcher's persist)
recover their own processes but cannot usbreset the dongle — that has to
happen on this box. First bite: NWR001 wedged 2026-07-05 after ~30 h of
continuous duty; a double usbreset revived it.

Detection: a source with an ESTABLISHED client connection whose TCP
bytes_acked stops growing is wedge-suspect (healthy flows are MB/s; the
threshold is 1 MB/min). Two consecutive stalled samples trigger recovery:
usbreset x2 (the ladder that works on these dongles) + unit restart, logged
loudly to the journal.

Second failure mode (2026-09-06, 12 days dark): an xhci unbind/rebind on the
Proxmox HOST deletes + recreates devtmpfs /dev/bus/usb, and this privileged
LXC's bind mount keeps the DEAD inode — sysfs still lists every dongle, but
/dev/bus/usb is empty so nothing can open one (rtl_test shows garbage
serials, clients see rtlsdr_get_index_by_serial -3). Nothing on this box can
fix that; it needs `pct reboot <vmid>` on the host. check_usb_nodes() detects
sysfs-listed-but-no-node and pushes to the sdr-critical ntfy topic (once, then
reminders, then recovery) so the next one is a 3-minute outage, not 12 days.

Runs from indoor-sdr-watch.timer (1 min). State in /run/indoor-sdr-watch.json.
Config (optional, /etc/indoor-acquisition/indoor-sdr-watch.env via the unit's
EnvironmentFile): NTFY_URL, NTFY_CRIT_TOPIC (empty = journal-only),
USB_NODES_REMIND_RUNS.
"""
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

STATE_PATH = "/run/indoor-sdr-watch.json"
MIN_BYTES_PER_RUN = 1_000_000   # healthy sources move MB/s; 1 MB/min = stalled
STALLS_TO_RECOVER = 2

SYSFS_USB = "/sys/bus/usb/devices"
DEV_BUS_USB = "/dev/bus/usb"          # where nodes are looked up
USB_MOUNTPOINT = "/dev/bus/usb"       # mountinfo target to inspect
MOUNTINFO = "/proc/self/mountinfo"
# Self-hosted ntfy (shared with homelab-monitor) — NEVER ntfy.sh (per-IP quota
# is burned by the self-host's iOS forwarding; direct pushes 429).
NTFY_URL = os.environ.get("NTFY_URL", "https://ntfy.bobgardner.org").rstrip("/")
CRIT_TOPIC = os.environ.get("NTFY_CRIT_TOPIC", "sdr-critical")   # empty = off
REMIND_RUNS = int(os.environ.get("USB_NODES_REMIND_RUNS", "360"))  # 1-min runs ~6 h
HOST = socket.gethostname()


def read_env(path):
    env = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"')
    return env


def devices():
    """Registry-rendered device envs -> (id, unit, serial, proc_name)."""
    out = []
    for p in sorted(glob.glob("/etc/sdr-source/*.env")):
        dev_id = os.path.basename(p)[:-4]
        env = read_env(p)
        if "RTLTCP_SERIAL" in env:
            out.append((dev_id, f"rtltcp@{dev_id}.service",
                        env["RTLTCP_SERIAL"], "rtl_tcp"))
        elif "SOAPY_SERIAL" in env:
            out.append((dev_id, f"sdr-source@{dev_id}.service",
                        env["SOAPY_SERIAL"], "SoapySDRServer"))
    return out


def socket_bytes_by_proc():
    """Sum bytes_acked of ESTABLISHED sockets per owning process name."""
    r = subprocess.run(["ss", "-tinp", "state", "established"],
                       capture_output=True, text=True)
    totals, present, proc = {}, set(), None
    for line in r.stdout.splitlines():
        m = re.search(r'users:\(\("([^"]+)"', line)
        if m:
            proc = m.group(1)
            present.add(proc)
        m = re.search(r"bytes_acked:(\d+)", line)
        if m and proc:
            totals[proc] = totals.get(proc, 0) + int(m.group(1))
    return totals, present


def usb_path_for_serial(serial):
    for d in glob.glob("/sys/bus/usb/devices/*/serial"):
        try:
            if open(d).read().strip() == serial:
                base = os.path.dirname(d)
                bus = open(f"{base}/busnum").read().strip()
                dev = open(f"{base}/devnum").read().strip()
                return f"{bus}/{dev}"
        except OSError:
            continue
    return None


def push_crit(title, body, priority="high"):
    """POST to the sdr-critical topic. Never raises; False = not delivered."""
    if not NTFY_URL or not CRIT_TOPIC:
        return False
    # urllib sends headers as latin-1: sanitize the Title (the body is utf-8).
    title = title.encode("latin-1", "replace").decode("latin-1")
    req = urllib.request.Request(
        f"{NTFY_URL}/{CRIT_TOPIC}", data=body.encode("utf-8"), method="POST",
        headers={"Title": title, "Priority": priority, "Tags": "rotating_light,sdr",
                 "User-Agent": "indoor-sdr-watch/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8):
            pass
        return True
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"ntfy push failed: {e}")
        return False


def orphaned_usb_devices(serials):
    """[(serial, 'BBB/DDD')] for registry dongles sysfs lists but /dev lacks.

    Sysfs is the kernel's truth (host-shared); /dev/bus/usb is this
    container's bind mount. Listed-but-no-node means the mount is stale, not
    that the dongle is gone (an unplugged dongle is absent from BOTH).
    """
    out = []
    for d in glob.glob(f"{SYSFS_USB}/*/serial"):
        try:
            serial = open(d).read().strip()
            if serial not in serials:
                continue
            base = os.path.dirname(d)
            bus = int(open(f"{base}/busnum").read().strip())
            dev = int(open(f"{base}/devnum").read().strip())
        except (OSError, ValueError):
            continue
        rel = f"{bus:03d}/{dev:03d}"
        if not os.path.exists(f"{DEV_BUS_USB}/{rel}"):
            out.append((serial, rel))
    return out


def usb_mount_is_dead():
    """True when /dev/bus/usb is bound to a deleted host inode (//deleted)."""
    try:
        for line in open(MOUNTINFO):
            f = line.split()
            if len(f) > 4 and f[4] == USB_MOUNTPOINT and f[3].endswith("//deleted"):
                return True
    except OSError:
        pass
    return False


def check_usb_nodes(state, serials):
    """Orphaned-node alarm with once/remind/recover semantics (state key _usb_nodes)."""
    orphans = orphaned_usb_devices(serials)
    st = state.get("_usb_nodes")
    if not orphans:
        if st:
            print("USB-NODES: /dev/bus/usb nodes are back — recovered after "
                  f"{st['runs']} runs")
            push_crit(f"{HOST}: USB nodes recovered",
                      f"/dev/bus/usb is live again after {st['runs']} min; "
                      "sources can open their dongles.", priority="default")
            state.pop("_usb_nodes", None)
        return
    st = st or {"runs": 0}
    st["runs"] += 1
    state["_usb_nodes"] = st
    names = ", ".join(f"{s} ({p})" for s, p in orphans)
    why = ("bind mount points at a DELETED host inode (host xhci rebind?)"
           if usb_mount_is_dead() else "device nodes missing")
    line = (f"USB-NODES: sysfs lists {names} but {DEV_BUS_USB} has no node — "
            f"{why}. Nothing in this container can fix it: on the Proxmox host "
            f"run `pct reboot <vmid of {HOST}>`.")
    print(line)
    if st["runs"] == 1:
        push_crit(f"{HOST}: dongles unreachable - container reboot needed",
                  line, priority="urgent")
    elif st["runs"] % REMIND_RUNS == 0:
        push_crit(f"{HOST}: dongles still unreachable ({st['runs'] // 60}h)",
                  f"still orphaned after {st['runs']} min: {names}. "
                  f"Fix: `pct reboot <vmid>` on the host.", priority="urgent")


def recover(dev_id, unit, serial):
    path = usb_path_for_serial(serial)
    print(f"WEDGE: {dev_id} (serial {serial}) has a client but no byte flow — "
          f"recovering (usbreset {path} x2 + restart {unit})")
    subprocess.run(["systemctl", "stop", unit])
    time.sleep(1)
    if path:
        # The ladder that works on these dongles: usbreset, twice.
        subprocess.run(["usbreset", path])
        time.sleep(2)
        path2 = usb_path_for_serial(serial) or path  # devnum can change
        subprocess.run(["usbreset", path2])
        time.sleep(2)
    else:
        print(f"WEDGE: serial {serial} not on the bus — replug needed; "
              "restarting the unit anyway (it soft-retries)")
    subprocess.run(["systemctl", "start", unit])


def main():
    try:
        state = json.load(open(STATE_PATH))
    except (OSError, ValueError):
        state = {}
    totals, present = socket_bytes_by_proc()
    devs = devices()
    check_usb_nodes(state, [serial for _, _, serial, _ in devs])

    for dev_id, unit, serial, proc in devs:
        st = state.get(dev_id, {"bytes": 0, "stalls": 0})
        cur = totals.get(proc)
        if proc not in present or cur is None:
            # no client connected — nothing to judge this round
            st["stalls"] = 0
        elif cur - st["bytes"] < MIN_BYTES_PER_RUN and cur >= st["bytes"]:
            st["stalls"] += 1
            print(f"{dev_id}: connected but only {cur - st['bytes']} bytes "
                  f"moved since last check (stall {st['stalls']}/{STALLS_TO_RECOVER})")
            if st["stalls"] >= STALLS_TO_RECOVER:
                recover(dev_id, unit, serial)
                st = {"bytes": 0, "stalls": 0}
        else:
            st["stalls"] = 0
        st["bytes"] = cur if cur is not None else 0
        state[dev_id] = st

    with open(STATE_PATH, "w") as f:
        json.dump(state, f)


if __name__ == "__main__":
    main()
