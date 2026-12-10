#!/usr/bin/env python3
"""pi_source_watch.py — source/dongle watchdog for a pi-source host (poolpi).

The bare-metal counterpart of indoor_sdr_watch.py (sdr-indoor LXC), for the
`sdr-source@<id>` SoapyRemote servers this module runs. A source can be
"active" for days while serving nothing, and nothing on this host said so.

What it looks at, once a minute, per /etc/sdr-source/<id>.env — WITHOUT ever
opening the dongle or connecting to the source (one client per device: sysfs,
`ss` and `systemctl` only):

  dongle off the bus   sysfs has no device with SOAPY_SERIAL. Software cannot
                       bring it back: alert (urgent, then reminders), and
                       restart the source once when it re-appears.
  re-enumerated        same serial, new USB device number: the server holds a
                       dead handle -> restart the source.
  unit not running     `activating` (= crash loop), `failed`, ... on 3 checks
                       in a row -> reset-failed + restart. `inactive` or a
                       disabled unit is a deliberate pause: stand down, no alert.
  not accepting        unit active but its port is not listening, or the accept
                       queue is full (the hung-SoapySDRServer signature: Recv-Q
                       >= backlog) on 2 checks -> restart.
  spinning             the unit's CPU time (cgroup cpu.stat) grew by more than
                       half a core per minute on 5 checks. SoapySDRServer
                       leaves a stream thread behind when a client drops; the
                       thread busy-loops on recv()==0, one more per reconnect
                       (2026-11-27: five of them pinned the Pi into thermal
                       throttling while the audio stayed fine) -> restart.
  connected, no flow   a client holds ESTABLISHED sockets to the server but TCP
                       bytes_acked grew < 1 MB in a minute (healthy = MB/s), on
                       2 checks -> the wedge ladder: stop, usbreset x2, start.
  no client            nothing has been connected for 15 min: alert only (the
                       consumer is on another host; nothing to restart here).

Every recovery takes a cooldown (10 min). After 3 recoveries with no healthy
flow in between it says so (urgent: needs hands) and backs off to one attempt
an hour. Alerts go to the SELF-HOSTED ntfy, topic sdr-critical.

USB safety (this Pi also carries the LTE modem on the same hub): the only USB
action is `usbreset` on the one device whose serial matches AND which is an
RTL2832U (0bda:2832/2838). No hub power switching — a Pi 4's ports are ganged.

It cannot tell: samples that flow but are noise (antenna/RF — wx_alert's
quality check on the rack does that), or a consumer that is down (only the
15-min "no client" alert hints at it).

Runs from sdr-source-watch.timer. State in /run/sdr-source-watch.json. Config
(optional): /etc/sdr-source-watch/watch.env via the unit's EnvironmentFile.
"""
import glob
import json
import os
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request

ENV_GLOB = "/etc/sdr-source/*.env"
STATE_PATH = "/run/sdr-source-watch.json"
SYSFS_USB = "/sys/bus/usb/devices"
CGROUP_ROOT = "/sys/fs/cgroup"
RTL_IDS = {("0bda", "2832"), ("0bda", "2838")}


def _int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


CFG = {
    "min_bytes": _int("WATCH_MIN_BYTES_PER_RUN", 1_000_000),
    "stalls_to_recover": _int("WATCH_STALLS_TO_RECOVER", 2),
    "listen_bad_to_recover": _int("WATCH_LISTEN_BAD_TO_RECOVER", 2),
    "unit_bad_to_recover": _int("WATCH_UNIT_BAD_TO_RECOVER", 3),
    "cpu_max_pct": _int("WATCH_CPU_MAX_PCT", 50),          # of ONE core; 0 = off
    "cpu_bad_to_recover": _int("WATCH_CPU_BAD_TO_RECOVER", 5),
    "absent_to_alert": _int("WATCH_ABSENT_TO_ALERT", 2),
    "absent_remind_runs": _int("WATCH_ABSENT_REMIND_RUNS", 360),
    "no_client_alert_runs": _int("WATCH_NO_CLIENT_ALERT_RUNS", 15),  # 0 = off
    "cooldown_sec": _int("WATCH_COOLDOWN_SEC", 600),
    "backoff_sec": _int("WATCH_BACKOFF_SEC", 3600),
    "give_up_after": _int("WATCH_GIVE_UP_AFTER", 3),
    "usb_reset": os.environ.get("WATCH_USB_RESET", "yes").lower() not in ("no", "0", "false"),
}
# Self-hosted ntfy (shared with homelab-monitor) — NEVER ntfy.sh (per-IP quota
# is burned by the self-host's iOS forwarding; direct pushes 429).
NTFY_URL = os.environ.get("NTFY_URL", "https://ntfy.bobgardner.org").rstrip("/")
CRIT_TOPIC = os.environ.get("NTFY_CRIT_TOPIC", "sdr-critical")   # empty = journal-only
HOST = socket.gethostname()


# ---------------------------------------------------------------- decision ---
# Pure: (previous state, one observation, now) -> (new state, actions). All the
# judgement lives here so it can be tested without a Pi.
#
# obs keys: enabled (bool), active (systemctl is-active string), serial (str,
# may be ""), usb ("BBB/DDD" or None), listening (bool), accept_q
# ((recv_q, backlog) or None), client (bool), bytes (int or None), cpu_usec
# (the unit's cumulative CPU time, or None when it cannot be read).
# Actions: ("alert", title, body, priority) | ("restart", why) | ("usb_recover", why)

def decide(prev, obs, now, cfg=None, dev_id="source", host="host"):
    cfg = cfg or CFG
    st = dict(prev or {})
    actions = []
    name = f"{host}: {dev_id}"

    def alert(title, body, priority="high"):
        actions.append(("alert", f"{name} {title}", body, priority))

    def try_recover(kind, why):
        """Queue a recovery unless one ran recently. True = queued."""
        n = st.get("recoveries", 0)
        wait = cfg["backoff_sec"] if n >= cfg["give_up_after"] else cfg["cooldown_sec"]
        since = now - st.get("last_recover", 0)
        if since < wait:
            actions.append(("log", f"{why} - but a recovery ran {int(since)} s ago "
                                   f"(cooldown {wait} s), waiting"))
            return False
        actions.append((kind, why))
        st["last_recover"] = now
        st["recoveries"] = n + 1
        for k in ("stalls", "listen_bad", "unit_bad", "cpu_bad"):
            st[k] = 0
        # "bytes" is kept: the restarted server's sockets count from zero, which
        # reads as "lower than before" = neutral, never as a burst of flow.
        what = ("stop + usbreset x2 + start" if kind == "usb_recover" else "restart")
        if st["recoveries"] == cfg["give_up_after"]:
            alert("NOT recovering - needs hands",
                  f"{why}. Recovery #{st['recoveries']} ({what}) with no healthy "
                  "flow in between: software is not curing this. Reseat the "
                  "dongle / power-cycle the Pi. The watchdog now retries only "
                  f"every {cfg['backoff_sec'] // 60} min.", "urgent")
        else:
            alert("recovering", f"{why}. Recovery #{st['recoveries']}: {what}.")
        return True

    # Deliberately paused: stand down and forget (pausing never alerts).
    if not obs["enabled"] or obs["active"] == "inactive":
        return {}, [("log", f"unit is {'inactive' if obs['enabled'] else 'not enabled'}"
                            " - standing down")]

    # 1. Is the dongle on the bus at all?
    if obs.get("serial"):
        if obs["usb"] is None:
            n = st.get("absent_runs", 0) + 1
            st["absent_runs"] = n
            body = (f"No USB device with serial {obs['serial']} in sysfs for {n} "
                    "check(s). The source cannot serve it and software cannot "
                    "bring it back: reseat the dongle (try another port), then "
                    "it recovers by itself.")
            actions.append(("log", body))
            if n == cfg["absent_to_alert"]:
                st["absent_alerted"] = True
                alert("dongle OFF the USB bus", body, "urgent")
            elif n > cfg["absent_to_alert"] and cfg["absent_remind_runs"] > 0 \
                    and n % cfg["absent_remind_runs"] == 0:
                alert(f"dongle still off the USB bus ({n} min)", body, "urgent")
            st["stalls"] = 0
            return st, actions
        back = st.pop("absent_runs", 0)
        was_alerted = st.pop("absent_alerted", False)
        moved = st.get("usb") not in (None, obs["usb"])
        st["usb"] = obs["usb"]
        if back or moved:
            why = (f"dongle {obs['serial']} is back on the bus after {back} check(s)"
                   if back else
                   f"dongle {obs['serial']} re-enumerated (now {obs['usb']})")
            if was_alerted:
                alert("dongle back on the USB bus", why + "; restarting the source.",
                      "default")
            # The server's handle (if any) died with the old device.
            if obs["active"] == "active" and try_recover("restart", why):
                return st, actions

    # 2. Is the unit actually running? `activating` = a crash loop.
    if obs["active"] != "active":
        st.pop("cpu_usec", None)
        st["cpu_bad"] = 0
        st["unit_bad"] = st.get("unit_bad", 0) + 1
        actions.append(("log", f"unit is {obs['active']} "
                               f"({st['unit_bad']}/{cfg['unit_bad_to_recover']})"))
        if st["unit_bad"] >= cfg["unit_bad_to_recover"]:
            try_recover("restart", f"unit has been '{obs['active']}' for "
                                   f"{st['unit_bad']} checks (crash loop?)")
        return st, actions
    st["unit_bad"] = 0

    # 3. Is it accepting connections?
    q = obs.get("accept_q")
    if not obs["listening"]:
        bad = "active but its port is not listening"
    elif q and q[1] > 0 and q[0] >= q[1]:
        bad = f"accept queue full (Recv-Q {q[0]}/{q[1]}) - server hung"
    else:
        bad = None
    if bad:
        st["listen_bad"] = st.get("listen_bad", 0) + 1
        actions.append(("log", f"{bad} ({st['listen_bad']}/{cfg['listen_bad_to_recover']})"))
        if st["listen_bad"] >= cfg["listen_bad_to_recover"]:
            try_recover("restart", bad)
        return st, actions
    st["listen_bad"] = 0

    # 4. Is it burning CPU? Serving one RTL costs a few percent of a core; a
    # leaked stream thread spinning on a closed socket costs a whole one, and
    # the samples keep flowing, so nothing below would ever notice.
    cpu, last_cpu, last_ts = obs.get("cpu_usec"), st.get("cpu_usec"), st.get("cpu_ts")
    if cpu is None:
        st.pop("cpu_usec", None)
    else:
        st["cpu_usec"], st["cpu_ts"] = cpu, now
    if cfg["cpu_max_pct"] > 0 and None not in (cpu, last_cpu, last_ts) \
            and now > last_ts and cpu >= last_cpu:     # lower = the unit restarted
        pct = (cpu - last_cpu) / ((now - last_ts) * 1e6) * 100
        if pct >= cfg["cpu_max_pct"]:
            st["cpu_bad"] = st.get("cpu_bad", 0) + 1
            actions.append(("log", f"source is using {pct:.0f}% of a core "
                                   f"({st['cpu_bad']}/{cfg['cpu_bad_to_recover']})"))
            if st["cpu_bad"] >= cfg["cpu_bad_to_recover"] and try_recover(
                    "restart", f"the source has used {pct:.0f}% of a core for "
                               f"{st['cpu_bad']} checks (normal is a few percent)"
                               " - leaked stream threads spinning"):
                return st, actions
        else:
            st["cpu_bad"] = 0

    # 5. Is a connected client actually being fed?
    cur = obs.get("bytes")
    if not obs["client"] or cur is None:
        st["stalls"] = 0
        st["bytes"] = 0
        n = st.get("no_client_runs", 0) + 1
        st["no_client_runs"] = n
        if cfg["no_client_alert_runs"] > 0 and n == cfg["no_client_alert_runs"]:
            st["no_client_alerted"] = True
            alert("no client connected",
                  f"The source is up and the dongle is on the bus, but nothing "
                  f"has been connected for {n} min. Nothing to fix here - look "
                  "at the consumer (wx-test-stream on radio-compute for NWR001).",
                  "default")
        return st, actions
    if st.pop("no_client_alerted", False):
        alert("client connected again", "A consumer is connected to the source.",
              "default")
    st["no_client_runs"] = 0
    prev_bytes = st.get("bytes", 0)
    moved_bytes = cur - prev_bytes
    st["bytes"] = cur
    if 0 <= moved_bytes < cfg["min_bytes"]:
        st["stalls"] = st.get("stalls", 0) + 1
        actions.append(("log", f"client connected but only {moved_bytes} bytes moved "
                               f"since the last check ({st['stalls']}/"
                               f"{cfg['stalls_to_recover']})"))
        if st["stalls"] >= cfg["stalls_to_recover"]:
            kind = "usb_recover" if obs.get("serial") else "restart"
            try_recover(kind, f"a client is connected but no samples flow "
                              f"({moved_bytes} bytes/min) - wedged dongle or source")
        return st, actions
    st["stalls"] = 0
    if moved_bytes >= cfg["min_bytes"] and st.get("recoveries"):
        alert("serving again", f"Samples are flowing again after "
                               f"{st['recoveries']} recovery attempt(s).", "default")
        st["recoveries"] = 0
    return st, actions


# ------------------------------------------------------------- observation ---

def read_env(path):
    env = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def devices():
    """[(id, unit, serial, port)] from the registry-rendered env files."""
    out = []
    for p in sorted(glob.glob(ENV_GLOB)):
        env = read_env(p)
        try:
            port = int(env.get("SOAPY_PORT", ""))
        except ValueError:
            continue
        dev_id = os.path.basename(p)[:-4]
        out.append((dev_id, f"sdr-source@{dev_id}.service",
                    env.get("SOAPY_SERIAL", ""), port))
    return out


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _read(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def usb_device_for_serial(serial):
    """(sysfs dir, 'BBB/DDD', is_rtl) of the device with this serial, or None."""
    for f in sorted(glob.glob(f"{SYSFS_USB}/*/serial")):
        if _read(f) != serial:
            continue
        base = os.path.dirname(f)
        try:
            bus, dev = int(_read(f"{base}/busnum")), int(_read(f"{base}/devnum"))
        except ValueError:
            continue
        ids = (_read(f"{base}/idVendor").lower(), _read(f"{base}/idProduct").lower())
        return base, f"{bus:03d}/{dev:03d}", ids in RTL_IDS
    return None


def unit_pids(unit):
    """PIDs in the unit's cgroup (falls back to MainPID)."""
    out = _run(["systemctl", "show", unit, "-p", "MainPID", "-p", "ControlGroup"])
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    pids = set()
    cg = props.get("ControlGroup", "")
    if cg:
        pids.update(int(p) for p in _read(f"{CGROUP_ROOT}{cg}/cgroup.procs").split()
                    if p.isdigit())
    main = props.get("MainPID", "0")
    if main.isdigit() and int(main) > 0:
        pids.add(int(main))
    return pids


def unit_cpu_usec(unit):
    """Cumulative CPU time of the unit's cgroup in microseconds, or None."""
    out = _run(["systemctl", "show", unit, "-p", "ControlGroup"])
    cg = out.strip().partition("=")[2]
    if not cg:
        return None
    m = re.search(r"^usage_usec (\d+)$", _read(f"{CGROUP_ROOT}{cg}/cpu.stat"), re.M)
    return int(m.group(1)) if m else None


def parse_established(text):
    """`ss -tinp state established` -> [(set(pids), bytes_acked)] per socket.

    Keyed on PID, not process name: the distro's catch-all SoapySDRServer can
    be running beside ours and must not be counted.
    """
    socks, cur = [], None
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():           # a socket line (details are indented)
            cur = [set(int(p) for p in re.findall(r"pid=(\d+)", line)), 0]
            socks.append(cur)
        elif cur is not None:
            m = re.search(r"\bbytes_acked:(\d+)", line)
            if m:
                cur[1] = int(m.group(1))
    return [(s[0], s[1]) for s in socks]


def client_bytes(socks, pids):
    """(has_client, summed bytes_acked) over sockets owned by these PIDs."""
    mine = [b for owners, b in socks if owners & pids]
    return (True, sum(mine)) if mine else (False, None)


def parse_listeners(text):
    """`ss -ltnH` -> {port: (recv_q, backlog)}."""
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 4 or not f[1].isdigit() or not f[2].isdigit():
            continue
        port = f[3].rsplit(":", 1)[-1]
        if port.isdigit():
            out[int(port)] = (int(f[1]), int(f[2]))
    return out


def observe(unit, serial, port, socks, listeners):
    usb = usb_device_for_serial(serial) if serial else None
    pids = unit_pids(unit)
    client, nbytes = client_bytes(socks, pids)
    return {
        "enabled": _run(["systemctl", "is-enabled", unit]).strip() == "enabled",
        "active": _run(["systemctl", "is-active", unit]).strip() or "unknown",
        "serial": serial,
        "usb": usb[1] if usb else None,
        "listening": port in listeners,
        "accept_q": listeners.get(port),
        "client": client,
        "bytes": nbytes,
        "cpu_usec": unit_cpu_usec(unit),
    }


# ------------------------------------------------------------------ action ---

def push(title, body, priority="high"):
    """POST to the sdr-critical topic. Never raises; False = not delivered."""
    if not NTFY_URL or not CRIT_TOPIC:
        return False
    # urllib sends headers as latin-1: sanitize the Title (the body is utf-8).
    title = title.encode("latin-1", "replace").decode("latin-1")
    req = urllib.request.Request(
        f"{NTFY_URL}/{CRIT_TOPIC}", data=body.encode("utf-8"), method="POST",
        headers={"Title": title, "Priority": priority, "Tags": "rotating_light,sdr",
                 "User-Agent": "sdr-source-watch/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8):
            pass
        return True
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"ntfy push failed: {e}")
        return False


def usb_reset(serial):
    """usbreset the RTL dongle with this serial. Never touches anything else."""
    found = usb_device_for_serial(serial)
    if not found:
        print(f"  usbreset: serial {serial} is not on the bus - skipped")
        return False
    _, path, is_rtl = found
    if not is_rtl:
        print(f"  usbreset: {path} (serial {serial}) is not an RTL2832U - refusing")
        return False
    print(f"  usbreset {path}")
    subprocess.run(["usbreset", path], timeout=30, check=False)
    return True


def restart(unit):
    subprocess.run(["systemctl", "reset-failed", unit], check=False,
                   capture_output=True)
    subprocess.run(["systemctl", "restart", unit], check=False)


def usb_recover(unit, serial):
    # The ladder that works on these dongles (sdr-indoor, 2026-07-05): with the
    # source stopped so nothing holds the device, usbreset twice, then start.
    subprocess.run(["systemctl", "stop", unit], check=False)
    time.sleep(1)
    if CFG["usb_reset"]:
        for _ in range(2):
            try:
                usb_reset(serial)          # re-resolved each time: devnum can change
            except (OSError, subprocess.SubprocessError) as e:
                print(f"  usbreset failed: {e}")
            time.sleep(2)
    subprocess.run(["systemctl", "reset-failed", unit], check=False,
                   capture_output=True)
    subprocess.run(["systemctl", "start", unit], check=False)


def perform(actions, dev_id, unit, serial):
    for a in actions:
        if a[0] == "log":
            print(f"{dev_id}: {a[1]}")
        elif a[0] == "alert":
            print(f"ALERT [{a[3]}] {a[1]}: {a[2]}")
            push(a[1], a[2], a[3])
        elif a[0] == "restart":
            print(f"RECOVER {dev_id}: {a[1]} -> restart {unit}")
            restart(unit)
        elif a[0] == "usb_recover":
            print(f"RECOVER {dev_id}: {a[1]} -> stop, usbreset x2, start {unit}")
            usb_recover(unit, serial)


def main():
    try:
        with open(STATE_PATH) as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    socks = parse_established(_run(["ss", "-tinp", "state", "established"]))
    listeners = parse_listeners(_run(["ss", "-ltnH"]))
    new_state = {}
    for dev_id, unit, serial, port in devices():
        obs = observe(unit, serial, port, socks, listeners)
        st, actions = decide(state.get(dev_id), obs, time.time(),
                             dev_id=dev_id, host=HOST)
        perform(actions, dev_id, unit, serial)
        # A recovery changes the device number; record the fresh one so the
        # next run does not read our own reset as a re-enumeration.
        if any(a[0] in ("restart", "usb_recover") for a in actions) and serial:
            found = usb_device_for_serial(serial)
            if found:
                st["usb"] = found[1]
        new_state[dev_id] = st
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(new_state, fh)
    os.replace(tmp, STATE_PATH)


if __name__ == "__main__":
    main()
