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

Runs from indoor-sdr-watch.timer (1 min). State in /run/indoor-sdr-watch.json.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

STATE_PATH = "/run/indoor-sdr-watch.json"
MIN_BYTES_PER_RUN = 1_000_000   # healthy sources move MB/s; 1 MB/min = stalled
STALLS_TO_RECOVER = 2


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

    for dev_id, unit, serial, proc in devices():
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
