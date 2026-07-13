#!/usr/bin/env python3
"""wxsat_downtime.py — Meteor-chain downtime survey (goes.srvr, Pi-local).

Between Meteor passes the V-dipole + Sawbird+ chain sits idle. This daemon
borrows the localhost rtl_tcp (wxsat-rtltcp :1234) during that downtime and
characterizes everything else the 137 MHz chain can hear:

  * ORBCOMM STX downlinks (137.2-137.8) — narrowband signals with a real
    Doppler slope = a satellite overhead; the cheap always-on proof the
    antenna/LNA/dongle see the sky (SatDump not required, no version drift).
  * Fixed carriers in the Sawbird passband — the RFI watch this chain has
    needed repeatedly (USB coupling, PWM combs).
  * Chain health — noise-floor dBFS + clip%% trend; a Sawbird power loss
    shows as a floor collapse long before the next pass fails with 0 CADU.

HARD RULES (the 2026-07-12 truncated-pass incident):
  * NEVER touch the dongle while the scheduler is capturing or within the
    pre-AOS guard. Gate on /run/wxsat/wxsat_status.json AND an established
    client on the rtl_tcp port; re-check immediately before connecting.
  * rtl_tcp serves ONE client — this daemon must be off the socket well
    before AOS (guard covers grab length + margin).

Outputs per cycle:
  * append /var/lib/wxsat/downtime/downtime.jsonl        (full history, pruned)
  * write  /var/lib/wxsat/http/downtime.json             (rolling, served :8078)
  * MQTT   sdr/wxsat/downtime/latest   retained          (last cycle)
  *        sdr/wxsat/downtime/signals  event per doppler track (non-retained)

Env (systemd EnvironmentFile /etc/wxsat/downtime.env, keep-if-absent).
"""
import json
import logging
import os
import socket
import struct
import subprocess
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("wxsat.downtime")

# --- rtl_tcp client (dialect of wxsat_record_rtltcp.py) ---------------------
MAGIC = b"RTL0"
SET_FREQ, SET_SAMPLERATE, SET_GAIN_MODE = 0x01, 0x02, 0x03
SET_GAIN, SET_FREQ_CORRECTION, SET_AGC_MODE = 0x04, 0x05, 0x08

HOST = "127.0.0.1"
PORT = int(os.environ.get("WXSAT_RTLTCP_PORT", "1234"))
CENTER_HZ = int(os.environ.get("DOWNTIME_CENTER_HZ", "137500000"))
RATE = int(os.environ.get("DOWNTIME_SAMPLERATE", "1024000"))
GRAB_S = int(os.environ.get("DOWNTIME_GRAB_S", "60"))
INTERVAL_S = int(os.environ.get("DOWNTIME_INTERVAL_S", "600"))
GUARD_S = int(os.environ.get("DOWNTIME_AOS_GUARD_S", "180"))
GAIN_TENTHS = os.environ.get("WXSAT_GAIN_TENTHS", "").strip()
PPM = int(os.environ.get("WXSAT_PPM", "0"))

STATUS_PATH = Path(os.environ.get("WXSAT_STATUS_PATH", "/run/wxsat/wxsat_status.json"))
STATE_DIR = Path(os.environ.get("DOWNTIME_DIR", "/var/lib/wxsat/downtime"))
HTTP_JSON = Path(os.environ.get("DOWNTIME_HTTP_JSON", "/var/lib/wxsat/http/downtime.json"))
JSONL = STATE_DIR / "downtime.jsonl"
KEEP_ROWS = int(os.environ.get("DOWNTIME_KEEP_ROWS", "4000"))

MQTT_ENV = "/etc/sdr-fleet/mqtt.env"
MQTT_PREFIX = os.environ.get("DOWNTIME_MQTT_PREFIX", "sdr/wxsat/downtime")

NFFT = 8192                      # 125 Hz bins at 1.024 MS/s
SNR_DB = float(os.environ.get("DOWNTIME_SNR_DB", "12"))

ORBCOMM_LO, ORBCOMM_HI = 137.2e6, 137.8e6
METEOR_LO, METEOR_HI = 137.85e6, 137.95e6


# --- gating ------------------------------------------------------------------
def read_status():
    try:
        return json.loads(STATUS_PATH.read_text())
    except (OSError, ValueError):
        return {}


def rtltcp_busy():
    """True if ANY established client sits on the rtl_tcp port (the recorder,
    a --capture-now, a manual test). Passive: ss only."""
    try:
        out = subprocess.run(["ss", "-tnH", "state", "established",
                              f"( sport = :{PORT} )"],
                             capture_output=True, text=True, timeout=10).stdout
        return bool(out.strip())
    except (OSError, subprocess.SubprocessError):
        return True  # can't verify -> assume busy (never risk a pass)


def seconds_until_unsafe():
    """Seconds until the next moment we must be OFF the dongle (aos - guard).
    None = no pass scheduled. <=0 = inside the window now."""
    st = read_status()
    if st.get("state") == "capturing":
        return 0
    np_ = st.get("next_pass") or {}
    aos = np_.get("aos_unix")
    if not aos:
        return None
    return (aos - GUARD_S) - time.time()


# --- capture -----------------------------------------------------------------
def _cmd(sock, cmd, param):
    sock.sendall(struct.pack(">BI", cmd, param & 0xFFFFFFFF))


def grab_spectrogram(secs):
    """Connect, tune, and stream `secs` of CU8; return (spec_db[rows x NFFT],
    mean_abs, clip_pct). One PSD row per second (Welch-averaged)."""
    s = socket.create_connection((HOST, PORT), timeout=10)
    s.settimeout(10)
    try:
        hdr = b""
        while len(hdr) < 12:
            chunk = s.recv(12 - len(hdr))
            if not chunk:
                raise OSError("rtl_tcp closed before header")
            hdr += chunk
        if hdr[:4] != MAGIC:
            raise OSError(f"bad rtl_tcp magic {hdr[:4]!r}")
        _cmd(s, SET_SAMPLERATE, RATE)
        _cmd(s, SET_FREQ, CENTER_HZ)
        _cmd(s, SET_FREQ_CORRECTION, PPM)
        if GAIN_TENTHS:
            _cmd(s, SET_GAIN_MODE, 1)
            _cmd(s, SET_GAIN, int(GAIN_TENTHS))
        else:
            _cmd(s, SET_GAIN_MODE, 0)   # E4000 XTR: AGC is the proven config
            _cmd(s, SET_AGC_MODE, 1)

        win = np.hanning(NFFT).astype(np.float32)
        rows = []
        tot = 0
        clip = 0
        n_abs = 0.0
        per_sec = RATE * 2
        buf = bytearray()
        deadline = time.time() + secs + 20
        while len(rows) < secs and time.time() < deadline:
            chunk = s.recv(1 << 16)
            if not chunk:
                raise OSError("rtl_tcp closed mid-stream")
            buf += chunk
            if len(buf) >= per_sec:
                raw = np.frombuffer(bytes(buf[:per_sec]), dtype=np.uint8)
                del buf[:per_sec]
                x = raw.astype(np.float32)
                clip += int(np.count_nonzero((raw < 2) | (raw > 253)))
                tot += raw.size
                iq = (x[0::2] - 127.5) / 127.5 + 1j * (x[1::2] - 127.5) / 127.5
                n_abs += float(np.mean(np.abs(iq)))
                nseg = iq.size // NFFT
                segs = iq[: nseg * NFFT].reshape(nseg, NFFT) * win
                psd = np.abs(np.fft.fftshift(np.fft.fft(segs, axis=1), axes=1)) ** 2
                rows.append(10 * np.log10(psd.mean(axis=0) + 1e-12))
    finally:
        try:
            s.close()
        except OSError:
            pass
    if not rows:
        raise OSError("no IQ received")
    return np.array(rows), n_abs / max(len(rows), 1), 100.0 * clip / max(tot, 1)


# --- analysis ----------------------------------------------------------------
def bin_freq(b):
    return CENTER_HZ + (b - NFFT // 2) * RATE / NFFT


def extract_signals(spec):
    """Per-row threshold -> narrowband detections -> greedy tracks over time.
    Returns tracks: dicts with freq/snr/bw/doppler/duration/class."""
    floor = float(np.median(spec))
    dets = []                       # (row, center_bin, peak_db, width_bins)
    for r, row in enumerate(spec):
        mask = row > floor + SNR_DB
        idx = np.flatnonzero(mask)
        if idx.size == 0:
            continue
        splits = np.flatnonzero(np.diff(idx) > 3)
        for grp in np.split(idx, splits + 1):
            if grp.size == 0:
                continue
            w = row[grp] - floor
            cen = float(np.sum(grp * w) / np.sum(w))
            dets.append((r, cen, float(row[grp].max() - floor), int(grp.size)))

    tracks = []
    open_tracks = []                # [rows], [cens], peak, widths
    last_row = -1
    for r, cen, pk, wd in sorted(dets):
        if r != last_row:
            open_tracks = [t for t in tracks if t["rows"][-1] >= r - 3]
            last_row = r
        best = None
        for t in open_tracks:
            if t["rows"][-1] >= r:
                continue
            if abs(t["cens"][-1] - cen) < 24:       # <3 kHz jump/row
                if best is None or abs(t["cens"][-1] - cen) < abs(best["cens"][-1] - cen):
                    best = t
        if best is None:
            best = {"rows": [], "cens": [], "peak": 0.0, "width": 0}
            tracks.append(best)
            open_tracks.append(best)
        best["rows"].append(r)
        best["cens"].append(cen)
        best["peak"] = max(best["peak"], pk)
        best["width"] = max(best["width"], wd)

    out = []
    nrows = spec.shape[0]
    for t in tracks:
        dur = t["rows"][-1] - t["rows"][0] + 1
        if dur < 4 or len(t["rows"]) < 4:
            continue
        drift = np.polyfit(t["rows"], t["cens"], 1)[0] * RATE / NFFT  # Hz/s
        f = bin_freq(float(np.mean(t["cens"])))
        seen_frac = len(t["rows"]) / dur
        if abs(drift) >= 15 and dur >= 8:
            klass = "doppler"       # something in orbit
        elif seen_frac > 0.8 and dur >= nrows * 0.8:
            klass = "carrier"       # fixed RFI / beacon
        else:
            klass = "burst"
        band = ("orbcomm" if ORBCOMM_LO <= f <= ORBCOMM_HI else
                "meteor" if METEOR_LO <= f <= METEOR_HI else "other")
        out.append({"freq_mhz": round(f / 1e6, 4),
                    "snr_db": round(t["peak"], 1),
                    "bw_khz": round(t["width"] * RATE / NFFT / 1e3, 1),
                    "doppler_hz_s": round(float(drift), 1),
                    "seen_s": int(dur),
                    "class": klass, "band": band})
    out.sort(key=lambda x: -x["snr_db"])
    return floor, out[:24]


# --- outputs -----------------------------------------------------------------
def mqtt_client():
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        return None
    env = {}
    try:
        for line in open(MQTT_ENV):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"')
    except OSError:
        return None
    try:
        c = mqtt.Client(client_id="wxsat-downtime")
        if env.get("FLEET_MQTT_USER"):
            c.username_pw_set(env["FLEET_MQTT_USER"], env.get("FLEET_MQTT_PASS", ""))
        c.connect(env.get("FLEET_MQTT_HOST", "emqx.srvr"),
                  int(env.get("FLEET_MQTT_PORT", "1883")), 30)
        c.loop_start()
        return c
    except Exception as e:                                  # noqa: BLE001
        log.warning("mqtt connect failed: %s", e)
        return None


def publish(cli, topic, payload, retain=False):
    if cli is None:
        return
    try:
        cli.publish(topic, json.dumps(payload), qos=0, retain=retain)
    except Exception as e:                                  # noqa: BLE001
        log.warning("mqtt publish failed: %s", e)


def write_outputs(cycle, cli):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(JSONL, "a") as fh:
        fh.write(json.dumps(cycle) + "\n")
    # prune the jsonl occasionally (keep it bounded on the SD card)
    try:
        lines = JSONL.read_text().splitlines()
        if len(lines) > KEEP_ROWS + 500:
            JSONL.write_text("\n".join(lines[-KEEP_ROWS:]) + "\n")
    except OSError:
        pass
    # rolling http json: recent cycles + flattened signal rows
    cycles = []
    try:
        for line in JSONL.read_text().splitlines()[-200:]:
            try:
                cycles.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        cycles = [cycle]
    sig_rows = []
    for c in reversed(cycles):
        for sgn in c.get("signals", []):
            sig_rows.append({"ts": c["ts"], **sgn})
    doc = {"updated": int(time.time()), "host": socket.gethostname(),
           "center_mhz": CENTER_HZ / 1e6, "span_mhz": RATE / 1e6,
           "latest": cycle, "signals": sig_rows[:250],
           "cycles": [{k: c.get(k) for k in
                       ("ts", "floor_db", "mean_abs", "clip_pct", "n_signals")}
                      for c in cycles[-96:]]}
    tmp = HTTP_JSON.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, HTTP_JSON)
    publish(cli, f"{MQTT_PREFIX}/latest", cycle, retain=True)
    for sgn in cycle.get("signals", []):
        if sgn["class"] == "doppler":
            publish(cli, f"{MQTT_PREFIX}/signals", {"ts": cycle["ts"], **sgn})


# --- main loop ---------------------------------------------------------------
def one_cycle(cli):
    st = read_status()
    npass = (st.get("next_pass") or {})
    cycle = {"ts": int(time.time()),
             "next_pass": {k: npass.get(k) for k in ("satellite", "aos_iso", "max_elev")}
             if npass else None}
    spec, mean_abs, clip = grab_spectrogram(GRAB_S)
    floor, signals = extract_signals(spec)
    cycle.update({"grab_s": spec.shape[0], "floor_db": round(floor, 1),
                  "mean_abs": round(mean_abs, 3), "clip_pct": round(clip, 2),
                  "n_signals": len(signals), "signals": signals})
    return cycle


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    log.info("wxsat downtime survey up: rtl_tcp %s:%s center=%.3f MHz rate=%s "
             "grab=%ss interval=%ss guard=%ss", HOST, PORT, CENTER_HZ / 1e6, RATE,
             GRAB_S, INTERVAL_S, GUARD_S)
    cli = mqtt_client()
    while True:
        safe_for = seconds_until_unsafe()
        need = GRAB_S + 30
        if safe_for is not None and safe_for <= need:
            st = read_status()
            los = ((st.get("capturing_pass") or st.get("next_pass") or {})
                   .get("los_unix")) or (time.time() + 300)
            wait = max(60, los + 60 - time.time())
            log.info("pass window (safe_for=%.0fs) — yielding %.0fs",
                     safe_for if safe_for else 0, wait)
            time.sleep(min(wait, 900))
            continue
        if rtltcp_busy():
            log.info("rtl_tcp has a client — standing off 120s")
            time.sleep(120)
            continue
        try:
            cycle = one_cycle(cli)
            write_outputs(cycle, cli)
            log.info("cycle: floor=%.1f dB clip=%.2f%% signals=%d (%s)",
                     cycle["floor_db"], cycle["clip_pct"], cycle["n_signals"],
                     ", ".join(f"{s['freq_mhz']}MHz/{s['class']}"
                               for s in cycle["signals"][:4]) or "none")
        except OSError as e:
            log.warning("cycle failed: %s", e)
            time.sleep(60)
            continue
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    main()
