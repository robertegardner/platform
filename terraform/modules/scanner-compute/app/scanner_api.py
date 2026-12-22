#!/usr/bin/env python3
"""scanner-api — V1-contract bridge for the scanner domain on scanner-compute.

Serves the Android app's (and any other V1 client's) scanner REST contract,
fed by op25's http terminal. Stdlib only — no Flask, no requests.

  GET  /api/status            {"current": {...}|null, "call": {tgid,talkgroup,radio}|null,
                              "sdr_owner", "upcoming_passes": []}
  GET  /api/calls?limit=N     bare list of call EVENTS (no recordings yet — all
                              file fields null; the app renders rows, taps no-op)
  GET  /api/transcribe        latest live caption {text,source,context,updated}
                              from scanner-transcribe's tmpfs state file
  GET  /api/transcript?date=&limit=N   {date, days[], entries[]} from the EMS
                              transcript JSONL log (monitor-mode captions)
  POST /api/source/moswin     no-op success (op25 IS permanently MOSWIN)
  POST /api/monitor/tune      400 — aviation monitor returns with the Airspy R2
  GET  /api/monitor/squelch   static {"enabled": false, "active_on_monitor": false}
  POST /api/monitor/squelch   503 — no monitor pipeline on scanner v2
  GET  /recordings/ems/...    404 — never referenced (paths are null)

State comes from a 1s poller thread speaking op25's uuid-scoped terminal
protocol (POST update -> trunk_update / change_freq / rx_update messages).
The op25 stderr log is NOT parsed (ANSI spam, no tags, no rotation).

Config via environment (systemd EnvironmentFile=/etc/scanner-compute/scanner-api.env):
  OP25_TERMINAL_URL  default http://127.0.0.1:8080
  API_PORT           default 8081
  TGID_TAGS          default /opt/scanner-compute/moswin-tgid-tags.tsv
  EVENTS_PATH        default /var/lib/scanner-compute/call-events.jsonl
"""
import glob
import http.client
import ipaddress
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

OP25_URL    = os.environ.get("OP25_TERMINAL_URL", "http://127.0.0.1:8080")
API_PORT    = int(os.environ.get("API_PORT", "8081"))
TGID_TAGS   = os.environ.get("TGID_TAGS", "/opt/scanner-compute/moswin-tgid-tags.tsv")
EVENTS_PATH = os.environ.get("EVENTS_PATH", "/var/lib/scanner-compute/call-events.jsonl")
ARCHIVE_URL = os.environ.get("ARCHIVE_URL", "http://127.0.0.1:8083")


def _is_archive_path(path):
    return path == "/archive" or path.startswith("/archive/") or path.startswith("/api/archive/")
# EMS transcription output (written by scanner-transcribe on this host). Defaults
# match its transcribe.env so the bridge surfaces captions with no extra config.
TRANSCRIPTS_DIR       = os.environ.get("TRANSCRIPTS_DIR", "/var/lib/scanner-compute/transcripts")
TRANSCRIBE_STATE_PATH = os.environ.get("TRANSCRIBE_STATE_PATH", "/run/scanner/transcribe.json")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

POLL_S          = 1.0    # op25 terminal poll cadence
STALE_S         = 30.0   # no trunk_update for this long -> report current: null
CALL_CLOSE_S    = 5.0    # tgid silent for this long -> close the call event
EVENTS_MAX      = 500    # ring buffer size
COMPACT_BYTES   = 1_000_000

_CLIENT_UUID = str(uuid.uuid4())

# ---- on-demand FM/AM monitor (the V1 tuner; preempts NOAA, the default) ----
# /api/monitor/tune writes /var/lib/scanner-compute/monitor.env and restarts
# monitor.service, which stops op25 + the rtl_tcp bridge to free the R2,
# NFM/AM-demods (monitor_stream.py) to /scanner-atc.mp3, and auto-returns to P25
# after RuntimeMaxSec or on stop. systemctl is sudo-granted (scanner-monitor).
MONITOR_ENV = "/var/lib/scanner-compute/monitor.env"
MON_PRESETS = [
    {"label": "NOAA WX",        "freq": 162550000, "mode": "nfm"},
    {"label": "Marine 16",      "freq": 156800000, "mode": "nfm"},
    {"label": "CCPA EMS",       "freq": 155205000, "mode": "nfm"},
    {"label": "KCGI Tower",     "freq": 125525000, "mode": "am"},
    {"label": "Memphis Center", "freq": 133650000, "mode": "am"},
]
MON_MOUNT = "https://icecast.rg2.io/scanner-atc.mp3"
MON_MIN_HZ, MON_MAX_HZ = 24_000_000, 1_700_000_000   # Airspy R2 tuning range


def parse_freq(val):
    """'162.550M' / '125525000' / 125.525 -> Hz float. Bare number = MHz."""
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().lower()
    mult = 1.0
    if s and s[-1] in "mkg":
        mult = {"m": 1e6, "k": 1e3, "g": 1e9}[s[-1]]
        s = s[:-1]
    v = float(s) * mult
    return v if v > 1e6 else v * 1e6


def monitor_active():
    try:
        return subprocess.run(["systemctl", "is-active", "monitor.service"],
                              capture_output=True, text=True, timeout=5).stdout.strip() == "active"
    except Exception:  # noqa: BLE001
        return False


def monitor_state():
    st = {"active": monitor_active(), "freq": None, "mode": None,
          "mount": MON_MOUNT, "presets": MON_PRESETS}
    if st["active"]:
        try:
            env = {}
            for line in open(MONITOR_ENV):
                if "=" in line and not line.startswith("#"):
                    k, v = line.strip().split("=", 1)
                    env[k] = v
            st["freq"] = int(float(env.get("MON_FREQ", "0"))) or None
            st["mode"] = env.get("MON_MODE")
        except Exception:  # noqa: BLE001
            pass
    return st


def monitor_tune(freq, mode, squelch, latch=False, hold_until=0):
    """ATC/airband tune — routes through the R2-mode coordinator (so it stops all
    R2 users + bounces the source fresh, not just restarts monitor.service). The
    coordinator owns the single-tuner R2. -> (ok, message)."""
    if not (MON_MIN_HZ <= freq <= MON_MAX_HZ):
        return False, "frequency out of range"
    mode = {"fm": "nfm", "nfm": "nfm", "am": "am"}.get(mode, "")
    if not mode:
        return False, "mode must be nfm or am"
    return r2_set_mode("atc", freq, mode, squelch, latch, hold_until)


def monitor_stop():
    # Stopping ATC just stops the monitor — the discone goes idle. It does NOT
    # auto-return to NOAA: NOAA is retired from the discone (dedicated HF+ receiver
    # serves /wx.mp3), and the R2 rests on the last-used mode with no auto-returns.
    subprocess.Popen(["sudo", "/usr/bin/systemctl", "stop", "monitor.service"])
    return True, "ATC stopped (R2 idle)"


# ---- R2-mode coordinator (Phase 4): the discone/R2 is single-tuner, so its modes
# are mutually exclusive. r2-mode.sh is the single authority — it stops all R2
# users, bounces the Pi source fresh (it degrades on client switches), and starts
# the requested mode. NOAA is NO LONGER a discone mode (dedicated HF+ receiver).
# P25 is the default: platform r2-return.timer returns the discone to P25 30 min
# after any other mode unless the switch was latched (r2-latch.json, written here
# before r2-mode.sh runs).
R2_UNITS = [("p25", "op25-ems.service"),
            ("atc", "monitor.service"), ("acars", "acars-on-r2.service"), ("vdl2", "vdl2-on-r2.service")]


def _unit_active(unit):
    return subprocess.run(["systemctl", "is-active", unit],
                          capture_output=True, text=True).stdout.strip() == "active"


R2_STATE_DIR = os.environ.get("R2_STATE_DIR", "/var/lib/scanner-compute")
R2_RETURN_AFTER_SEC = int(os.environ.get("R2_RETURN_AFTER_SEC", "1800"))


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_latch(mode, latch, hold_until):
    """r2-latch.json tells r2-return.sh to leave `mode` alone (latched) or until
    hold_until. P25 or a plain switch removes it."""
    path = os.path.join(R2_STATE_DIR, "r2-latch.json")
    if mode == "p25" or not (latch or hold_until):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"mode": mode, "latched": bool(latch), "hold_until": float(hold_until or 0)}, f)
    os.replace(tmp, path)


def r2_state():
    mode, unit = "idle", None
    for m, u in R2_UNITS:
        if _unit_active(u):
            mode, unit = m, u
            break
    st = _read_json(os.path.join(R2_STATE_DIR, "r2-state.json"))
    latch = _read_json(os.path.join(R2_STATE_DIR, "r2-latch.json"))
    if latch.get("mode") != mode:
        latch = {}
    latched = bool(latch.get("latched"))
    hold_until = float(latch.get("hold_until") or 0)
    returns_at = None
    if mode not in ("p25", "idle") and not latched:
        since = float(st.get("since") or 0) if st.get("mode") == mode else time.time()
        returns_at = max(since + R2_RETURN_AFTER_SEC, hold_until)
    return {"mode": mode, "unit": unit, "latched": latched,
            "hold_until": hold_until or None, "returns_at": returns_at}


def r2_set_mode(mode, freq=None, audio_mode="am", squelch=0.0, latch=False, hold_until=0):
    # r2-mode.sh takes ~15s (stop-all + Pi source bounce + start) and op25's CC
    # lock takes longer still — fire-and-forget; the GUI polls /api/r2/state.
    if mode in ("p25", "acars", "vdl2"):
        try:
            _write_latch(mode, latch, hold_until)
        except OSError as e:
            return False, f"latch write failed: {e}"
        subprocess.Popen(["sudo", "/opt/scanner-compute/r2-mode.sh", mode])
        return True, f"switching R2 -> {mode}"
    if mode == "atc":
        if not freq:
            return False, "atc requires freq"
        # LaNA (+~20dB) inline on the discone 2026-07-11 — cut from the old
        # passive-discone values (nfm 13/12/13, am 14/13/14) to avoid overload.
        gains = "LNA:4,MIX:9,VGA:10" if audio_mode == "nfm" else "LNA:4,MIX:10,VGA:11"
        # slider 0-150 -> dB above the tracked noise floor (adaptive squelch in
        # monitor_stream). MON_SQUELCH (absolute) kept as rollback fallback for
        # an older monitor_stream; the adaptive var wins when both are set.
        sq = round(max(0.0, squelch) / 150.0 * 0.03, 4) if squelch else 0.0
        sq_db = round(max(0.0, squelch) / 150.0 * 18.0, 1) if squelch else 0.0
        # NWR (162.400-162.550) is a CONTINUOUS carrier: the adaptive floor
        # tracker would absorb it within its 30 s window and close the gate
        # mid-broadcast. Squelch is meaningless on an always-on carrier —
        # force it off regardless of the slider.
        if 162_400_000 <= int(freq) <= 162_550_000:
            sq = sq_db = 0.0
        try:
            with open(MONITOR_ENV, "w") as f:
                f.write(f"MON_FREQ={int(freq)}\nMON_MODE={audio_mode}\n"
                        f"MON_GAINS={gains}\nMON_SQUELCH={sq}\n"
                        f"MON_SQUELCH_DB={sq_db}\n")
        except Exception as e:  # noqa: BLE001
            return False, str(e)
        try:
            _write_latch("atc", latch, hold_until)
        except OSError as e:
            return False, f"latch write failed: {e}"
        subprocess.Popen(["sudo", "/opt/scanner-compute/r2-mode.sh", "atc"])
        return True, f"switching R2 -> atc {int(freq)}"
    return False, f"invalid mode {mode!r} (p25|atc|acars|vdl2)"


# Minimal human UI served at "/" (ems.rg2.io): live EMS caption + recent
# transcript log, polling the same-origin /api/transcribe + /api/transcript
# endpoints. Stdlib-only, no templates — a plain literal (braces are CSS/JS, so
# this must NOT be an f-string/.format target).
CAPTIONS_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
<title>Scanner Monitor</title>
<style>
:root{--bg-deep:#0a0a0c;--bg-panel:#15161a;--bg-raise:#1f2126;--bg-button:#2a2d33;--bg-button-hover:#353941;--line:#2c2e34;--amber:#ffae3a;--amber-dim:#6b4818;--green:#6df09b;--red:#f06d6d;--text:#e6e6e6;--text-dim:#888;--text-faint:#555;--accent:#2563eb}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
body{background:radial-gradient(circle at 50% -20%,#1a1c22 0%,var(--bg-deep) 70%);color:var(--text);font-family:system-ui,-apple-system,sans-serif;min-height:100vh}
header{background:#1a1d27;border-bottom:1px solid #2d3148;padding:12px 20px;display:flex;align-items:center;gap:18px;flex-wrap:wrap}
header h1{font-size:1.1rem;font-weight:600;letter-spacing:.05em;color:#a5b4fc}
nav a{font-size:.82rem;color:#94a3b8;text-decoration:none}
nav a:hover{color:#e2e8f0}
.wrap{display:flex;justify-content:center;align-items:flex-start;padding:1.6rem 1rem 3rem}
.tuner{width:100%;max-width:540px;background:linear-gradient(180deg,#1a1c22 0%,var(--bg-panel) 100%);border:1px solid var(--line);border-radius:18px;box-shadow:0 20px 60px rgba(0,0,0,.5),inset 0 1px 0 rgba(255,255,255,.04);padding:1.25rem;display:flex;flex-direction:column;gap:1rem}
.lcd{background:linear-gradient(180deg,#0d0e10 0%,#16181c 100%);border:1px solid #000;border-radius:10px;padding:1rem 1.25rem;box-shadow:inset 0 2px 8px rgba(0,0,0,.7);min-height:120px}
.lcd-row{display:flex;justify-content:space-between;align-items:baseline}
.lcd-band{color:var(--amber);font-family:'Courier New',monospace;font-size:.85rem;font-weight:700;letter-spacing:.12em;text-shadow:0 0 8px var(--amber)}
.lcd-status{display:flex;gap:.65rem;align-items:center;font-size:.7rem;color:var(--text-dim);text-transform:uppercase;letter-spacing:.1em}
.led{width:7px;height:7px;border-radius:50%;background:#333;transition:background .15s,box-shadow .15s;display:inline-block}
.led.on{background:var(--green);box-shadow:0 0 8px var(--green)}
.led.amber{background:var(--amber);box-shadow:0 0 8px var(--amber)}
.led.err{background:var(--red);box-shadow:0 0 8px var(--red)}
.lcd-freq{color:var(--amber);font-family:'Courier New',monospace;font-weight:700;font-size:3.2rem;letter-spacing:.04em;line-height:1;margin:.45rem 0 .2rem;text-shadow:0 0 12px rgba(255,174,58,.6);font-variant-numeric:tabular-nums}
.lcd-freq .unit{font-size:1rem;color:var(--amber-dim);margin-left:.35rem;letter-spacing:.15em;vertical-align:middle}
.lcd-call{color:var(--text);font-size:1rem;font-weight:500;min-height:1.4em}
.lcd-call .sub{color:var(--text-dim);font-weight:400;font-size:.82rem}
.presets-label{font-size:.65rem;color:var(--text-dim);text-transform:uppercase;letter-spacing:.15em;margin-bottom:.4rem;padding-left:.25rem}
.presets{display:grid;grid-template-columns:repeat(2,1fr);gap:.5rem}
.preset{background:var(--bg-button);border:1px solid transparent;border-radius:8px;padding:.7rem .5rem;cursor:pointer;text-align:center;transition:all .12s}
.preset:hover{background:var(--bg-button-hover)}
.preset.active{border-color:var(--amber);background:#2c2520}
.preset .plabel{display:block;font-size:.9rem;font-weight:600;color:var(--text)}
.preset .pdesc{display:block;margin-top:.2rem;font-size:.7rem;color:var(--text-dim);font-family:'Courier New',monospace}
.controls{display:flex;align-items:center;gap:.5rem;justify-content:space-between}
.ctrl-left{display:flex;gap:.4rem}
.ctrl-right{display:flex;align-items:center;gap:.5rem}
.btn{background:var(--bg-button);border:1px solid var(--line);border-radius:8px;color:var(--text);padding:.6rem .85rem;font-size:.85rem;font-weight:500;cursor:pointer;transition:all .12s;display:inline-flex;align-items:center;justify-content:center;gap:.35rem;min-width:44px;min-height:40px}
.btn:hover:not(:disabled){background:var(--bg-button-hover)}
.btn:disabled{opacity:.35;cursor:not-allowed}
.btn.primary{background:var(--accent);border-color:var(--accent)}
.btn.primary:hover:not(:disabled){filter:brightness(1.1)}
.btn.danger{background:#3a2424;border-color:#5a3434;color:#f06d6d}
.btn.danger:hover:not(:disabled){background:#4a2c2c}
.vol-wrap{display:flex;align-items:center;gap:.4rem}
.vol-icon{font-size:1rem;color:var(--text-dim)}
input[type=range]{-webkit-appearance:none;appearance:none;width:110px;height:6px;background:var(--bg-raise);border-radius:3px;outline:none}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;appearance:none;width:18px;height:18px;background:var(--amber);border-radius:50%;cursor:pointer;box-shadow:0 0 4px rgba(255,174,58,.5)}
input[type=range]::-moz-range-thumb{width:18px;height:18px;background:var(--amber);border-radius:50%;cursor:pointer;border:0}
.sq-row{display:flex;align-items:center;gap:.6rem;padding:0 .25rem}
.sq-label{font-size:.65rem;color:var(--text-dim);text-transform:uppercase;letter-spacing:.12em;min-width:1.6rem}
.sq-val{font-size:.78rem;color:var(--amber);font-family:'Courier New',monospace;min-width:2.8rem}
.sq-hint{font-size:.65rem;color:var(--text-faint);margin-left:auto}
.status-bar{font-size:.75rem;color:var(--text-dim);min-height:1.2em;padding:0 .25rem}
.modal-bg{position:fixed;inset:0;background:rgba(0,0,0,.7);backdrop-filter:blur(4px);display:none;align-items:center;justify-content:center;padding:1rem;z-index:100}
.modal-bg.show{display:flex}
.modal{background:var(--bg-panel);border:1px solid var(--line);border-radius:14px;padding:1.1rem;width:100%;max-width:340px;display:flex;flex-direction:column;gap:.75rem}
.modal h3{font-size:1rem;color:var(--text)}
.modal label{font-size:.8rem;color:var(--text-dim);display:block;margin-bottom:.25rem}
.modal select,.modal input[type=text]{width:100%;padding:.5rem .65rem;background:var(--bg-raise);border:1px solid var(--line);border-radius:6px;color:var(--text);font-size:.9rem;font-family:'Courier New',monospace;outline:none}
.modal input:focus,.modal select:focus{border-color:var(--amber)}
.modal-row{display:flex;gap:.5rem}
.modal-row .btn{flex:1}
.toast{position:fixed;bottom:1.5rem;left:50%;transform:translateX(-50%);background:var(--bg-button);color:var(--text);padding:.6rem 1rem;border-radius:6px;border:1px solid var(--line);font-size:.85rem;opacity:0;transition:opacity .25s;pointer-events:none;z-index:200}
.toast.show{opacity:1}
.footer{text-align:center;font-size:.7rem;color:var(--text-faint)}
.footer a{color:var(--text-dim);text-decoration:none}
.note{font-size:.66rem;color:var(--text-faint);text-align:center;letter-spacing:.04em}
@media (max-width:400px){.lcd-freq{font-size:2.4rem}input[type=range]{width:80px}}
@media (max-width:520px){.modebtn{font-size:.82rem;padding:.5rem .2rem}.modebtn .sub{font-size:.52rem}}
.hsub{font-size:.72rem;color:var(--text-faint);letter-spacing:.04em}
.modebar{display:flex;gap:.4rem;background:#0d0e10;border:1px solid #000;border-radius:10px;padding:.35rem;box-shadow:inset 0 2px 8px rgba(0,0,0,.7)}
.modebtn{flex:1;background:transparent;border:1px solid transparent;border-radius:7px;color:var(--text-dim);padding:.55rem .4rem;font-size:1rem;font-weight:700;letter-spacing:.04em;cursor:pointer;transition:all .12s;display:flex;flex-direction:column;align-items:center;gap:.15rem;min-height:50px;justify-content:center}
.modebtn:hover{background:var(--bg-button);color:var(--text)}
.modebtn.sel{background:#2c2520;border-color:var(--amber);color:var(--amber);text-shadow:0 0 8px rgba(255,174,58,.5)}
.modebtn .sub{font-size:.58rem;font-weight:500;letter-spacing:.1em;text-transform:uppercase;color:var(--text-faint);display:flex;align-items:center;gap:.3rem}
.modebtn.sel .sub{color:var(--amber-dim)}
.livedot{width:6px;height:6px;border-radius:50%;background:#333;display:inline-block}
.modebtn.live .livedot{background:var(--green);box-shadow:0 0 6px var(--green)}
.switching{font-size:.78rem;color:var(--amber);text-align:center;min-height:1.1em;letter-spacing:.03em;text-shadow:0 0 6px rgba(255,174,58,.3)}
.panel{display:none;flex-direction:column;gap:1rem}
.panel.show{display:flex}
.simple-lcd{background:linear-gradient(180deg,#0d0e10,#16181c);border:1px solid #000;border-radius:10px;padding:1.1rem 1.25rem;box-shadow:inset 0 2px 8px rgba(0,0,0,.7);text-align:center}
.simple-lcd .big{color:var(--amber);font-family:'Courier New',monospace;font-weight:700;font-size:1.7rem;text-shadow:0 0 10px rgba(255,174,58,.5);font-variant-numeric:tabular-nums}
.simple-lcd .sub{color:var(--text-dim);font-size:.85rem;margin-top:.35rem}
audio{width:100%;height:40px}
.xscript-wrap{border:1px solid var(--line);border-radius:10px;overflow:hidden;background:#0d0e10}
.xscript-bar{display:flex;justify-content:space-between;align-items:center;gap:.5rem;padding:.45rem .75rem;font-size:.7rem;color:var(--text-dim);border-bottom:1px solid var(--line);text-transform:uppercase;letter-spacing:.06em}
.xscript-bar a{color:var(--accent);text-decoration:none}
.xscript{height:300px;overflow-y:auto;padding:.6rem .8rem;display:flex;flex-direction:column;gap:.5rem;font-size:.9rem;line-height:1.4}
.xs-line{display:flex;gap:.6rem}
.xs-line time{color:var(--text-faint);font-family:'Courier New',monospace;font-size:.72rem;flex:none;padding-top:.1rem}
.xs-line .xt{color:var(--text)}
.xs-line.live .xt{color:var(--amber);font-style:italic}
.xs-empty{color:var(--text-faint);text-align:center;padding:1rem;font-size:.8rem}
.latch{display:flex;gap:.4rem;align-items:center;font-size:.75rem;color:var(--text-dim);margin:.45rem 0 0}
.r2note{font-size:.75rem;color:var(--amber);min-height:1em;margin-top:.2rem}
[hidden]{display:none!important}
.srcsw{display:flex;gap:.3rem}
.srcsw button{flex:1;background:var(--bg-button);border:1px solid var(--line);border-radius:8px;color:var(--text);padding:.45rem;font-size:.82rem;cursor:pointer}
.srcsw button.sel{border-color:var(--amber);background:#2c2520}
.fnow{font-size:.9rem;min-height:1.3em;color:var(--text)}
.fbar{display:flex;justify-content:space-between;align-items:center;gap:.5rem;font-size:.78rem;color:var(--text-dim)}
.fdrawer{border:1px solid var(--line);border-radius:10px;padding:.6rem;max-height:50vh;overflow:auto;display:flex;flex-direction:column;gap:.45rem}
.fdef{display:flex;justify-content:space-between;align-items:center;font-size:.82rem}
.fadd{display:flex;gap:.4rem}.fadd input{flex:1;background:var(--bg-raise);border:1px solid var(--line);border-radius:6px;color:var(--text);padding:.35rem .5rem}
.fgh{display:flex;justify-content:space-between;align-items:center;text-transform:uppercase;font-size:.68rem;letter-spacing:.12em;color:var(--text-dim);margin-top:.35rem}
.ftg{font-size:.85rem;padding:.15rem 0}.ftg.off{color:var(--text-faint)}.ftg .sub{color:var(--text-dim);font-size:.72rem}
.btn.sm{min-height:0;min-width:0;padding:.2rem .45rem;font-size:.7rem}
.xs-line.dim{opacity:.35}
</style></head><body>
<header>
<h1>Scanner</h1><span class="hsub">discone &middot; single tuner</span>
<nav><a href="/archive">archive</a> &nbsp; <a href="https://wx.rg2.io/">weather</a></nav>
</header>
<div class="wrap"><div class="tuner">
<div class="modebar">
<button class="modebtn" id="m-noaa">NOAA<span class="sub">weather radio</span></button>
<button class="modebtn" id="m-p25">P25<span class="sub">trunk <span class="livedot"></span></span></button>
<button class="modebtn" id="m-atc">ATC<span class="sub">airband <span class="livedot"></span></span></button>
<button class="modebtn" id="m-acars">ACARS<span class="sub">datalink <span class="livedot"></span></span></button>
<button class="modebtn" id="m-vdl2">VDL2<span class="sub">datalink <span class="livedot"></span></span></button>
</div>
<label class="latch"><input type="checkbox" id="latch"> &#128274; latch &mdash; stay on the mode I pick (no auto-return to P25)</label>
<div class="r2note" id="r2note"></div>
<div class="switching" id="switching"></div>
<div class="panel" id="p-noaa">
<div class="simple-lcd"><div class="big">NOAA Weather Radio</div><div class="sub">162.550 MHz &middot; dedicated receiver</div></div>
<audio id="noaaaudio" controls preload="none" src="https://icecast.rg2.io/wx.mp3"></audio>
</div>
<div class="panel" id="p-p25">
<div class="simple-lcd"><div class="big" id="p25tg">MOSWIN P25</div><div class="sub" id="p25sub">trunk scanner</div></div>
<div class="srcsw" id="p25src"><button id="src-live" class="sel">Live &middot; all talkgroups</button><button id="src-filt">Filtered</button></div>
<audio id="p25audio" controls preload="none"></audio>
<div id="fpanel" hidden>
<div class="srcsw"><button id="fmode-calls" class="sel">call-by-call</button><button id="fmode-stream">stream (/ems-filtered.mp3)</button></div>
<div class="fnow" id="fnow">press Listen &mdash; filtered calls play as they finish</div>
<audio id="faudio" controls preload="none"></audio>
<div class="fbar"><button class="btn primary" id="fplay">&#9654; Listen</button><span id="fstat"></span><button class="btn" id="fbtn">Filter</button></div>
</div>
<div class="fdrawer" id="fdrawer" hidden>
<div class="fdef"><span>Unlisted talkgroups</span><span class="srcsw"><button data-def="play">play</button><button data-def="mute">mute</button></span></div>
<div class="fadd"><input id="faddtg" inputmode="numeric" placeholder="talkgroup id"><button class="btn sm" id="faddbtn">+ add TG</button></div>
<div class="note" id="fnote"></div>
<div id="flist"></div>
</div>
<div class="xscript-wrap">
<div class="xscript-bar"><span>live transcript &middot; MOSWIN P25</span>
<span><a href="/archive">archive &amp; timeline</a> &nbsp; <a href="/transcript" target="_blank" rel="noopener">full log &#8599;</a> &nbsp; <a href="https://scanner.rg2.io/" target="_blank" rel="noopener">op25 console &#8599;</a></span></div>
<div class="xscript" id="xscript"><div class="xs-empty">waiting for transcript&hellip;</div></div></div>
</div>
<div class="panel" id="p-acars">
<div class="simple-lcd"><div class="big">ACARS Datalink</div><div class="sub">130.025 / 130.450 / 131.125 / 131.550 MHz &middot; 4-ch</div></div>
<div class="note">frames &rarr; ACARS Hub (local display + history) &rarr; relayed to airframes.io &middot; no audio</div>
<a class="btn primary" href="https://acars.rg2.io/" target="_blank" rel="noopener" style="text-decoration:none">Open ACARS Hub &mdash; live messages &amp; map &#8599;</a>
</div>
<div class="panel" id="p-vdl2">
<div class="simple-lcd"><div class="big">VDL Mode 2</div><div class="sub">136.975 / 136.650 / 136.800 / 136.925 MHz &middot; 4-ch</div></div>
<div class="note">frames &rarr; ACARS Hub (local display + history) &rarr; relayed to airframes.io &middot; ~10x classic ACARS traffic</div>
<a class="btn primary" href="https://acars.rg2.io/" target="_blank" rel="noopener" style="text-decoration:none">Open ACARS Hub &mdash; live messages &amp; map &#8599;</a>
</div>
<div class="panel" id="p-atc">
<div class="lcd">
<div class="lcd-row"><div class="lcd-band" id="band">ATC</div>
<div class="lcd-status"><span class="led" id="led"></span> <span id="ledtxt">MONITOR</span></div></div>
<div class="lcd-freq" id="freq">---.---<span class="unit">MHz</span></div>
<div class="lcd-call" id="call">Airband / FM monitor &middot; pick a preset or direct-tune</div>
</div>
<div><div class="presets-label">Presets &mdash; click to monitor</div>
<div class="presets" id="presets"></div></div>
<div class="controls">
<div class="ctrl-left"><button class="btn danger" id="stop" disabled>&#9632; Stop</button>
<button class="btn" id="tune" title="Direct tune">&#9000; Tune</button></div>
<div class="ctrl-right"><button class="btn primary" id="play">&#9654;</button>
<div class="vol-wrap"><span class="vol-icon" id="volicon">&#128266;</span>
<input type="range" id="vol" min="0" max="100" value="80"></div></div>
</div>
<div class="sq-row"><span class="sq-label">SQ</span>
<input type="range" id="sq" min="0" max="150" value="0" style="width:120px">
<span class="sq-val" id="sqval">OFF</span><span class="sq-hint">re-tune to apply</span></div>
<div class="note">Tuning ATC/airband takes the shared discone tuner and holds it until you switch modes. Stop returns the discone to idle.</div>
</div>
<div class="status-bar" id="status"></div>
<div class="footer"><a href="/transcript">transcript log</a></div>
</div></div>
<audio id="audio" preload="none"></audio>
<div class="modal-bg" id="tunemodal"><div class="modal"><h3>Direct Tune</h3>
<div><label>Frequency (e.g. 162.550M or 125.525M)</label><input type="text" id="dtfreq" placeholder="162.550M" autocomplete="off"></div>
<div><label>Mode</label><select id="dtmode"><option value="nfm">NFM (narrowband FM)</option><option value="am">AM (airband)</option></select></div>
<div class="modal-row"><button class="btn primary" id="dtgo">Tune</button><button class="btn" id="dtcancel">Cancel</button></div>
</div></div>
<div class="toast" id="toast"></div>
<script>
'use strict';
var $=function(i){return document.getElementById(i)};
var ICE='https://icecast.rg2.io';
var ATC_MOUNT=ICE+'/scanner-atc.mp3';
var audio=$('audio');
var presets=[], active=null, isPlaying=false, tuning=false;
var activeMode='idle', view=null, pending=null, pendingSince=0;
var allAudio=['noaaaudio','p25audio','faudio','audio'].map($).filter(Boolean);
allAudio.forEach(function(a){a.addEventListener('play',function(){allAudio.forEach(function(b){if(b!==a)b.pause()})})});
function esc(s){return String(s).replace(/[&<>]/g,function(m){return{'&':'&amp;','<':'&lt;','>':'&gt;'}[m]})}
function fmtMHz(hz){return (hz/1e6).toFixed(3)}
function modeLabel(m){return m==='am'?'AM':'NFM'}
function showToast(m){var t=$('toast');t.textContent=m;t.classList.add('show');clearTimeout(t._tm);t._tm=setTimeout(function(){t.classList.remove('show')},2800)}
function setLed(s){var l=$('led');l.classList.remove('on','amber','err');if(s)l.classList.add(s)}
function setStatus(m){$('status').textContent=m||''}
function setSwitching(m){$('switching').textContent=m||''}
// ---- mode switcher + panels ----
function setView(m){view=m;
 ['noaa','p25','atc','acars','vdl2'].forEach(function(k){$('p-'+k).classList.toggle('show',k===m);$('m-'+k).classList.toggle('sel',k===m)})}
function clickMode(m){
 setView(m);
 if(m==='atc'||m==='noaa')return;             // ATC tunes on demand; NOAA is a dedicated receiver (no discone switch)
 if(activeMode!==m){pending=m;pendingSince=Date.now();
  setSwitching('Switching to '+m.toUpperCase()+'… ~15s (takes the shared tuner)');
  fetch('/api/r2/mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:m,latch:m!=='p25'&&$('latch').checked})}).catch(function(){})}}
function applyR2(d){
 activeMode=d.mode||'idle';
 ['noaa','p25','atc','acars','vdl2'].forEach(function(k){$('m-'+k).classList.toggle('live',k===activeMode)});
 if(pending){if(activeMode===pending){pending=null;setSwitching('')}
  else if(Date.now()-pendingSince>30000){pending=null;setSwitching('')}}
 if(view===null)setView(activeMode==='idle'?'noaa':activeMode);
 if(activeMode==='p25'){var pa=$('p25audio');if(!pa.getAttribute('src'))pa.src=ICE+'/ems.mp3'}
 var n=$('r2note');if(n){if(d.latched)n.textContent=activeMode.toUpperCase()+' · 🔒 latched';
  else if(d.returns_at){var mins=Math.max(0,Math.round((d.returns_at*1000-Date.now())/60000));n.textContent=activeMode.toUpperCase()+' · back to P25 in '+mins+' min'}
  else n.textContent=''}}
// ---- P25 talkgroup + captions ----
function pollStatus(){fetch('/api/status',{cache:'no-store'}).then(function(r){return r.json()}).then(function(s){
 var c=s.current;
 if(c&&c.detail){if(c.detail.indexOf('active:')===0){var k=s.call;
   if(k&&k.tgid){$('p25tg').innerHTML='<a href="/archive/talkgroups#tg='+encodeURIComponent(k.tgid)+'">'+esc(k.talkgroup||('TG '+k.tgid))+'</a>'+
     (k.label_source&&k.label_source!=='user'&&k.label_source!=='none'?' <span style="font-size:.7rem;border:1px solid #555;border-radius:4px;padding:0 .3rem;color:#aaa">'+esc(k.label_source)+'</span>':'')}
   else $('p25tg').textContent=c.detail.replace('active:','').trim()||'MOSWIN P25';
   $('p25sub').textContent='call in progress'}
  else{$('p25tg').textContent='MOSWIN P25';$('p25sub').textContent='monitoring control channel'}}
 else{$('p25tg').textContent='MOSWIN P25';$('p25sub').textContent=(activeMode==='p25'?'control channel locking…':'not active')}
}).catch(function(){})}
var xsAtBottom=true;
function renderXscript(entries,live){
 var box=$('xscript');if(!box)return;var html='';
 entries.slice().reverse().forEach(function(e){var t=(e.ts||'').slice(11,19),dim=FLT&&e.tgid!=null&&!FQ.allows(FLT,e.tgid);
  html+='<div class="xs-line'+(dim?' dim':'')+'"><time>'+esc(t)+'</time><span class="xt">'+esc(e.text||'')+'</span></div>'});
 if(live)html+='<div class="xs-line live"><time>now</time><span class="xt">'+esc(live)+'</span></div>';
 box.innerHTML=html||'<div class="xs-empty">waiting for transcript&hellip;</div>';
 if(xsAtBottom)box.scrollTop=box.scrollHeight}
function pollTranscript(){
 fetch('/api/transcript?limit=60',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
  var es=d.entries||[],newest=(es[0]&&es[0].text)||'';
  fetch('/api/transcribe',{cache:'no-store'}).then(function(r){return r.json()}).then(function(c){
   var fresh=c.text&&(Date.now()/1000-(c.updated||0)<30);
   renderXscript(es,(fresh&&c.text!==newest)?c.text:'')
  }).catch(function(){renderXscript(es,'')})
 }).catch(function(){})}
// ---- P25 filtered listening (shared server filter; spec 2026-10-07) ----
/*FQ-BEGIN*/
var FQ={
 allows:function(f,tgid){var s=(f&&f.tg&&tgid!=null)?f.tg[String(tgid)]:null;return (s||(f&&f.default)||'play')==='play'},
 label:function(f){if(!f)return 'Filter';var m=0,p=0,k;for(k in f.tg){if(f.tg[k]==='mute')m++;else p++}
  return f.default==='mute'?'Filter · only '+p:(m?'Filter · '+m+' muted':'Filter · all')},
 merge:function(queue,calls,seen,nowSec,maxLag){var q=queue.slice(),skipped=0;
  calls.forEach(function(c){if(!seen[c.id]){seen[c.id]=1;q.push(c)}});
  if(q.length>1&&nowSec-q[0].start_ts>maxLag){skipped=q.length-1;q=q.slice(-1)}
  return {queue:q,skipped:skipped}},
 groups:function(rows){var order=['fire','ems','police','interop','other'],by={};
  rows.forEach(function(r){var g=order.indexOf(r.group)>=0?r.group:'other';(by[g]=by[g]||[]).push(r)});
  return order.filter(function(g){return by[g]}).map(function(g){return {group:g,rows:by[g]}})},
 setGroup:function(f,rows,state){var tg={},k;for(k in f.tg)tg[k]=f.tg[k];
  rows.forEach(function(r){tg[String(r.tgid)]=state});return {default:f.default,tg:tg}}
};
/*FQ-END*/
var FLT=null,fQueue=[],fSeen={},fAfter=null,fPlaying=null,fArmed=false,fSrc='live',fCanEdit=true,fSaveT=null,fGroups=[],fDirty=false,fMode='calls';
function fltLoad(force){return fetch('/api/archive/filter',{cache:'no-store'}).then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(d){
 if(fDirty&&!force)return;if(!d||typeof d.tg!=='object'||d.tg===null)return;
 FLT=d;$('fbtn').textContent=FQ.label(d);if(!$('fdrawer').hidden)renderDrawer()}).catch(function(){})}
function fAgo(ts){var s=Math.max(0,Date.now()/1000-ts);return s<90?Math.round(s)+'s ago':s<5400?Math.round(s/60)+'m ago':s<172800?Math.round(s/3600)+'h ago':Math.round(s/86400)+'d ago'}
function fClock(ts){return new Date(ts*1000).toLocaleTimeString([],{hour12:false})}
function fDur(s){s=Math.round(s||0);return Math.floor(s/60)+':'+('0'+s%60).slice(-2)}
function fShowNow(){var c=fPlaying;
 $('fnow').innerHTML=c?esc(c.label)+' <span class="sub">&middot; '+fClock(c.start_ts)+' &middot; '+fDur(c.duration)+'</span>':(fArmed?'listening &mdash; waiting for a filtered call&hellip;':'press Listen &mdash; filtered calls play as they finish');
 $('fstat').textContent=fQueue.length?fQueue.length+' queued':''}
function fNext(){var a=$('faudio');fPlaying=fArmed?(fQueue.shift()||null):null;fShowNow();if(!fPlaying)return;
 a.src=fPlaying.url;var p=a.play();
 if(p&&p.catch)p.catch(function(e){if(e&&e.name==='NotAllowedError'){fQueue.unshift(fPlaying);fPlaying=null;fArmed=false;$('fplay').innerHTML='&#9654; Listen';fShowNow()}})}
function fPoll(){if(fSrc!=='filt'||fMode!=='calls')return;
 fetch('/api/archive/live'+(fAfter==null?'':'?after='+fAfter),{cache:'no-store'}).then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(d){
  if(fSrc!=='filt'||fMode!=='calls')return;
  fAfter=d.last_id;if(!fArmed){fShowNow();return}
  var m=FQ.merge(fQueue,d.calls||[],fSeen,Date.now()/1000,120);fQueue=m.queue;
  if(m.skipped)showToast('skipped '+m.skipped+' older call'+(m.skipped>1?'s':''));
  if(!fPlaying)fNext();else fShowNow()}).catch(function(){$('fstat').textContent='archive unavailable — retrying'})}
function setSrc(s){fSrc=s;try{localStorage.setItem('p25src',s)}catch(e){}
 $('src-live').classList.toggle('sel',s==='live');$('src-filt').classList.toggle('sel',s==='filt');
 $('p25audio').hidden=s!=='live';$('fpanel').hidden=s!=='filt';
 if(s==='filt'){$('p25audio').pause();fltLoad();fPoll()}else{fArmed=false;fPlaying=null;fQueue=[];$('faudio').pause();$('fdrawer').hidden=true;$('fplay').innerHTML='&#9654; Listen'}}
function setFMode(m){fMode=m;try{localStorage.setItem('p25fmode',m)}catch(e){}
 $('fmode-calls').classList.toggle('sel',m==='calls');$('fmode-stream').classList.toggle('sel',m==='stream');
 fArmed=false;fPlaying=null;fQueue=[];var a=$('faudio');a.pause();$('fplay').innerHTML='&#9654; Listen';
 if(m==='stream'){a.src=ICE+'/ems-filtered.mp3';$('fplay').hidden=true;$('fstat').textContent='';$('fnow').textContent='server-filtered stream \u00b7 ~3 s behind live \u00b7 same URL works on speakers/apps'}
 else{a.removeAttribute('src');a.load();$('fplay').hidden=false;fShowNow()}}
$('fmode-calls').addEventListener('click',function(){setFMode('calls')});
$('fmode-stream').addEventListener('click',function(){setFMode('stream')});
function renderDrawer(){var f=FLT;if(!f)return;
 Array.prototype.forEach.call(document.querySelectorAll('#fdrawer [data-def]'),function(b){b.classList.toggle('sel',b.dataset.def===f.default)});
 $('fnote').textContent=fCanEdit?'':'view only — changing the filter needs admin sign-in';
 fGroups=FQ.groups(f.talkgroups||[]);var html='';
 fGroups.forEach(function(g,gi){
  html+='<div class="fgh"><span>'+esc(g.group)+'</span><span>'+(fCanEdit?'<button class="btn sm" data-grp="'+gi+'" data-st="play">all on</button> <button class="btn sm" data-grp="'+gi+'" data-st="mute">all off</button>':'')+'</span></div>';
  g.rows.forEach(function(r){var on=FQ.allows(f,r.tgid);
   html+='<div class="ftg'+(on?'':' off')+'"><label><input type="checkbox" data-tg="'+r.tgid+'"'+(on?' checked':'')+(fCanEdit?'':' disabled')+'> '+esc(r.label)+
    ' <span class="sub">'+r.tgid+(r.last_heard?' &middot; '+fAgo(r.last_heard):'')+(r.calls_24h?' &middot; '+r.calls_24h+'/24h':'')+'</span></label></div>'})});
 $('flist').innerHTML=html||'<div class="note">no talkgroups heard in the last 7 days</div>'}
function fChanged(){fDirty=true;$('fbtn').textContent=FQ.label(FLT);renderDrawer();clearTimeout(fSaveT);fSaveT=setTimeout(fSave,500)}
function fSave(){fSaveT=null;fetch('/api/archive/filter',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({default:FLT.default,tg:FLT.tg})})
 .then(function(r){if(r.status===403){fCanEdit=false;showToast('filter is view-only off-LAN (admin required)');fDirty=false;return fltLoad(true)}
  if(!r.ok)throw 0;return r.json().then(function(d){FLT.updated=d.updated;if(!fSaveT)fDirty=false})})
 .catch(function(){showToast('filter save failed — reverted');fDirty=false;fltLoad(true)})}
$('src-live').addEventListener('click',function(){setSrc('live')});
$('src-filt').addEventListener('click',function(){setSrc('filt')});
$('fplay').addEventListener('click',function(){fArmed=!fArmed;$('fplay').innerHTML=fArmed?'&#9632; Stop':'&#9654; Listen';
 if(fArmed){fNext()}else{fPlaying=null;fQueue=[];$('faudio').pause();fShowNow()}});
$('faudio').addEventListener('ended',function(){if(fMode!=='calls')return;fPlaying=null;fNext()});
$('faudio').addEventListener('error',function(){if(fMode!=='calls'||!fPlaying)return;fPlaying=null;fNext()});
$('fbtn').addEventListener('click',function(){var d=$('fdrawer');d.hidden=!d.hidden;if(!d.hidden){renderDrawer();fltLoad()}});
$('fdrawer').addEventListener('change',function(e){var t=e.target;if(!t.dataset||!t.dataset.tg||!FLT||!fCanEdit)return;
 FLT.tg[t.dataset.tg]=t.checked?'play':'mute';fChanged()});
$('fdrawer').addEventListener('click',function(e){var t=e.target;if(!FLT||!fCanEdit||!t.dataset)return;
 if(t.dataset.def){FLT.default=t.dataset.def;fChanged()}
 else if(t.dataset.grp!=null){FLT.tg=FQ.setGroup(FLT,fGroups[+t.dataset.grp].rows,t.dataset.st).tg;fChanged()}});
$('faddbtn').addEventListener('click',function(){if(!FLT||!fCanEdit)return;var v=$('faddtg').value.trim();
 if(!/^[1-9][0-9]{0,4}$/.test(v)||+v>65535){showToast('enter a talkgroup id (1-65535)');return}
 FLT.tg[v]='play';FLT.talkgroups=FLT.talkgroups||[];
 if(!FLT.talkgroups.some(function(r){return String(r.tgid)===v}))FLT.talkgroups.push({tgid:+v,label:'TG '+v,group:'other',last_heard:null,calls_24h:0,state:'play'});
 $('faddtg').value='';fChanged()});
fetch('/api/whoami',{cache:'no-store'}).then(function(r){return r.json()}).then(function(w){fCanEdit=!!w.admin}).catch(function(){});
// ---- ATC tuner (preempts NOAA) ----
function lcd(freq,mode,label){
 if(!freq){$('band').textContent='ATC';$('freq').innerHTML='---.---<span class="unit">MHz</span>';$('call').innerHTML='Airband / FM monitor &middot; pick a preset or direct-tune';return}
 $('band').textContent=modeLabel(mode);
 $('freq').innerHTML=fmtMHz(freq)+'<span class="unit">MHz</span>';
 $('call').innerHTML=label?esc(label)+' <span class="sub">&middot; '+fmtMHz(freq)+' '+modeLabel(mode)+'</span>':'<span class="sub">'+fmtMHz(freq)+'</span>'}
function renderPresets(){
 var g=$('presets');g.innerHTML='';
 presets.forEach(function(p){
  var b=document.createElement('button');
  b.className='preset'+(active&&active===p.freq?' active':'');
  b.innerHTML='<span class="plabel">'+esc(p.label)+'</span><span class="pdesc">'+fmtMHz(p.freq)+' '+modeLabel(p.mode)+'</span>';
  b.addEventListener('click',function(){tune(p.freq,p.mode,p.label)});
  g.appendChild(b)})}
function playATC(){var u=ATC_MOUNT,sep=u.indexOf('?')>=0?'&':'?';audio.src=u+sep+'t='+Date.now();audio.volume=$('vol').value/100;
 var pr=audio.play();if(pr&&pr.catch)pr.catch(function(e){isPlaying=false;$('play').innerHTML='&#9654;';setLed('err');showToast('Play failed: '+e.message)});
 isPlaying=true;$('play').innerHTML='&#10073;&#10073;'}
function pauseATC(){audio.pause();audio.src='';isPlaying=false;$('play').innerHTML='&#9654;'}
function tune(freq,mode,label){
 if(tuning)return;tuning=true;setView('atc');
 setSwitching('Switching to ATC… ~15s (takes the shared tuner)');
 setStatus('Tuning '+fmtMHz(freq)+' '+modeLabel(mode)+'…');setLed('amber');if(isPlaying)pauseATC();
 var sq=parseInt($('sq').value)||0;
 fetch('/api/monitor/tune',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({freq:freq,mode:mode,squelch:sq,latch:$('latch').checked})})
  .then(function(r){return r.json().then(function(j){return{ok:r.ok,j:j}})}).then(function(res){
   if(!res.ok)throw new Error(res.j.error||res.j.msg||'tune failed');
   active=freq;lcd(freq,mode,label);renderPresets();$('stop').disabled=false;
   setStatus('Waiting for stream…');return waitActive(freq)})
  .then(function(){setStatus('');setSwitching('');setLed('on');playATC()})
  .catch(function(e){setLed('err');setStatus('Error: '+e.message);setSwitching('');showToast('Tune failed: '+e.message)})
  .then(function(){tuning=false})}
function waitActive(freq){
 var deadline=Date.now()+22000;
 return new Promise(function(resolve){
  (function poll(){
   if(Date.now()>deadline){resolve();return}
   fetch('/api/monitor',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
    if(d.active&&d.freq===freq){setTimeout(resolve,3000)}else{setTimeout(poll,600)}
   }).catch(function(){setTimeout(poll,600)})
  })()})}
function stopATC(){pauseATC();setLed('');
 fetch('/api/monitor/stop',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(function(){});
 active=null;$('stop').disabled=true;lcd(null,null,null);renderPresets();setStatus('Stopped — returning to NOAA');setTimeout(function(){setStatus('')},2500)}
function commitDirect(){var f=$('dtfreq').value.trim();if(!f){showToast('Enter a frequency');return}
 var m=$('dtmode').value;$('tunemodal').classList.remove('show');
 var hz=parseFloat(f.replace(/[mM]$/,''));hz=hz<1000?hz*1e6:hz;tune(Math.round(hz),m,f)}
function pollMonitor(){
 fetch('/api/monitor',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
  if(d.presets&&d.presets.length&&!presets.length){presets=d.presets;renderPresets()}
  if(d.mount)ATC_MOUNT=d.mount;
  if(!d.active&&active!==null&&!tuning){active=null;pauseATC();setLed('');$('stop').disabled=true;lcd(null,null,null);renderPresets()}
  if(d.active&&active===null){active=d.freq;var p=presets.filter(function(x){return x.freq===d.freq})[0];lcd(d.freq,d.mode,p?p.label:'');$('stop').disabled=false;setLed('on');renderPresets()}
 }).catch(function(){})}
// ---- wiring ----
['noaa','p25','atc','acars','vdl2'].forEach(function(k){$('m-'+k).addEventListener('click',function(){clickMode(k)})});
$('play').addEventListener('click',function(){if(isPlaying)pauseATC();else if(active)playATC();else showToast('Pick a preset first')});
$('stop').addEventListener('click',stopATC);
$('tune').addEventListener('click',function(){$('tunemodal').classList.add('show');setTimeout(function(){$('dtfreq').focus()},60)});
$('dtgo').addEventListener('click',commitDirect);
$('dtcancel').addEventListener('click',function(){$('tunemodal').classList.remove('show')});
$('dtfreq').addEventListener('keydown',function(e){if(e.key==='Enter')commitDirect();if(e.key==='Escape')$('tunemodal').classList.remove('show')});
$('tunemodal').addEventListener('click',function(e){if(e.target.id==='tunemodal')$('tunemodal').classList.remove('show')});
$('vol').addEventListener('input',function(e){audio.volume=e.target.value/100;localStorage.setItem('mon.vol',e.target.value);
 $('volicon').innerHTML=e.target.value==0?'&#128263;':e.target.value<50?'&#128264;':'&#128266;'});
$('sq').addEventListener('input',function(e){var v=parseInt(e.target.value);$('sqval').textContent=v===0?'OFF':(v/150*18).toFixed(1)+'dB';localStorage.setItem('mon.sq',v)});
var sv=localStorage.getItem('mon.vol');if(sv!=null){$('vol').value=sv;$('vol').dispatchEvent(new Event('input'))}
var ss=localStorage.getItem('mon.sq');if(ss!=null){$('sq').value=ss;$('sq').dispatchEvent(new Event('input'))}
function pollR2(){fetch('/api/r2/state',{cache:'no-store'}).then(function(r){return r.json()}).then(applyR2).catch(function(){})}
(function(){var xb=$('xscript');if(xb)xb.addEventListener('scroll',function(){xsAtBottom=(xb.scrollHeight-xb.scrollTop-xb.clientHeight)<40})})();
pollR2();pollMonitor();pollStatus();pollTranscript();fltLoad();
(function(){var s='live';try{s=localStorage.getItem('p25src')||'live'}catch(e){}try{if(localStorage.getItem('p25fmode')==='stream')setFMode('stream')}catch(e){}if(s==='filt')setSrc('filt')})();
setInterval(pollR2,4000);setInterval(pollMonitor,5000);setInterval(pollStatus,4000);setInterval(pollTranscript,5000);setInterval(fPoll,1500);setInterval(fltLoad,30000);
</script></body></html>"""


def log(msg: str) -> None:
    print(msg, flush=True)


def _int(val, default: int) -> int:
    """Parse a query-string int, falling back to default on junk (no 500s)."""
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


class TagFile:
    """tgid -> (label, source) from the TSV p25-archive publishes
    (tgid<TAB>label[<TAB>source]); re-read whenever its mtime changes, so a
    label saved at ems.rg2.io/archive/talkgroups shows on the next call."""

    def __init__(self, path):
        self.path, self._mtime, self._tags = path, None, {}
        self._lock = threading.Lock()

    def _maybe_reload(self):
        try:
            st = os.stat(self.path)
            m = (st.st_mtime_ns, st.st_ino, st.st_size)
        except OSError:
            self._mtime, self._tags = None, {}
            return
        if m == self._mtime:
            return
        tags = {}
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if not line.strip() or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) >= 2 and parts[0].strip().isdigit():
                        src = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else "user"
                        tags[parts[0].strip()] = (parts[1].strip(), src)
        except (OSError, ValueError) as e:
            log(f"tags: could not read {self.path}: {e}")
            return  # keep old labels; key not advanced so we retry
        self._tags, self._mtime = tags, m
        log(f"tags: loaded {len(tags)} label(s) from {self.path}")

    def get(self, tgid):
        with self._lock:
            self._maybe_reload()
            return self._tags.get(str(tgid))


TAGS = TagFile(TGID_TAGS)
_tags_err_logged = False


class State:
    """Shared between the poller thread and HTTP handlers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.last_trunk = 0.0          # monotonic ts of last trunk_update seen
        self.cur_tgid = None           # str | None — from change_freq
        self.cur_tag = None
        self.cur_srcaddr = None        # str | None — from trunk_update srcaddr
        self.open_call = None          # dict | None
        self.events = deque(maxlen=EVENTS_MAX)
        self.cur_encrypted = None      # bool | None — from trunk_update

    # -- event persistence ----------------------------------------------------

    def load_events(self):
        try:
            with open(EVENTS_PATH) as f:
                lines = f.readlines()[-EVENTS_MAX:]
            for line in lines:
                try:
                    self.events.append(json.loads(line))
                except ValueError:
                    pass
            log(f"events: loaded {len(self.events)} from {EVENTS_PATH}")
        except OSError:
            pass

    def persist_event(self, ev: dict):
        try:
            with open(EVENTS_PATH, "a") as f:
                f.write(json.dumps(ev) + "\n")
            if os.path.getsize(EVENTS_PATH) > COMPACT_BYTES:
                with open(EVENTS_PATH, "w") as f:
                    for e in self.events:
                        f.write(json.dumps(e) + "\n")
        except OSError as e:
            log(f"events: persist failed: {e}")

    # -- call-event tracking (caller holds the lock) ---------------------------

    def label_for(self, tgid):
        """(label, source): published TSV > op25's tag (frozen at op25 start) > raw."""
        try:
            hit = TAGS.get(tgid)
        except Exception as e:
            global _tags_err_logged
            if not _tags_err_logged:
                _tags_err_logged = True
                log(f"tags: lookup failed: {e.__class__.__name__}: {e}")
            hit = None
        if hit:
            return hit
        if self.cur_tag:
            return self.cur_tag, "op25"
        return f"TG {tgid}", "none"

    def open_event(self, tgid):
        label, src = self.label_for(tgid)
        self.open_call = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "t": time.time(),
            "talkgroup": label,
            "label_source": src,
            "tgid": str(tgid),
            "radio": str(self.cur_srcaddr) if self.cur_srcaddr else None,
            "encrypted": None,  # filled by on_tgid from polls AFTER open (op25 resets per call)
            "filename": None, "path": None, "size_kb": None, "transcript": None,
            "_last_seen": time.monotonic(),
        }

    def close_event(self):
        if not self.open_call:
            return
        ev = {k: v for k, v in self.open_call.items() if not k.startswith("_")}
        self.open_call = None
        self.events.append(ev)
        self.persist_event(ev)
        log(f"call: {ev['ts']} {ev['talkgroup']} (tg {ev['tgid']})")

    def on_tgid(self, tgid):
        """Called every poll with the current tgid (may be None)."""
        now = time.monotonic()
        if tgid is not None:
            tgid = str(tgid)
            if self.open_call and self.open_call["tgid"] == tgid:
                self.open_call["_last_seen"] = now
                if self.cur_srcaddr and not self.open_call["radio"]:
                    self.open_call["radio"] = str(self.cur_srcaddr)
                if self.cur_encrypted is True:
                    self.open_call["encrypted"] = True
                elif self.cur_encrypted is False and self.open_call.get("encrypted") is None:
                    self.open_call["encrypted"] = False
            else:
                self.close_event()
                self.open_event(tgid)
        elif self.open_call and now - self.open_call["_last_seen"] > CALL_CLOSE_S:
            self.close_event()


STATE = State()


# -- op25 terminal poller ------------------------------------------------------

def _encrypted_from(m):
    v = m.get("encrypted")
    if v is None:
        return None
    try:
        return bool(int(v))
    except (TypeError, ValueError):
        return None


def poll_op25_once():
    body = json.dumps([{"command": "update", "arg1": 0, "arg2": 0,
                        "uuid": _CLIENT_UUID}]).encode()
    req = urllib.request.Request(OP25_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=3) as resp:
        msgs = json.loads(resp.read().decode() or "[]")
    if not isinstance(msgs, list):
        return
    with STATE.lock:
        for m in msgs:
            if not isinstance(m, dict):
                continue
            jt = m.get("json_type")
            if jt == "trunk_update":
                STATE.last_trunk = time.monotonic()
                src = m.get("srcaddr")
                if src:  # nonzero radio id of the active call
                    STATE.cur_srcaddr = src
                enc = _encrypted_from(m)  # only trunk_update carries it (change_freq doesn't)
                if enc is not None:
                    STATE.cur_encrypted = enc
            elif jt == "change_freq":
                # event message: arrives on retune; tgid None = back on control
                new_tgid = m.get("tgid")
                if new_tgid != STATE.cur_tgid:
                    STATE.cur_encrypted = None  # new call: drop previous call's flag
                STATE.cur_tgid = new_tgid
                STATE.cur_tag = m.get("tag") or None
                if STATE.cur_tgid is None:
                    STATE.cur_srcaddr = None
                    STATE.cur_encrypted = None
        STATE.on_tgid(STATE.cur_tgid)


def poller():
    while True:
        try:
            poll_op25_once()
        except Exception as e:  # op25 down/restarting — staleness handles it
            with STATE.lock:
                STATE.on_tgid(None)
            log(f"poll: {e.__class__.__name__}: {e}")
        time.sleep(POLL_S)


# -- HTTP layer -----------------------------------------------------------------

def status_payload() -> dict:
    with STATE.lock:
        fresh = (time.monotonic() - STATE.last_trunk) < STALE_S and STATE.last_trunk > 0
        if not fresh:
            return {"current": None, "call": None, "sdr_owner": "op25", "upcoming_passes": []}
        if STATE.open_call:
            detail = f"active: {STATE.open_call['talkgroup']}"
        else:
            detail = "monitoring control channel"
        # `call` only while op25 is actually on a voice channel: open_call lingers
        # ~CALL_CLOSE_S after op25 returns to control (cur_tgid None), and
        # p25-recorder would stamp that stale talkgroup onto the next call.
        call = ({k: STATE.open_call.get(k) for k in ("tgid", "talkgroup", "radio", "label_source", "encrypted")}
                if STATE.open_call and STATE.cur_tgid is not None else None)
        return {"current": {"name": "ems_scanner", "detail": detail}, "call": call,
                "sdr_owner": "op25", "upcoming_passes": []}


def calls_payload(limit: int) -> list:
    with STATE.lock:
        out = list(STATE.events)
        if STATE.open_call:  # live call shows at the top too
            out.append({k: v for k, v in STATE.open_call.items()
                        if not k.startswith("_")})
    return list(reversed(out))[:max(1, limit)]


# -- EMS transcripts (produced by scanner-transcribe on this host) -------------
# op25 has no per-call recordings, so transcription is monitor-mode (rolling
# captions of the live /ems.mp3). That output is stream-level, not call-keyed —
# hence it surfaces here, not in the per-call `transcript` field (which stays
# null). Shapes match the V1 scanner-ui contract exactly so existing clients work.

def live_caption() -> dict:
    """Latest live caption written to tmpfs by scanner-transcribe."""
    try:
        with open(TRANSCRIBE_STATE_PATH, encoding="utf-8") as f:
            return json.loads(f.read())
    except (OSError, ValueError):
        return {"text": "", "source": "", "context": "", "updated": 0}


def transcript_days() -> list:
    """Dates (newest first) that have a transcript log."""
    try:
        days = [os.path.basename(p)[:-6]  # strip ".jsonl"
                for p in glob.glob(os.path.join(TRANSCRIPTS_DIR, "*.jsonl"))]
    except OSError:
        days = []
    return sorted((d for d in days if _DATE_RE.match(d)), reverse=True)


def read_transcript_day(date: str, limit: int = 1000) -> list:
    """Parse one day's JSONL transcript log, newest first."""
    if not _DATE_RE.match(date or ""):
        return []
    path = os.path.join(TRANSCRIPTS_DIR, f"{date}.jsonl")
    entries = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    entries.reverse()
    return entries[:max(1, limit)]


def transcript_payload(date: str, limit: int) -> dict:
    days = transcript_days()
    if not date:
        date = days[0] if days else ""
    return {"date": date, "days": days,
            "entries": read_transcript_day(date, limit) if date else []}


# ---- access control (platform spec 2026-10-01-radio-authentik-access) -------
# NPMplus always sets X-Real-IP to the true client ($remote_addr) and, for
# off-LAN requests, forwards Authentik's X-authentik-* identity. Proxy headers
# are honoured ONLY when the socket peer is in TRUSTED_PROXIES; otherwise the
# caller is judged by its own peer address. Fails closed when neither is valid.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
# Keep in step with platform terraform/registry/auth.json lan_cidrs
# (platform/tools/validate_registry.py checks).
DEFAULT_TRUSTED_CIDRS = (
    "192.168.6.0/24,192.168.85.0/24,192.168.4.0/24,192.168.15.0/24,"
    "192.168.152.0/24,192.168.20.0/24,192.168.2.0/24,192.168.3.0/24,"
    "192.168.10.0/24,100.64.0.0/10,127.0.0.0/8")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS", DEFAULT_TRUSTED_CIDRS).split(",")
    if c.strip())
# Reverse proxies allowed to assert X-Real-IP / X-authentik-* (loopback,
# NPMplus, and the radio-compute /api/scanner gateway). Empty fails closed.
# NPMplus is an HA pair: backends see the nodes (.47/.48) as the peer, never the
# .49 VIP. .84 is the radio app's /api/scanner gateway.
DEFAULT_TRUSTED_PROXIES = ("127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,"
                           "192.168.40.49/32,192.168.6.84/32")
TRUSTED_PROXIES = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES).split(",")
    if c.strip())
MAX_BODY = 1 << 20  # 1 MB


def _ip_in(ip, nets):
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(addr in net for net in nets)


def _ip_trusted(ip):
    return _ip_in(ip, TRUSTED_NETS)


def _from_proxy(peer):
    if not TRUSTED_PROXIES:
        return False
    return _ip_in(peer, TRUSTED_PROXIES)


def auth_context(headers, peer=None):
    via_proxy = _from_proxy(peer)
    real_ip = (headers.get("X-Real-IP") or "").strip() if via_proxy else ""
    user = (headers.get("X-authentik-username") or "") if via_proxy else ""
    groups = ([g for g in (headers.get("X-authentik-groups") or "").split("|") if g]
              if via_proxy else [])
    real_ip = real_ip or (peer or "")
    trusted = _ip_trusted(real_ip)
    return {"real_ip": real_ip, "user": user, "groups": groups,
            "trusted": trusted, "admin": trusted or ADMIN_GROUP in groups}


def is_forbidden_write(method, headers, peer=None):
    return method.upper() in WRITE_METHODS and not auth_context(headers, peer)["admin"]


def is_json_request(headers):
    return (headers.get("Content-Type") or "").strip().lower().startswith("application/json")


def is_allowed_post_type(headers, path):
    """CSRF gate for POSTs: JSON everywhere. The archive proxy also takes
    text/csv (talkgroup import) - like JSON it is not a CORS-simple type, so a
    cross-site form cannot send it, and p25-archive checks the type per route."""
    if is_json_request(headers):
        return True
    ctype = (headers.get("Content-Type") or "").strip().lower()
    return _is_archive_path(path) and ctype.startswith("text/csv")


class Handler(BaseHTTPRequestHandler):
    server_version = "scanner-api/1.0"

    def _send(self, code: int, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, code: int, html: str):
        data = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):  # journal noise control
        pass

    def _proxy_archive(self, method, body=b""):
        """Stream a request through to p25-archive (127.0.0.1:8083). The write
        guard has already run in do_POST/do_DELETE."""
        u = urlparse(ARCHIVE_URL)
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30)
        hdrs = {k: self.headers[k] for k in ("Range", "Content-Type") if self.headers.get(k)}
        try:
            conn.request(method, self.path, body=body or None, headers=hdrs)
            r = conn.getresponse()
        except OSError as e:
            conn.close()
            return self._send(502, {"error": f"archive unavailable: {e}"})
        try:
            self.send_response(r.status)
            for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges",
                      "Cache-Control", "Content-Disposition"):
                v = r.getheader(k)
                if v:
                    self.send_header(k, v)
            self.end_headers()
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            conn.close()

    def do_DELETE(self):
        if is_forbidden_write("DELETE", self.headers, self.client_address[0]):
            return self._send(403, {"ok": False, "error": "admin required"})
        if _is_archive_path(urlparse(self.path).path):
            return self._proxy_archive("DELETE")
        self._send(404, {"error": "not found"})

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/whoami":
            return self._send(200, auth_context(self.headers, self.client_address[0]))
        if _is_archive_path(url.path):
            return self._proxy_archive("GET")
        if url.path == "/":
            self._send_html(200, CAPTIONS_HTML)
        elif url.path == "/api":
            self._send(200, {
                "service": "scanner-api (V2 bridge)",
                "endpoints": ["/api/status", "/api/calls?limit=N",
                              "/api/transcribe", "/api/transcript?date=&limit=N",
                              "/api/source/moswin", "/api/monitor/squelch",
                              "/api/r2/state", "/api/r2/mode (POST {mode:p25|atc|acars|vdl2, latch?, hold_until?})",
                              "/archive"],
                "audio": "https://icecast.rg2.io/ems.mp3",
                "console": "https://scanner.rg2.io/",
                "ui": "/",
            })
        elif url.path == "/api/status":
            self._send(200, status_payload())
        elif url.path == "/api/calls":
            q = parse_qs(url.query)
            limit = _int(q.get("limit", ["15"])[0], 15)
            self._send(200, calls_payload(limit))
        elif url.path == "/api/transcribe":
            self._send(200, live_caption())
        elif url.path == "/api/transcript":
            q = parse_qs(url.query)
            date = q.get("date", [""])[0]
            limit = _int(q.get("limit", ["1000"])[0], 1000)
            self._send(200, transcript_payload(date, limit))
        elif url.path == "/api/monitor/squelch":
            self._send(200, {"enabled": False, "active_on_monitor": False})
        elif url.path == "/api/monitor":
            self._send(200, monitor_state())
        elif url.path == "/api/r2/state":
            self._send(200, r2_state())
        elif url.path.startswith("/recordings/"):
            self._send(404, {"error": "no recordings on scanner v2 yet"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if is_forbidden_write("POST", self.headers, self.client_address[0]):
            return self._send(403, {"ok": False, "error": "admin required"})
        if not is_allowed_post_type(self.headers, urlparse(self.path).path):
            return self._send(415, {"ok": False, "error": "Content-Type must be application/json"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            return self._send(413, {"ok": False, "error": "body too large"})
        raw_body = self.rfile.read(length) if length else b""
        if _is_archive_path(urlparse(self.path).path):
            return self._proxy_archive("POST", raw_body)
        url = urlparse(self.path)
        body = raw_body.decode("utf-8", "replace") if raw_body else ""
        if url.path == "/api/source/moswin":
            self._send(200, {"status": "already moswin", "source": "moswin"})
        elif url.path == "/api/monitor/tune":
            try:
                d = json.loads(body or "{}")
                freq = parse_freq(d["freq"])
            except (ValueError, TypeError, KeyError):
                self._send(400, {"error": "freq required (e.g. 162.550M or Hz)"})
                return
            ok, msg = monitor_tune(freq, str(d.get("mode", "nfm")),
                                   float(d.get("squelch", 0) or 0),
                                   bool(d.get("latch")), float(d.get("hold_until") or 0))
            st = monitor_state()
            st["msg"] = msg
            self._send(200 if ok else 400, st)
        elif url.path == "/api/monitor/stop":
            _ok, msg = monitor_stop()
            st = monitor_state()
            st["msg"] = msg
            self._send(200, st)
        elif url.path == "/api/r2/mode":
            try:
                d = json.loads(body or "{}")
                mode = str(d.get("mode", ""))
                freq = parse_freq(d["freq"]) if d.get("freq") else None
            except (ValueError, TypeError, KeyError):
                self._send(400, {"error": "mode required (p25|atc|acars|vdl2); atc needs freq"})
                return
            ok, msg = r2_set_mode(mode, freq, str(d.get("audio_mode", "am")),
                                  float(d.get("squelch", 0) or 0),
                                  bool(d.get("latch")), float(d.get("hold_until") or 0))
            self._send(200 if ok else 400, {"ok": ok, "msg": msg, **r2_state()})
        else:
            self._send(404, {"error": "not found"})


def main():
    STATE.load_events()
    threading.Thread(target=poller, daemon=True, name="op25-poller").start()
    srv = ThreadingHTTPServer(("0.0.0.0", API_PORT), Handler)
    log(f"scanner-api listening on :{API_PORT} (op25 terminal: {OP25_URL})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
