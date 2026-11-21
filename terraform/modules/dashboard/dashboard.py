#!/usr/bin/env python3
"""dashboard.py — unified platform landing page + status aggregator (home.rg2.io).

The platform has grown to ~7 independent web surfaces (radio, scanner, GOES,
weather, ADS-B, Icecast …), each its own origin with no common front door. This
service is that front door: a Material-Design-3 (dark) page with one rich, live
tile per service domain, each showing real-time status + an embedded preview and
a button to open the service's full UI.

WHY a server-side aggregator (not browser fetch): the page is served over HTTPS
(via NPMplus) but every backend status API is plain HTTP on the Server VLAN, so a
browser on https://home.rg2.io cannot fetch() http://192.168.6.x (mixed-content
block) even though the backends send Access-Control-Allow-Origin: *. So a
background thread polls all backends server-side and the page reads ONE
same-origin aggregate (GET /api/dashboard). The GOES thumbnail is likewise
proxied through this origin (GET /api/proxy/goes-latest.png). Audio plays from the
already-TLS https://icecast.rg2.io URL, so no mixed content there.

Stdlib only (mirrors goes_gallery.py / wx_alert.py). Config via env (see
/etc/dashboard/dashboard.env). Every backend poll is wrapped + timeout-bounded;
one slow/down backend never blocks the page — its tile degrades to "unknown".
"""
import json
import os
import re
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

# ---- Config ---------------------------------------------------------------
PORT = int(os.environ.get("DASH_PORT", "8080"))
SITE_TITLE = os.environ.get("DASH_TITLE", "rg2.io platform")
POLL_INTERVAL = int(os.environ.get("DASH_POLL_INTERVAL", "15"))
TIMEOUT = float(os.environ.get("DASH_TIMEOUT", "2.5"))

# Backend bases (HTTP, on the Server VLAN — polled server-side).
RADIO_BASE = os.environ.get("DASH_RADIO_BASE", "http://192.168.6.84:8080")
SCANNER_BASE = os.environ.get("DASH_SCANNER_BASE", "http://192.168.6.83:8081")
GOES_BASE = os.environ.get("DASH_GOES_BASE", "http://192.168.6.85:8095")
WX_BASE = os.environ.get("DASH_WX_BASE", "http://192.168.6.84:8090")
WEATHER_BASE = os.environ.get("DASH_WEATHER_BASE", "http://192.168.6.87")
ADSB_BASE = os.environ.get("DASH_ADSB_BASE", "http://192.168.6.86:8080")
ICECAST_BASE = os.environ.get("DASH_ICECAST_BASE", "http://192.168.6.82:8000")
COMICS_BASE = os.environ.get("DASH_COMICS_BASE", "http://192.168.6.89:8080")
# AIS-catcher's built-in web server on scanner-compute (dedicated indoor RTL v4).
AIS_BASE = os.environ.get("DASH_AIS_BASE", "http://192.168.6.83:8100")
# ACARS Hub (acars.rg2.io — 4th container on the adsb-feeder LXC). It's a React
# SPA with NO REST API; its live datalink stream is read over socket.io (see
# AcarsFeed). Same host as ADSB_BASE, different port.
ACARS_BASE = os.environ.get("DASH_ACARS_BASE", "http://192.168.6.86:8342")
# How many recent datalink messages the ADS-B tile's intercept log carries.
ACARS_RECENT_MAX = int(os.environ.get("DASH_ACARS_RECENT", "40"))
# A vessel counts as "in view" if AIS-catcher heard it this recently (seconds).
AIS_INVIEW_SEC = int(os.environ.get("DASH_AIS_INVIEW_SEC", "600"))

# Public "open" URLs (the dive-in target for each tile). TLS, via NPMplus.
OPEN_RADIO = os.environ.get("DASH_OPEN_RADIO", "https://radio.rg2.io/dash")
OPEN_SCANNER = os.environ.get("DASH_OPEN_SCANNER", "https://ems.rg2.io")
OPEN_GOES = os.environ.get("DASH_OPEN_GOES", "https://goes.rg2.io")
# GOES dish-aiming/peaking tool (goes-aim.service on the GOES Pi, LAN-only HTTP).
OPEN_GOES_AIM = os.environ.get("DASH_OPEN_GOES_AIM", "http://192.168.6.134:8091/")
# Meteor-M2 LRPT gallery (radio app /wxsat — the wxsat scheduler decodes off the
# GOES Pi's Nooelec). The tile reuses RADIO_BASE for its /api/wxsat/* backend.
OPEN_METEOR = os.environ.get("DASH_OPEN_METEOR", "https://radio.rg2.io/wxsat")
OPEN_WEATHER = os.environ.get("DASH_OPEN_WEATHER", "https://w.rg2.io")
OPEN_ADSB = os.environ.get("DASH_OPEN_ADSB", "https://adsb.rg2.io")
OPEN_ICECAST = os.environ.get("DASH_OPEN_ICECAST", "https://icecast.rg2.io")
# comics-display has no public NPM host yet — open the LAN UI directly.
OPEN_COMICS = os.environ.get("DASH_OPEN_COMICS", COMICS_BASE.rstrip("/") + "/")
OPEN_AIS = os.environ.get("DASH_OPEN_AIS", "https://ais.rg2.io")
# Fleet tile dive-in: the RF-chain registry, where every receiver lives.
OPEN_FLEET = os.environ.get("DASH_OPEN_FLEET", "https://rf.rg2.io")
# Public audio mount for the radio tile's inline player (already TLS).
FM_AUDIO_URL = os.environ.get("DASH_FM_AUDIO_URL", "https://icecast.rg2.io/fm.mp3")
# Public Icecast base — the radio tile plays the live mount (FM or AM) from here.
ICECAST_PUBLIC = os.environ.get("DASH_ICECAST_PUBLIC", "https://icecast.rg2.io")
# Belchertown's generated data file — current conditions from the Davis station.
WEATHER_DATA_URL = os.environ.get("DASH_WEATHER_JSON",
                                  WEATHER_BASE.rstrip("/") + "/json/weewx_data.json")
# Continuous NOAA Weather Radio mount (HF+ 162.550) — played on the weather tile.
WX_AUDIO_URL = os.environ.get("DASH_WX_AUDIO_URL", "https://icecast.rg2.io/wx.mp3")

# GOES freshness thresholds (seconds): newer than OK is green; older than DOWN is
# red. The headline is a derived Cape-crop that regenerates slower than the raw ABI
# cadence, so OK is generous (1 h) to avoid a perpetually-amber tile.
GOES_OK_AGE = int(os.environ.get("DASH_GOES_OK_AGE", "3600"))       # 1 h
GOES_DOWN_AGE = int(os.environ.get("DASH_GOES_DOWN_AGE", "21600"))  # 6 h

# ---- Shared state ---------------------------------------------------------
_LOCK = threading.Lock()
SNAPSHOT = {"updated": 0, "domains": {}}
# Latest GOES image path (relative to GOES_BASE) for the proxy route.
_GOES_IMG = {"path": None}
# Whether comics-display currently has a comic selected (gate the thumb proxy).
_COMICS_CUR = {"id": None}
# Latest Meteor thumb path (relative to RADIO_BASE) for the proxy route.
_METEOR_IMG = {"path": None}
# Previous ADS-B sample for a message-rate delta.
_ADSB_PREV = {"messages": None, "now": None}


# ---- Fetch helpers --------------------------------------------------------
def _get_json(url):
    """GET url, parse JSON. Returns (data, None) or (None, error_str)."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "rg2-dashboard"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace")), None
    except Exception as e:  # noqa: BLE001 — any failure = backend unreachable
        return None, str(e)


def _head_ok(url):
    try:
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": "rg2-dashboard"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return 200 <= r.status < 400
    except Exception:  # noqa: BLE001
        return False


def _first(d, *keys, default=None):
    """First present, non-empty value among keys in dict d (shallow)."""
    if not isinstance(d, dict):
        return default
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return default


def _num(s):
    """Leading number out of a formatted string ('96.4 &#176;F' -> 96.4)."""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    buf = ""
    for ch in str(s):
        if ch.isdigit() or ch in ".-":
            buf += ch
        elif buf:
            break
    try:
        return float(buf)
    except ValueError:
        return None


def _ago(sec):
    if sec is None:
        return "?"
    sec = int(sec)
    if sec < 90:
        return f"{sec}s ago"
    if sec < 5400:
        return f"{sec // 60}m ago"
    if sec < 172800:
        return f"{sec // 3600}h ago"
    return f"{sec // 86400}d ago"


# ---- ACARS Hub live feed (socket.io polling client) -----------------------
def _norm_acars(m):
    """Normalize one ACARS Hub `msghtml` payload into a compact log row."""
    mt = str(m.get("message_type") or "").upper()
    if "VDL" in mt:
        typ = "VDL2"
    elif "HFDL" in mt:
        typ = "HFDL"
    elif "ACARS" in mt:
        typ = "ACARS"
    else:
        typ = mt or "MSG"
    hexid = str(m.get("icao_hex") or m.get("icao") or "").strip().lower() or None
    flight = str(m.get("icao_flight") or m.get("flight")
                 or m.get("iata_flight") or "").strip()
    text = str(m.get("text") or "")
    if not text.strip():
        # Raw text is often empty (handshakes/ACKs) — fall back to the decoder's
        # human description so the log row still says something.
        dt = m.get("decodedText")
        if isinstance(dt, dict) and isinstance(dt.get("formatted"), list):
            text = "; ".join(str(f.get("value", "")) for f in dt["formatted"][:2]
                             if isinstance(f, dict) and f.get("value"))
    text = re.sub(r"\s+", " ", text).strip()[:90]
    return {
        "t": int(m.get("timestamp") or time.time()),
        "type": typ,
        "hex": hexid,
        "flight": flight,
        "tail": str(m.get("tail") or "").strip(),
        "airline": str(m.get("airline") or "").strip(),
        "label": str(m.get("label") or "").strip(),
        "label_type": str(m.get("label_type") or "").strip(),
        "text": text,
        "station": str(m.get("station_id") or "").strip(),
        "uid": str(m.get("uid")
                   or f'{m.get("timestamp", "")}-{hexid or ""}-{m.get("msgno", "")}'),
    }


class AcarsFeed:
    """Maintains a live socket.io connection to the ACARS Hub's /main namespace
    and keeps a ring buffer of recent datalink messages.

    The Hub is a React SPA with NO REST API, so the only server-side way to read
    its live stream is to speak socket.io. We use the HTTP long-polling transport
    (stdlib urllib — no websocket client needed):
        GET  /socket.io/?EIO=4&transport=polling          -> open packet, get sid
        POST .../&sid=<sid>  body '40/main,'               -> connect namespace
        POST .../&sid=<sid>  body '42/main,["page_change",{"page":"live-messages"}]'
        GET  .../&sid=<sid>  (repeat)                      -> 42/main,[event,data]
    Engine.IO pings ('2') are answered with pongs ('3'); any error -> reconnect.
    """

    def __init__(self, base):
        self.base = base.rstrip("/")
        self.recent = deque(maxlen=ACARS_RECENT_MAX)
        self.times = deque(maxlen=1200)   # arrival epochs -> rolling msg rate
        self.total = 0
        self.connected = False
        self._lock = threading.Lock()

    def _open(self):
        url = f"{self.base}/socket.io/?EIO=4&transport=polling"
        req = urllib.request.Request(url, headers={"User-Agent": "rg2-dashboard"})
        with urllib.request.urlopen(req, timeout=TIMEOUT + 5) as r:
            body = r.read().decode("utf-8", "replace")
        return json.loads(body.split("\x1e")[0][1:])["sid"]

    def _post(self, sid, payload):
        url = f"{self.base}/socket.io/?EIO=4&transport=polling&sid={sid}"
        req = urllib.request.Request(
            url, data=payload.encode(), method="POST",
            headers={"User-Agent": "rg2-dashboard",
                     "Content-Type": "text/plain;charset=UTF-8"})
        with urllib.request.urlopen(req, timeout=TIMEOUT + 5) as r:
            r.read()

    def _poll(self, sid):
        url = f"{self.base}/socket.io/?EIO=4&transport=polling&sid={sid}"
        req = urllib.request.Request(url, headers={"User-Agent": "rg2-dashboard"})
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.read().decode("utf-8", "replace")

    def _session(self):
        sid = self._open()
        self._post(sid, "40/main,")
        self._poll(sid)                 # drain the connect batch (labels, etc.)
        self._post(sid, '42/main,["page_change",{"page":"live-messages"}]')
        with self._lock:
            self.connected = True
        while True:
            for pkt in self._poll(sid).split("\x1e"):
                if not pkt:
                    continue
                if pkt[0] == "2":                        # engine ping -> pong
                    self._post(sid, "3")
                elif pkt.startswith("42/main,"):
                    try:
                        ev = json.loads(pkt[len("42/main,"):])
                    except Exception:  # noqa: BLE001
                        continue
                    if ev and ev[0] == "acars_msg":
                        self._ingest(ev[1] if len(ev) > 1 else {})
                elif pkt.startswith(("41/main", "44/main")):
                    return               # namespace closed/errored -> reconnect

    def _ingest(self, data):
        m = data.get("msghtml") if isinstance(data, dict) else None
        if not isinstance(m, dict):
            m = data if isinstance(data, dict) else {}
        row = _norm_acars(m)
        with self._lock:
            self.recent.appendleft(row)
            self.times.append(time.time())
            self.total += 1

    def run(self):
        backoff = 3
        while True:
            try:
                self._session()
                backoff = 3
            except Exception:  # noqa: BLE001 — any error -> back off + reconnect
                with self._lock:
                    self.connected = False
                time.sleep(backoff)
                backoff = min(30, backoff * 2)

    def snapshot(self):
        now = time.time()
        with self._lock:
            recent = list(self.recent)
            rate = sum(1 for t in self.times if now - t <= 60)
            return {"recent": recent, "rate_min": rate,
                    "total": self.total, "connected": self.connected}


ACARS = AcarsFeed(ACARS_BASE)


def _nice_range(mx):
    """Round a max plane range up to a tidy outer radar ring (nautical miles)."""
    for step in (10, 20, 30, 40, 60, 80, 100, 150, 200, 300):
        if mx <= step:
            return step
    return 400


# ---- Per-domain pollers ---------------------------------------------------
# Each returns a tile dict: {state, headline, detail, open_url, ...extras}.
# state in {"ok","warn","down","unknown"}.

def poll_radio():
    data, err = _get_json(f"{RADIO_BASE}/api/stack-state")
    tile = {"title": "Radio", "icon": "\U0001F4FB", "open_url": OPEN_RADIO,
            "audio_url": FM_AUDIO_URL}
    if data is None:
        tile.update(state="down", headline="Offline", detail=err or "unreachable")
        return tile
    # The Radio domain is the dx-R2 FM job (+ HF+ AM). The discone's NOAA/P25/ATC
    # streams belong to the Scanner tile, so filter to fm/am bands here.
    streams = data.get("streams") or []
    rs = [s for s in streams if s.get("band") in ("fm", "am")]
    fm = next((s for s in rs if s.get("band") == "fm"), None)
    cur = (fm if (fm and fm.get("live"))
           else next((s for s in rs if s.get("live")), fm or (rs[0] if rs else None)))
    if not cur:
        tile.update(state=("ok" if data.get("icecast_ok") else "warn"),
                    headline="Online", detail="no active radio stream")
        return tile
    band = str(cur.get("band", "")).upper()
    freq = cur.get("freq")
    headline = f"{band} {freq}".strip() if freq else (band or "Radio")
    title, listeners = cur.get("title"), cur.get("listeners")
    detail = f"♪ {title}" if title else "live"
    if listeners is not None:
        detail += f"  ·  {listeners} listening"
    mount = cur.get("mount")
    tile.update(state=("ok" if cur.get("live") else "warn"),
                headline=headline, detail=detail,
                audio_url=(ICECAST_PUBLIC + mount if mount else FM_AUDIO_URL))
    return tile


# The scanner is the discone / Airspy-R2 — a SINGLE tuner coordinated by the
# r2-mode coordinator on .83. NOAA Weather Radio is the 24/7 default; P25 (MOSWIN
# trunk) and ATC airband preempt it on demand. Order = how they show as mode pills.
SCANNER_MODES = [
    {"key": "noaa", "chip": "NOAA", "name": "NOAA Weather Radio",
     "desc": "162.550 MHz · 24/7 default", "mount": "/wx.mp3"},
    {"key": "p25", "chip": "P25", "name": "P25 trunk",
     "desc": "MOSWIN trunk · scanning", "mount": "/ems.mp3"},
    {"key": "atc", "chip": "ATC", "name": "ATC airband",
     "desc": "aviation AM · on demand", "mount": "/scanner-atc.mp3"},
    # Datalink modes have no audio mount — frames go to the ACARS Hub
    # (acars.rg2.io) which relays upstream to airframes.io.
    {"key": "acars", "chip": "ACARS", "name": "ACARS datalink",
     "desc": "130–131 MHz · hub acars.rg2.io + airframes.io", "mount": None},
    {"key": "vdl2", "chip": "VDL2", "name": "VDL Mode 2 datalink",
     "desc": "136.6–137.0 MHz · hub acars.rg2.io + airframes.io", "mount": None},
]


def poll_scanner():
    state, _ = _get_json(f"{SCANNER_BASE}/api/status")
    r2, r2err = _get_json(f"{SCANNER_BASE}/api/r2/state")
    tile = {"title": "Scanner", "icon": "\U0001F4E1", "open_url": OPEN_SCANNER}
    if state is None and r2 is None:
        tile.update(state="down", headline="Offline", detail=r2err or "unreachable",
                    modes=[])
        return tile
    # monitor.service backs ATC, so map unit->atc when mode isn't explicit.
    mode = str(_first(r2 or {}, "mode", "role", "r2_role", default="noaa")).lower()
    active = next((m for m in SCANNER_MODES if m["key"] == mode), None)
    headline = active["name"] if active else (mode.upper() or "Scanner")
    detail = active["desc"] if active else "monitoring"
    # A live P25 call is the one "active/now" state worth flagging.
    current = _first(state or {}, "current", "call", "talkgroup")
    call = False
    if mode == "p25" and current:
        call = True
        if isinstance(current, dict):
            tg = _first(current, "tgid", "talkgroup", "tg", "name", "desc")
            detail = f"call active · TG {tg}" if tg else "call active"
        else:
            detail = f"call active · {current}"
    modes = [{"name": m["chip"], "active": m["key"] == mode,
              "default": m["key"] == "noaa"} for m in SCANNER_MODES]
    tile.update(state=("warn" if call else "ok"), headline=headline, detail=detail,
                modes=modes,
                audio_url=(ICECAST_PUBLIC + active["mount"]
                           if active and active.get("mount") else None))
    return tile


def poll_ais():
    """Maritime AIS — AIS-catcher on scanner-compute, fed by the dedicated
    indoor RTL v4 (sdr-indoor .90 rtl_tcp). 24/7, independent of the discone."""
    stat, err = _get_json(f"{AIS_BASE}/api/stat.json")
    ships, _ = _get_json(f"{AIS_BASE}/api/ships.json")
    tile = {"title": "Maritime AIS", "icon": "\U0001F6A2", "open_url": OPEN_AIS}
    if stat is None and ships is None:
        tile.update(state="down", headline="Offline", detail=err or "unreachable",
                    vessels=0)
        return tile
    # "In view" = actual mappable vessels AIS-catcher has heard recently. Its
    # stat.json vessel_count is NOT that — it counts everything still held in
    # memory (shore base stations, aids-to-navigation, positionless one-off
    # contacts), so it reads far higher (~14) than what's on the water (~1-3).
    # /api/ships.json is the real per-vessel list, each with a last_signal age.
    ship_list = (ships or {}).get("ships") if isinstance(ships, dict) else None
    ship_list = [s for s in (ship_list or []) if isinstance(s, dict)]
    in_view = sum(1 for s in ship_list
                  if s.get("last_signal") is not None
                  and s["last_signal"] <= AIS_INVIEW_SEC)
    tracked = int((stat or {}).get("vessel_count") or len(ship_list) or 0)
    tot = (stat or {}).get("total") or {}
    lm = (stat or {}).get("last_minute") or {}
    metrics = [{"label": "msg/min", "value": f"{int(lm.get('count') or 0)}"},
               {"label": "tracked", "value": f"{tracked}"}]
    dist = _num(tot.get("dist"))
    if dist:
        metrics.append({"label": "max range", "value": f"{dist:.1f} km"})
    lvl = _num(tot.get("level_max"))
    if lvl is not None:
        metrics.append({"label": "level", "value": f"{lvl:.0f} dB"})
    if (stat or {}).get("sharing"):
        metrics.append({"label": "aiscatcher.org", "value": "feeding"})
    headline = (f"{in_view} vessel{'s' if in_view != 1 else ''} in view"
                if in_view else "No vessels in view")
    tile.update(state="ok", headline=headline,
                detail="161.975/162.025 · RTL v4 (indoor) · Mississippi River",
                vessels=in_view, metrics=metrics)
    return tile


def poll_goes():
    data, err = _get_json(f"{GOES_BASE}/api/goes/latest")
    space, _ = _get_json(f"{GOES_BASE}/api/goes/space")
    tile = {"title": "Satellite", "icon": "\U0001F6F0️", "open_url": OPEN_GOES,
            "aim_url": OPEN_GOES_AIM}
    if not data:
        tile.update(state="down", headline="No imagery", detail=err or "archive empty")
        with _LOCK:
            _GOES_IMG["path"] = None
        return tile
    age = data.get("age_sec")
    sat = data.get("satellite", "GOES")
    sector = data.get("sector", "")
    if age is None:
        st = "unknown"
    elif age <= GOES_OK_AGE:
        st = "ok"
    elif age <= GOES_DOWN_AGE:
        st = "warn"
    else:
        st = "down"
    free = (space or {}).get("free_gb")
    detail = _ago(age)
    if free is not None:
        detail += f" · {free:.0f} GB free"
    # /api/goes/latest returns an ABSOLUTE public URL (GOES_PUBLIC_BASE); keep only
    # the path+query so the proxy can always fetch it via the internal GOES_BASE.
    img = data.get("image_url")
    img_path = None
    if img:
        sp = urlsplit(img)
        img_path = (sp.path + (f"?{sp.query}" if sp.query else "")) or img
    with _LOCK:
        _GOES_IMG["path"] = img_path
    tile.update(state=st, headline=f"{sat} · {sector}".strip(" ·"),
                detail=detail,
                image_url=("/api/proxy/goes-latest.png?ts=%d" % int(data.get("timestamp", 0))
                           if img else None))
    return tile


def poll_meteor():
    """Meteor-M2 LRPT tile: next passes (upcoming) + last decode (past).

    Backend is the radio app's /api/wxsat/* (the rack wxsat scheduler decodes off
    the GOES Pi's Nooelec). Reuses RADIO_BASE — no separate base needed.
    """
    tile = {"title": "Meteor", "icon": "☄️", "open_url": OPEN_METEOR,
            "upcoming": []}
    status, err = _get_json(f"{RADIO_BASE}/api/wxsat/status")
    if status is None:
        tile.update(state="down", headline="Offline", detail=err or "unreachable")
        with _LOCK:
            _METEOR_IMG["path"] = None
        return tile
    passes, _ = _get_json(f"{RADIO_BASE}/api/wxsat/passes")
    caps, _ = _get_json(f"{RADIO_BASE}/api/wxsat/captures")
    now = time.time()

    plist = passes.get("passes", []) if isinstance(passes, dict) else (passes or [])
    for p in plist[:3]:
        aos = p.get("aos_unix")
        tile["upcoming"].append({
            "sat": p.get("satellite", "METEOR-M2"),
            "elev": round(_num(p.get("max_elev")) or 0),
            "in_min": (max(0, round((aos - now) / 60)) if aos else None),
        })

    clist = caps.get("captures", []) if isinstance(caps, dict) else (caps or [])
    last_img = next((c for c in clist if c.get("image") or c.get("thumb")), None)
    if last_img:
        rel = last_img.get("thumb") or last_img.get("image")
        with _LOCK:
            _METEOR_IMG["path"] = f"/api/wxsat/image/{rel}"
        tile["image_url"] = "/api/proxy/meteor-latest.png?ts=%d" % int(last_img.get("created", 0))
    else:
        with _LOCK:
            _METEOR_IMG["path"] = None

    state_word = (status.get("state") or "idle").lower()
    # capturing/decoding = actively working (green); scheduled/idle = fine (green);
    # anything unexpected = warn.
    tile["state"] = "ok" if state_word in ("capturing", "decoding", "scheduled", "idle") else "warn"
    cap = status.get("capturing_pass") or {}
    nxt = status.get("next_pass") or (plist[0] if plist else {})
    # The tuner distinguishes recording from the post-LOS rack decode (its
    # "tuner" field flips capturing -> decoding); label them honestly.
    if cap and status.get("tuner") == "decoding":
        # Fetch decode progress only while actually decoding (extra call is cheap
        # and rare). decode_pct is populated by wxsat_live.py from SatDump.
        live, _ = _get_json(f"{RADIO_BASE}/api/wxsat/live")
        pct = live.get("decode_pct") if isinstance(live, dict) and live.get("live") else None
        suffix = f" · {round(pct)}%" if isinstance(pct, (int, float)) else ""
        tile["headline"] = f"Decoding {cap.get('satellite', 'METEOR-M2')}{suffix}"
    elif cap:
        tile["headline"] = f"Capturing {cap.get('satellite', 'METEOR-M2')}"
    elif nxt:
        mins = tile["upcoming"][0]["in_min"] if tile["upcoming"] else None
        when = f"in {mins}m" if mins is not None else ""
        tile["headline"] = f"{nxt.get('satellite', 'METEOR-M2')} {round(_num(nxt.get('max_elev')) or 0)}° {when}".strip()
    else:
        tile["headline"] = "No passes scheduled"
    n_img = sum(1 for c in clist if c.get("image"))
    tile["detail"] = f"{len(tile['upcoming'])} upcoming · {n_img} decoded"
    return tile


def _wx_condition(cur, alm):
    """Derive a sky/precip condition + emoji from Davis-station data (no cloud
    sensor, so it's a heuristic from rain rate, day/night, and sun strength)."""
    temp = _num(cur.get("outTemp_formatted") or cur.get("outTemp")) or 50
    rate = _num(cur.get("rainRate")) or 0
    if rate > 0:
        return ("Snow", "\U0001F328️") if temp <= 34 else ("Rain", "\U0001F327️")
    epoch = _num(cur.get("epoch")) or 0
    sunrise = _num(alm.get("sunrise_epoch"))
    sunset = _num(alm.get("sunset_epoch"))
    is_day = (sunrise and sunset and sunrise <= epoch <= sunset)
    if not is_day:
        return "Clear night", "\U0001F319"          # 🌙
    uv = _num(cur.get("uv")) or 0
    solar = _num(cur.get("solar_radiation")) or 0
    if uv >= 5 or solar >= 600:
        return "Sunny", "☀️"               # ☀️
    if uv >= 2 or solar >= 250:
        return "Partly cloudy", "⛅"             # ⛅
    return "Cloudy", "☁️"                  # ☁️


def poll_weather():
    wd, _ = _get_json(WEATHER_DATA_URL)
    alert, _ = _get_json(f"{WX_BASE}/api/alert")
    tile = {"title": "Weather", "icon": "\U0001F326️", "open_url": OPEN_WEATHER,
            "audio_url": WX_AUDIO_URL}

    # Active SAME/EAS alert (shown on the card + drives the top banner).
    active = (alert or {}).get("active")
    severe = False
    if active:
        tier = active.get("tier", "")
        severe = tier in ("extreme", "severe")
        tile["alert"] = {"event": active.get("event") or active.get("event_code")
                         or "Alert", "tier": tier, "areas": active.get("areas", [])}
    else:
        tile["alert"] = None

    cur = (wd or {}).get("current") or {}
    if cur:
        cond, icon = _wx_condition(cur, (wd or {}).get("almanac") or {})
        temp = _num(cur.get("outTemp_formatted") or cur.get("outTemp"))
        feels = _num(cur.get("appTemp"))
        hum = cur.get("outHumidity") or ""
        # Davis reports windcompass "N/A" when calm — show "calm" not "N/A 0 mph".
        wspd = _num(cur.get("windspeed"))
        wcomp = (cur.get("windcompass") or "").strip()
        if wspd == 0:
            wind = "calm"
        elif wcomp and wcomp.upper() != "N/A":
            wind = f"{wcomp} {cur.get('windspeed', '')}".strip()
        else:
            wind = (cur.get("windspeed") or "").strip()
        t = f"{round(temp)}°F" if temp is not None else "—"
        det = []
        if feels is not None and temp is not None and abs(feels - temp) >= 2:
            det.append(f"feels {round(feels)}°")
        if hum:
            det.append(f"{hum} RH")
        if wind:
            det.append(wind)
        # metric chips
        metrics = []
        dew = _num(cur.get("dewpoint"))
        if dew is not None:
            metrics.append({"label": "Dew", "value": f"{round(dew)}°"})
        baro = cur.get("barometer_formatted")
        if baro:
            tr = _num(cur.get("barometer_trend")) or 0
            arrow = "↑" if tr > 0.001 else ("↓" if tr < -0.001 else "→")
            metrics.append({"label": "Baro", "value": f"{baro} {arrow}"})
        uv = _num(cur.get("uv"))
        if uv is not None:
            metrics.append({"label": "UV", "value": f"{uv:g}"})
        rate = _num(cur.get("rainRate")) or 0
        if rate > 0:
            metrics.append({"label": "Rain", "value": cur.get("rainRate", "")})
        tile.update(state=("warn" if severe else "ok"), icon=icon,
                    headline=f"{t} · {cond}",
                    detail=" · ".join(det) or "current conditions",
                    metrics=metrics)
        return tile

    # No station data — fall back to up/down + alert state.
    site_up = _head_ok(f"{WEATHER_BASE}/")
    if active:
        tile.update(state=("warn" if severe else "ok"),
                    headline=f"⚠ {tile['alert']['event']}",
                    detail=f"{tile['alert']['tier']} alert active", metrics=[])
    elif site_up:
        tile.update(state="ok", headline="Station online",
                    detail="conditions unavailable", metrics=[])
    else:
        tile.update(state="down", headline="Offline", detail="unreachable", metrics=[])
    return tile


def poll_adsb():
    data, err = _get_json(f"{ADSB_BASE}/data/aircraft.json")
    tile = {"title": "ADS-B", "icon": "✈️", "open_url": OPEN_ADSB}
    ac = ACARS.snapshot()
    acars = {"recent": ac["recent"], "rate_min": ac["rate_min"],
             "connected": ac["connected"]}
    if data is None:
        tile.update(state="down", headline="Offline", detail=err or "unreachable",
                    count=0, scope={"range_nm": 0, "aircraft": []}, acars=acars)
        return tile
    craft = data.get("aircraft", []) or []
    count = len(craft)
    with_pos = sum(1 for a in craft if a.get("lat") is not None)
    # message rate from the delta between polls (messages is cumulative).
    now = data.get("now")
    msgs = data.get("messages")
    rate = None
    p = _ADSB_PREV
    if msgs is not None and now is not None and p["messages"] is not None \
            and p["now"] is not None and now > p["now"]:
        rate = (msgs - p["messages"]) / (now - p["now"])
    if msgs is not None and now is not None:
        p["messages"], p["now"] = msgs, now
    detail = f"{with_pos} with position"
    if rate is not None and rate >= 0:
        detail += f" · {rate:.0f} msg/s"

    # Radar scope: plot every plane by its range + bearing from the receiver
    # (readsb precomputes r_dst in nautical miles, r_dir in degrees from north).
    # Correlate with the ACARS feed by ICAO hex: the newest datalink message's
    # aircraft is the "primary" (highlighted) blip; any plane currently in the
    # intercept log gets a "talking" marker.
    talk_hexes = {r["hex"] for r in ac["recent"] if r.get("hex")}
    primary = next((r["hex"] for r in ac["recent"] if r.get("hex")), None)
    scope = []
    for a in craft:
        rd, br = a.get("r_dst"), a.get("r_dir")
        if rd is None or br is None:
            continue
        hx = str(a.get("hex") or "").strip().lower()
        scope.append({
            "hex": hx,
            "flight": str(a.get("flight") or "").strip(),
            "rng": round(float(rd), 1),
            "brg": round(float(br), 1),
            "trk": a.get("track"),
            "alt": a.get("alt_baro"),
            "hi": bool(primary and hx == primary),
            "talk": hx in talk_hexes,
        })
    scope.sort(key=lambda s: s["rng"])
    scope = scope[:80]
    range_nm = _nice_range(max((s["rng"] for s in scope), default=0))
    tile.update(state="ok", headline=f"{count} aircraft", detail=detail, count=count,
                scope={"range_nm": range_nm, "aircraft": scope}, acars=acars)
    return tile


def poll_distribution():
    data, err = _get_json(f"{ICECAST_BASE}/status-json.xsl")
    tile = {"title": "Distribution", "icon": "\U0001F50A", "open_url": OPEN_ICECAST}
    if data is None:
        tile.update(state="down", headline="Offline", detail=err or "unreachable",
                    mounts=[])
        return tile
    src = ((data.get("icestats") or {}).get("source")) or []
    if isinstance(src, dict):
        src = [src]
    mounts = []
    total = 0
    for s in src:
        url = s.get("listenurl", "")
        name = "/" + url.rsplit("/", 1)[-1] if url else (s.get("server_name") or "?")
        listeners = int(s.get("listeners", 0) or 0)
        total += listeners
        mounts.append({"name": name, "listeners": listeners,
                       "title": s.get("title") or s.get("server_description") or ""})
    mounts.sort(key=lambda m: m["name"])
    tile.update(state=("ok" if mounts else "warn"),
                headline=f"{len(mounts)} mounts · {total} listeners",
                detail=", ".join(m["name"] for m in mounts[:4]) or "no live mounts",
                mounts=mounts)
    return tile


def poll_comics():
    data, err = _get_json(f"{COMICS_BASE}/api/state")
    tile = {"title": "Comics", "icon": "\U0001F5BC️", "open_url": OPEN_COMICS}
    if data is None:
        tile.update(state="down", headline="Offline", detail=err or "unreachable")
        with _LOCK:
            _COMICS_CUR["id"] = None
        return tile
    srcs = data.get("sources", []) or []
    enabled = [s for s in srcs if s.get("enabled")]
    ready = [s for s in enabled if (s.get("status") or {}).get("has_frame")]
    errored = [s for s in enabled if not (s.get("status") or {}).get("ok")]
    cur = data.get("current")
    cur_name = next((s.get("name") for s in srcs if s.get("id") == cur), cur)
    # A ready enabled source means the panel has something to show → ok; some
    # enabled but none ready yet → warn; nothing enabled → warn.
    if enabled and ready:
        st = "warn" if errored else "ok"
    else:
        st = "warn"
    detail = f"{len(ready)}/{len(enabled)} sources ready"
    if errored:
        detail += f" · {len(errored)} erroring (last good shown)"
    with _LOCK:
        _COMICS_CUR["id"] = cur if cur else None
    tile.update(state=st, headline=(f"Showing: {cur_name}" if cur_name else "No comic ready"),
                detail=detail,
                image_url=("/api/proxy/comics-current.png?ts=%d" % int(time.time() // 60)
                           if cur else None))
    return tile


def _dur(sec):
    sec = int(sec)
    if sec < 90:
        return f"{sec}s"
    if sec < 5400:
        return f"{sec // 60}m"
    if sec < 172800:
        return f"{sec // 3600}h"
    return f"{sec // 86400}d"


# First-seen-unhealthy timestamps per fleet row, so a red row can say how long
# it has been dark. In-memory only: survives poll cycles, resets with the
# service (the ntfy escalation trail carries the long-term record).
_FLEET_SINCE = {}


def build_fleet(domains, now=None):
    """Per-receiver hardware health, derived from the domain tiles already
    polled this cycle — zero extra HTTP. Born from the NWR001 wedges (16 days
    Aug 4-20, then 5 more Aug 20-25): a dead dongle must be a red row staring
    from the top of the page, not a detail inside one domain tile. DAVIS1 /
    ISM433 (sdr-fleet) and the HF+ (on-demand AM) have no always-on HTTP
    signal and are deliberately absent."""
    now = int(time.time() if now is None else now)
    d = {k: (domains.get(k) or {}) for k in
         ("distribution", "radio", "scanner", "ais", "meteor", "satellite", "adsb")}
    dist_ok = d["distribution"].get("state") not in (None, "down", "unknown")
    mounts = {m.get("name") for m in d["distribution"].get("mounts") or []}
    rows = []

    def row(name, role, state, detail):
        rows.append({"name": name, "role": role, "state": state, "detail": detail})

    def mount_row(name, role, mount, tile, ok_detail):
        # A served chain's one honest liveness signal is its Icecast mount
        # (the wx-watch lesson: unit state lies, the mount doesn't).
        if tile.get("state") == "down":
            row(name, role, "down", tile.get("detail") or "backend unreachable")
        elif not dist_ok:
            row(name, role, "unknown", "icecast unreachable")
        elif mount in mounts:
            row(name, role, "ok", ok_detail)
        else:
            row(name, role, "down", f"{mount} off air — wedge? check ntfy sdr-critical")

    mount_row("NWR001", "NOAA whip · poolpi", "/wx.mp3", {},
              "162.550 → /wx.mp3")
    mount_row("dx-R2", "FM · attic Pi", "/fm.mp3", d["radio"],
              d["radio"].get("headline") or "FM live")

    sc = d["scanner"]
    if sc.get("state") == "down":
        row("Airspy R2", "discone · attic Pi", "down",
            sc.get("detail") or "scanner-api unreachable")
    else:
        active = next((m.get("name") for m in sc.get("modes") or [] if m.get("active")), None)
        row("Airspy R2", "discone · attic Pi", "ok",
            f"mode: {active}" if active else "idle")

    ais = d["ais"]
    if ais.get("state") == "down":
        row("AIS001", "AIS · attic Pi", "down", ais.get("detail") or "AIS-catcher unreachable")
    else:
        rate = next((m.get("value") for m in ais.get("metrics") or []
                     if m.get("label") == "msg/min"), None)
        if rate in ("0", 0):
            # AIS lore: decoder up + zero messages = stalled rtl_tcp handle.
            row("AIS001", "AIS · attic Pi", "warn", "0 msg/min — possible rtl_tcp stall")
        else:
            row("AIS001", "AIS · attic Pi", "ok",
                f"{rate} msg/min" if rate is not None else ais.get("headline") or "decoding")

    met = d["meteor"]
    row("SmarTee 74111838", "Meteor LRPT · poolpi",
        "down" if met.get("state") == "down" else "ok",
        met.get("headline") or ("wxsat unreachable" if met.get("state") == "down" else "scheduled"))

    goes = d["satellite"]
    row("GOES XTR", "GOES-19 HRIT · goes.srvr",
        goes.get("state") if goes.get("state") in ("ok", "warn", "down") else "unknown",
        goes.get("detail") or goes.get("headline") or "no imagery")

    adsb = d["adsb"]
    if adsb.get("state") == "down":
        row("RTL 1090+978", "ADS-B · p24", "down", adsb.get("detail") or "ultrafeeder unreachable")
    else:
        row("RTL 1090+978", "ADS-B · p24", "ok", adsb.get("headline") or "feeding")

    for r in rows:
        if r["state"] == "ok":
            _FLEET_SINCE.pop(r["name"], None)
        else:
            since = _FLEET_SINCE.setdefault(r["name"], now)
            if now - since >= 120:
                r["detail"] += f" · dark {_dur(now - since)}"

    bad = [r for r in rows if r["state"] != "ok"]
    healthy = len(rows) - len(bad)
    state = ("down" if any(r["state"] == "down" for r in rows)
             else "warn" if bad else "ok")
    return {"title": "SDR Fleet", "icon": "\U0001F4E1", "open_url": OPEN_FLEET,
            "state": state,
            "headline": f"{healthy}/{len(rows)} receivers healthy",
            "detail": ("all receivers healthy" if not bad
                       else "needs attention: " + ", ".join(r["name"] for r in bad)),
            "rows": rows}


POLLERS = {
    "radio": poll_radio,
    "scanner": poll_scanner,
    "satellite": poll_goes,
    "meteor": poll_meteor,
    "weather": poll_weather,
    "adsb": poll_adsb,
    "ais": poll_ais,
    "comics": poll_comics,
    "distribution": poll_distribution,
}


def poll_once():
    domains = {}
    for key, fn in POLLERS.items():
        try:
            domains[key] = fn()
        except Exception as e:  # noqa: BLE001 — never let one tile break the snapshot
            domains[key] = {"title": key.title(), "state": "unknown",
                            "headline": "Error", "detail": str(e)}
    try:
        domains["fleet"] = build_fleet(domains)
    except Exception as e:  # noqa: BLE001
        domains["fleet"] = {"title": "SDR Fleet", "state": "unknown",
                            "headline": "Error", "detail": str(e)}
    with _LOCK:
        SNAPSHOT["domains"] = domains
        SNAPSHOT["updated"] = int(time.time())


def poller_loop():
    while True:
        poll_once()
        time.sleep(POLL_INTERVAL)


# ---- HTTP handler ---------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE.replace("__TITLE__", SITE_TITLE).encode(),
                       "text/html; charset=utf-8")
        elif path == "/api/dashboard":
            with _LOCK:
                self._json(200, dict(SNAPSHOT))
        elif path == "/api/proxy/goes-latest.png":
            self._proxy_goes()
        elif path == "/api/proxy/comics-current.png":
            self._proxy_comics()
        elif path == "/api/proxy/meteor-latest.png":
            self._proxy_meteor()
        elif path == "/healthz":
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    def _proxy_goes(self):
        with _LOCK:
            path = _GOES_IMG["path"]
        if not path:
            self._json(404, {"error": "no image"})
            return
        # path is a normalized path+query; always fetch via the internal GOES base
        # (no open redirect — we never honor a caller-supplied host).
        if not path.startswith("/"):
            self._json(400, {"error": "bad path"})
            return
        url = GOES_BASE + path
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "rg2-dashboard"})
            with urllib.request.urlopen(req, timeout=TIMEOUT + 2) as r:
                ctype = r.headers.get("Content-Type", "image/png")
                self._send(200, r.read(), ctype,
                           extra={"Cache-Control": "public, max-age=60"})
        except Exception as e:  # noqa: BLE001
            self._json(502, {"error": str(e)})

    def _proxy_comics(self):
        # Serve the panel's current comic as a same-origin thumbnail (the tile is
        # HTTPS, comics-display is plain HTTP). /current.png doesn't advance the
        # rotation, so polling this never steals a comic from the device.
        with _LOCK:
            cur = _COMICS_CUR["id"]
        if not cur:
            self._json(404, {"error": "no comic"})
            return
        try:
            req = urllib.request.Request(COMICS_BASE.rstrip("/") + "/current.png",
                                         headers={"User-Agent": "rg2-dashboard"})
            with urllib.request.urlopen(req, timeout=TIMEOUT + 2) as r:
                ctype = r.headers.get("Content-Type", "image/png")
                self._send(200, r.read(), ctype,
                           extra={"Cache-Control": "public, max-age=60"})
        except Exception as e:  # noqa: BLE001
            self._json(502, {"error": str(e)})

    def _proxy_meteor(self):
        with _LOCK:
            path = _METEOR_IMG["path"]
        if not path:
            self._json(404, {"error": "no image"})
            return
        # path is a fixed /api/wxsat/image/<rel> route; fetch via the internal
        # RADIO_BASE only (never a caller-supplied host).
        if not path.startswith("/"):
            self._json(400, {"error": "bad path"})
            return
        url = RADIO_BASE + path
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "rg2-dashboard"})
            with urllib.request.urlopen(req, timeout=TIMEOUT + 2) as r:
                ctype = r.headers.get("Content-Type", "image/png")
                self._send(200, r.read(), ctype,
                           extra={"Cache-Control": "public, max-age=60"})
        except Exception as e:  # noqa: BLE001
            self._json(502, {"error": str(e)})


# ---- Page (Material Design 3, dark). Vanilla CSS + JS, no build step. ------
PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>__TITLE__</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Roboto:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root{
  /* MD3 dark scheme, tuned to the platform's existing palette (accent #4ea1ff). */
  --bg:#0a0e16; --surface:#0e1622; --sc:#131b28; --sc-high:#1a2433; --sc-hi2:#202c3e;
  --outline:#26344a; --outline-v:#1c2839;
  --on:#e6edf5; --on-v:#9babc4; --dim:#7b8aaa;
  --primary:#7fc0ff; --on-primary:#06223c; --p-container:#1b3a5c; --on-p-container:#cfe6ff;
  --green:#5ce08a; --red:#ff6a6a; --amber:#ffc04a; --grey:#5d6b82;
  --r-card:20px; --r-pill:999px; --r-chip:10px;
  --shadow:0 1px 2px rgba(0,0,0,.5),0 2px 8px rgba(0,0,0,.35);
}
*{box-sizing:border-box}
html,body{margin:0}
body{
  background:radial-gradient(1200px 600px at 50% -200px,#15263e 0%,var(--bg) 55%) fixed;
  color:var(--on);
  font:400 15px/1.5 "Roboto",system-ui,-apple-system,"Segoe UI",sans-serif;
  min-height:100vh;-webkit-font-smoothing:antialiased;
}
/* Top app bar */
.appbar{
  position:sticky;top:0;z-index:20;
  display:flex;align-items:center;gap:14px;
  padding:16px clamp(16px,4vw,40px);
  background:rgba(10,14,22,.78);backdrop-filter:blur(14px);
  border-bottom:1px solid var(--outline-v);
}
.appbar .logo{
  width:42px;height:42px;border-radius:13px;flex:0 0 auto;
  display:grid;place-items:center;font-size:22px;
  background:linear-gradient(135deg,var(--p-container),#0f2840);
  border:1px solid var(--outline);
}
.appbar h1{font-size:1.15rem;font-weight:700;margin:0;letter-spacing:.2px}
.appbar .sub{font-size:.8rem;color:var(--on-v);margin-top:1px}
.appbar .health{margin-left:auto;display:flex;align-items:center;gap:10px;
  font-size:.82rem;color:var(--on-v)}
.appbar .health .summary{display:flex;gap:6px}
.appbar .updated{font-variant-numeric:tabular-nums;font-size:.74rem;color:var(--dim)}
/* EAS banner */
.eas{margin:14px clamp(16px,4vw,40px) 0;padding:14px 18px;border-radius:16px;
  display:flex;align-items:center;gap:12px;font-weight:500;
  background:linear-gradient(135deg,#4a1414,#2a0d0d);
  border:1px solid #6a2222;color:#ffd9d9;box-shadow:var(--shadow)}
.eas .ico{font-size:1.4rem}
.eas.warn{background:linear-gradient(135deg,#4a3410,#2a1f08);border-color:#6a4f1f;color:#ffe9c2}
.eas[hidden]{display:none}
/* Grid */
.grid{
  display:grid;gap:18px;padding:18px clamp(16px,4vw,40px) 48px;
  grid-template-columns:repeat(auto-fill,minmax(320px,1fr));max-width:1500px;margin:0 auto;
}
.card{
  background:linear-gradient(180deg,var(--sc-high),var(--sc));
  border:1px solid var(--outline-v);border-radius:var(--r-card);
  padding:18px 18px 16px;box-shadow:var(--shadow);
  display:flex;flex-direction:column;gap:13px;position:relative;overflow:hidden;
  transition:border-color .2s,transform .2s,box-shadow .2s;
}
.card:hover{border-color:var(--outline);transform:translateY(-2px);
  box-shadow:0 4px 14px rgba(0,0,0,.5)}
.card .accent{position:absolute;inset:0 0 auto 0;height:3px;
  background:linear-gradient(90deg,var(--primary),transparent 70%);opacity:.5}
.chead{display:flex;align-items:center;gap:12px}
.chead .ic{width:44px;height:44px;flex:0 0 auto;border-radius:14px;display:grid;
  place-items:center;font-size:22px;background:var(--p-container);
  border:1px solid var(--outline)}
.chead .t{flex:1;min-width:0}
.chead .title{font-weight:700;font-size:1.02rem}
.chead .headline{font-size:.85rem;color:var(--on-v);margin-top:1px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dot{width:11px;height:11px;border-radius:50%;flex:0 0 auto;background:var(--grey);
  box-shadow:0 0 0 4px rgba(255,255,255,.03)}
.dot.ok{background:var(--green);box-shadow:0 0 10px var(--green)}
.dot.warn{background:var(--amber);box-shadow:0 0 10px var(--amber)}
.dot.down{background:var(--red);box-shadow:0 0 10px var(--red)}
.dot.unknown{background:var(--grey)}
.frows{display:flex;flex-direction:column;gap:7px}
.frow{display:flex;align-items:center;gap:8px;font-size:.84rem;min-width:0}
.frow .dot{width:9px;height:9px}
.frow b{white-space:nowrap}
.frow .ck{color:var(--on-v);font-size:.74rem;white-space:nowrap}
.frow .fd{margin-left:auto;color:var(--on-v);font-size:.78rem;text-align:right;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.detail{font-size:.88rem;color:var(--on);min-height:1.2em}
.detail .muted{color:var(--on-v)}
/* preview area */
.preview{display:flex;flex-direction:column;gap:10px}
.thumb{width:100%;aspect-ratio:16/10;object-fit:cover;border-radius:12px;
  background:#0a121d;border:1px solid var(--outline-v)}
.big{font-size:2.4rem;font-weight:700;line-height:1;letter-spacing:-1px}
.big .u{font-size:.95rem;font-weight:500;color:var(--on-v);margin-left:6px}
audio{width:100%;height:34px;border-radius:var(--r-pill);filter:saturate(.9)}
.chips{display:flex;flex-wrap:wrap;gap:7px}
.chip{display:inline-flex;align-items:center;gap:6px;padding:5px 10px;
  border-radius:var(--r-chip);background:var(--sc-hi2);border:1px solid var(--outline-v);
  font-size:.78rem;color:var(--on-v);font-variant-numeric:tabular-nums}
.chip b{color:var(--on);font-weight:600}
.chip .ld{width:7px;height:7px;border-radius:50%;background:var(--green)}
.chip.idle .ld{background:var(--grey)}
/* scanner mode pills */
.chip.mode{padding:6px 11px}
.chip.mode.active{background:var(--p-container);border-color:var(--primary);
  color:var(--on-p-container);font-weight:600;box-shadow:0 0 0 1px var(--primary) inset}
.chip .def{font-size:.62rem;text-transform:uppercase;letter-spacing:.5px;
  color:var(--dim);margin-left:5px}
.chip.mode.active .def{color:var(--primary)}
.chip .ck{color:var(--on-v)}
/* weather */
.wxalert{padding:8px 12px;border-radius:10px;font-size:.82rem;
  background:linear-gradient(135deg,#4a3410,#2a1f08);border:1px solid #6a4f1f;color:#ffe9c2}
.wxalert.sev{background:linear-gradient(135deg,#4a1414,#2a0d0d);
  border-color:#6a2222;color:#ffd9d9}
.nwr{font-size:.72rem;color:var(--on-v);font-weight:600;letter-spacing:.3px;margin-top:2px}
/* open button (MD3 filled-tonal) */
.foot{margin-top:auto;display:flex;align-items:center;gap:10px;padding-top:4px}
.open{margin-left:auto;display:inline-flex;align-items:center;gap:7px;
  text-decoration:none;font-weight:600;font-size:.85rem;
  padding:9px 16px;border-radius:var(--r-pill);
  background:var(--p-container);color:var(--on-p-container);
  border:1px solid var(--outline);transition:background .15s,transform .1s}
.open:hover{background:var(--sc-hi2)}
.open:active{transform:scale(.97)}
.acts{margin-left:auto;display:flex;align-items:center;gap:8px}
.acts .open{margin-left:0}
.open.alt{background:transparent;color:var(--on-v);border-color:var(--outline)}
.open.alt:hover{background:var(--sc-hi2);color:var(--on)}
.open .ar{font-size:1.05rem;line-height:1}
.state-label{font-size:.72rem;text-transform:uppercase;letter-spacing:.6px;
  color:var(--on-v);font-weight:600}
footer{text-align:center;color:var(--dim);font-size:.76rem;padding:0 0 40px}
/* ===== ADS-B featured radar panel ===== */
.card.feature{grid-column:span 2}
@media(max-width:900px){.card.feature{grid-column:span 1}}
.adsb-body{display:grid;grid-template-columns:300px 1fr;gap:20px;align-items:start;margin-top:2px}
@media(max-width:680px){.adsb-body{grid-template-columns:1fr}}
.scope-wrap{position:relative;width:100%;max-width:300px;aspect-ratio:1;margin:0 auto}
canvas.radar{display:block;width:100%;height:100%;border-radius:50%;
  background:radial-gradient(circle at 50% 45%,#0a1a12 0%,#061109 62%,#03080600 100%);
  box-shadow:inset 0 0 46px rgba(0,0,0,.7),0 0 0 1px var(--outline-v),
    0 0 30px rgba(60,240,150,.07)}
.scope-rng,.scope-meta{position:absolute;font:600 .62rem/1 ui-monospace,Menlo,Consolas,monospace;
  letter-spacing:.6px;pointer-events:none;color:rgba(120,235,175,.7);
  text-shadow:0 0 7px rgba(60,240,150,.45)}
.scope-rng{right:10px;top:8px}
.scope-meta{left:10px;bottom:8px}
.aclog-col{min-width:0;display:flex;flex-direction:column}
.aclog-h{display:flex;align-items:center;gap:8px;margin-bottom:8px;
  font:700 .66rem/1 ui-monospace,Menlo,Consolas,monospace;letter-spacing:1.6px;
  text-transform:uppercase;color:var(--on-v)}
.aclog-h .live{margin-left:auto;display:inline-flex;align-items:center;gap:6px;
  font-size:.62rem;letter-spacing:.4px;color:var(--dim);text-transform:none}
.aclog-h .live b{color:var(--green);font-size:.7rem;text-shadow:0 0 8px var(--green)}
.aclog{list-style:none;margin:0;padding:0;max-height:290px;overflow-y:auto;
  font:400 .74rem/1.3 ui-monospace,Menlo,Consolas,monospace;scrollbar-width:thin;
  scrollbar-color:var(--outline) transparent}
.aclog::-webkit-scrollbar{width:8px}
.aclog::-webkit-scrollbar-thumb{background:var(--outline);border-radius:8px}
.aclog li{display:grid;grid-template-columns:auto auto 1fr;gap:9px;align-items:baseline;
  padding:5px 9px;border-left:2px solid transparent;border-radius:0 7px 7px 0;
  border-bottom:1px solid rgba(255,255,255,.035);cursor:default}
.aclog li .ts{color:var(--dim);font-variant-numeric:tabular-nums;font-size:.68rem}
.aclog li .ty{align-self:center;font-size:.58rem;font-weight:700;letter-spacing:.4px;
  padding:2px 5px;border-radius:5px}
.aclog li .ty.vdl2{background:rgba(80,192,255,.15);color:#8fd0ff}
.aclog li .ty.acars{background:rgba(92,224,138,.15);color:#7fe6a6}
.aclog li .ty.hfdl{background:rgba(255,192,74,.15);color:#ffce7a}
.aclog li .body{min-width:0}
.aclog li .fl{color:var(--on);font-weight:700}
.aclog li .tail{color:var(--on-v);font-weight:400}
.aclog li .lbl{color:var(--dim)}
.aclog li .txt{color:var(--on-v);opacity:.82;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;margin-top:1px}
.aclog li.tracked{border-left-color:var(--primary);
  background:linear-gradient(90deg,rgba(127,192,255,.09),transparent 62%)}
.aclog li.hl{background:linear-gradient(90deg,rgba(127,192,255,.2),transparent 62%)}
.aclog li.new{animation:acin .5s ease}
@keyframes acin{from{opacity:0;transform:translateX(-7px)}to{opacity:1}}
.aclog .empty{color:var(--dim);padding:16px 9px;font-style:italic;
  border-bottom:none;display:block}
@media(prefers-reduced-motion:reduce){.aclog li.new{animation:none}}
@media(max-width:560px){.appbar .sub{display:none}.big{font-size:2rem}}
</style></head>
<body>
<header class="appbar">
  <div class="logo">📡</div>
  <div>
    <h1>__TITLE__</h1>
    <div class="sub">SDR homelab — acquisition, DSP &amp; distribution</div>
  </div>
  <div class="health">
    <div class="summary" id="summary"></div>
    <div class="updated" id="updated">connecting…</div>
  </div>
</header>
<div class="eas" id="eas" hidden><span class="ico">⚠️</span><span id="eastxt"></span></div>
<main class="grid" id="grid"></main>
<footer>Polling every <span id="ivl"></span>s · <a href="#" onclick="location.reload();return false" style="color:var(--primary)">refresh</a></footer>
<script>
"use strict";
var $=function(id){return document.getElementById(id)};
var STATES={ok:"online",warn:"active",down:"offline",unknown:"—"};
var ORDER=["fleet","radio","scanner","satellite","meteor","weather","adsb","ais","comics","distribution"];

function esc(s){return String(s==null?"":s).replace(/[&<>"]/g,function(c){
  return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]})}

function preview(key,d){
  if(key==="fleet"&&d.rows&&d.rows.length)
    return '<div class="preview"><div class="frows">'+d.rows.map(function(r){
      return '<div class="frow"><span class="dot '+esc(r.state||"unknown")+'"></span>'+
        '<b>'+esc(r.name)+'</b><span class="ck">'+esc(r.role||"")+'</span>'+
        '<span class="fd">'+esc(r.detail||"")+'</span></div>'}).join("")+
      '</div></div>';
  if(key==="radio"&&d.audio_url&&d.state!=="down")
    return '<div class="preview"><audio controls preload="none" src="'+esc(d.audio_url)+'"></audio></div>';
  if(key==="satellite"&&d.image_url)
    return '<div class="preview"><img class="thumb" alt="latest GOES image" src="'+esc(d.image_url)+'" onerror="this.style.display=\'none\'"></div>';
  if(key==="comics"&&d.image_url)
    return '<div class="preview"><img class="thumb" alt="current comic" src="'+esc(d.image_url)+'" onerror="this.style.display=\'none\'"></div>';
  if(key==="meteor"){
    var mp="";
    if(d.image_url)
      mp+='<img class="thumb" alt="latest Meteor decode" src="'+esc(d.image_url)+'" onerror="this.style.display=\'none\'">';
    if(d.upcoming&&d.upcoming.length)
      mp+='<div class="chips">'+d.upcoming.map(function(u){
        return '<span class="chip"><span class="ld"></span>'+esc(u.sat)+
          ' <b>'+(u.elev||0)+'°</b>'+(u.in_min!=null?' <span class="ck">in '+u.in_min+'m</span>':'')+
          '</span>'}).join("");
    return mp?'<div class="preview">'+mp+'</div>':"";
  }
  if(key==="scanner"&&d.modes&&d.modes.length){
    var pills=d.modes.map(function(m){
      return '<span class="chip mode'+(m.active?" active":"")+'">'+esc(m.name)+
        (m.default?'<span class="def">default</span>':'')+'</span>'}).join("");
    var au=d.audio_url?'<audio controls preload="none" src="'+esc(d.audio_url)+'"></audio>':'';
    return '<div class="preview"><div class="chips">'+pills+'</div>'+au+'</div>';
  }
  if(key==="ais"){
    var ap='<div class="big">'+(d.vessels||0)+'<span class="u">vessels in view</span></div>';
    if(d.metrics&&d.metrics.length)
      ap+='<div class="chips">'+d.metrics.map(function(m){
        return '<span class="chip"><span class="ck">'+esc(m.label)+'</span> <b>'+
          esc(m.value)+'</b></span>'}).join("")+'</div>';
    return '<div class="preview">'+ap+'</div>';
  }
  if(key==="distribution"&&d.mounts&&d.mounts.length){
    var c=d.mounts.map(function(m){
      return '<span class="chip '+(m.listeners>0?"":"idle")+'"><span class="ld"></span>'+
        esc(m.name)+' <b>'+m.listeners+'</b></span>'}).join("");
    return '<div class="preview"><div class="chips">'+c+'</div></div>';
  }
  if(key==="weather"){
    var parts="";
    if(d.alert){
      var sev=(d.alert.tier==="extreme"||d.alert.tier==="severe");
      parts+='<div class="wxalert'+(sev?" sev":"")+'">⚠️ <b>'+esc(d.alert.event)+
        '</b> · '+esc(d.alert.tier)+(d.alert.areas&&d.alert.areas.length?
        ' ('+esc(d.alert.areas.join(", "))+')':'')+'</div>';
    }
    if(d.metrics&&d.metrics.length)
      parts+='<div class="chips">'+d.metrics.map(function(m){
        return '<span class="chip"><span class="ck">'+esc(m.label)+'</span> <b>'+
          esc(m.value)+'</b></span>'}).join("")+'</div>';
    if(d.audio_url)
      parts+='<div class="nwr">📻 NOAA Weather Radio · 162.550</div>'+
        '<audio controls preload="none" src="'+esc(d.audio_url)+'"></audio>';
    return parts?'<div class="preview">'+parts+'</div>':"";
  }
  return "";
}

function foot(d){
  var st=d.state||"unknown";
  return '<div class="foot"><span class="state-label">'+STATES[st]+'</span>'+
    '<div class="acts">'+
      (d.aim_url?'<a class="open alt" href="'+esc(d.aim_url)+'" target="_blank" rel="noopener" title="Dish aiming + signal peaking">Aim</a>':'')+
      '<a class="open" href="'+esc(d.open_url||"#")+'" target="_blank" rel="noopener">Open <span class="ar">→</span></a>'+
    '</div></div>';
}

function chead(d,key){
  var st=d.state||"unknown";
  return '<div class="chead"><div class="ic">'+esc(d.icon||"")+'</div>'+
    '<div class="t"><div class="title">'+esc(d.title||key)+'</div>'+
      '<div class="headline">'+esc(d.headline||"")+'</div></div>'+
    '<div class="dot '+st+'" title="'+STATES[st]+'"></div></div>';
}

function cardShell(key,d){
  return '<div class="accent"></div>'+chead(d,key)+
    '<div class="detail">'+esc(d.detail||"")+'</div>'+preview(key,d)+foot(d);
}

/* ===== ADS-B radar scope (persistent canvas, phosphor PPI) ================= */
var RADAR=(function(){
  var cv=null,ctx=null,W=300,data={range_nm:0,aircraft:[]},ang=0,hover=null,
      last=0,reduce=false;
  var D2R=Math.PI/180;
  function attach(canvas){cv=canvas;ctx=cv.getContext("2d");
    reduce=matchMedia("(prefers-reduced-motion:reduce)").matches;
    size();requestAnimationFrame(loop);addEventListener("resize",size)}
  function size(){if(!cv)return;var w=cv.getBoundingClientRect().width||300;
    var dpr=window.devicePixelRatio||1;W=w;cv.width=w*dpr;cv.height=w*dpr;
    ctx.setTransform(dpr,0,0,dpr,0,0)}
  function set(sc){data=sc||{range_nm:0,aircraft:[]}}
  function setHover(h){hover=h}
  function hexes(){return (data.aircraft||[]).map(function(a){return a.hex})}
  function pos(rng,brg,c,R){var rr=R*Math.min(1,rng/(data.range_nm||1));
    var a=(brg-90)*D2R;return {x:c+Math.cos(a)*rr,y:c+Math.sin(a)*rr,a:a}}
  function loop(t){
    if(!cv){return}
    var bw=cv.getBoundingClientRect().width;if(bw&&Math.abs(bw-W)>1)size();
    var dt=t-last;last=t;if(!reduce)ang=(ang+(dt||16)*0.0013)%(Math.PI*2);
    var w=W,c=w/2,R=w*0.455,i,PH="70,210,150";
    ctx.clearRect(0,0,w,w);
    // range rings + crosshairs
    ctx.lineWidth=1;
    for(i=1;i<=3;i++){ctx.beginPath();ctx.arc(c,c,R*i/3,0,6.2832);
      ctx.strokeStyle="rgba("+PH+","+(i===3?.3:.14)+")";ctx.stroke()}
    ctx.strokeStyle="rgba("+PH+",.1)";ctx.beginPath();
    ctx.moveTo(c,c-R);ctx.lineTo(c,c+R);ctx.moveTo(c-R,c);ctx.lineTo(c+R,c);ctx.stroke();
    // sweep (trailing wedge + leading edge)
    if(!reduce){
      var trail=Math.PI*0.5,steps=26;
      for(i=0;i<steps;i++){var a0=ang-trail*(i/steps),a1=ang-trail*((i+1)/steps);
        ctx.beginPath();ctx.moveTo(c,c);ctx.arc(c,c,R,a1,a0);ctx.closePath();
        ctx.fillStyle="rgba(90,240,165,"+(0.14*(1-i/steps))+")";ctx.fill()}
      ctx.strokeStyle="rgba(150,255,200,.7)";ctx.lineWidth=1.4;ctx.beginPath();
      ctx.moveTo(c,c);ctx.lineTo(c+Math.cos(ang)*R,c+Math.sin(ang)*R);ctx.stroke();
    }
    // blips
    (data.aircraft||[]).forEach(function(a){
      if(a.rng==null||a.brg==null)return;
      var p=pos(a.rng,a.brg,c,R);
      var diff=(ang-p.a);diff=((diff%6.2832)+6.2832)%6.2832;
      var glow=reduce?.85:Math.min(1,Math.max(.3,1-diff/(Math.PI*0.9)));
      var hi=a.hi||a.hex===hover,talk=a.talk;
      var col=hi?"255,200,90":(talk?"130,210,255":"90,240,165");
      if(hi){var pr=6+(reduce?0:2.5*Math.abs(Math.sin(t*0.005)));
        ctx.beginPath();ctx.arc(p.x,p.y,pr,0,6.2832);
        ctx.strokeStyle="rgba(255,200,90,.55)";ctx.lineWidth=1.2;ctx.stroke()}
      if(a.trk!=null){var ta=(a.trk-90)*D2R;ctx.beginPath();ctx.moveTo(p.x,p.y);
        ctx.lineTo(p.x+Math.cos(ta)*11,p.y+Math.sin(ta)*11);
        ctx.strokeStyle="rgba("+col+","+(0.25+0.5*glow)+")";ctx.lineWidth=1;ctx.stroke()}
      ctx.beginPath();ctx.arc(p.x,p.y,hi?3.6:2.5,0,6.2832);
      ctx.fillStyle="rgba("+col+","+(0.4+0.6*glow)+")";
      ctx.shadowColor="rgba("+col+",1)";ctx.shadowBlur=(hi?12:6)*glow;
      ctx.fill();ctx.shadowBlur=0;
      if(hi||a.hex===hover){ctx.font="700 9px ui-monospace,Menlo,monospace";
        ctx.fillStyle="rgba(255,225,160,.95)";
        ctx.fillText(a.flight||(a.hex||"").toUpperCase(),p.x+7,p.y-5)}
    });
    // receiver + N marker
    ctx.fillStyle="rgba("+PH+",.9)";ctx.beginPath();ctx.arc(c,c,1.6,0,6.2832);ctx.fill();
    ctx.font="700 8px ui-monospace,Menlo,monospace";ctx.fillStyle="rgba("+PH+",.6)";
    ctx.textAlign="center";ctx.fillText("N",c,c-R+9);ctx.textAlign="start";
    requestAnimationFrame(loop);
  }
  return {attach:attach,set:set,setHover:setHover,hexes:hexes};
})();

function adsbShell(d){
  return '<div class="accent"></div>'+chead(d,"adsb")+
    '<div class="detail">'+esc(d.detail||"")+'</div>'+
    '<div class="adsb-body">'+
      '<div class="scope-wrap"><canvas class="radar"></canvas>'+
        '<div class="scope-rng"></div><div class="scope-meta"></div></div>'+
      '<div class="aclog-col">'+
        '<div class="aclog-h">Datalink intercept<span class="live"></span></div>'+
        '<ol class="aclog"></ol></div>'+
    '</div>'+foot(d);
}

function fmtT(ep){if(!ep)return"--:--:--";var d=new Date(ep*1000),p=function(n){
  return(n<10?"0":"")+n};return p(d.getHours())+":"+p(d.getMinutes())+":"+p(d.getSeconds())}

var AC_SEEN={};
function renderAcLog(ol,recent){
  if(!recent||!recent.length){
    ol.innerHTML='<li class="empty">Listening on 130–131 &amp; 136–137 MHz — no intercepts yet…</li>';
    return;
  }
  var tracked={};RADAR.hexes().forEach(function(h){if(h)tracked[h]=1});
  var html="";
  recent.forEach(function(m,i){
    var ty=(m.type||"").toLowerCase(),tycls=ty==="vdl2"?"vdl2":(ty==="hfdl"?"hfdl":"acars");
    var trk=(m.hex&&tracked[m.hex])?" tracked":"";
    var isnew=m.uid&&!AC_SEEN[m.uid]&&i<8?" new":"";
    var fl=esc(m.flight||m.tail||((m.hex||"").toUpperCase())||"—");
    var tail=(m.tail&&m.flight&&m.tail!==m.flight)?'<span class="tail"> '+esc(m.tail)+'</span>':"";
    var lbl=m.label_type?'<span class="lbl"> · '+esc(m.label_type)+'</span>':
      (m.label?'<span class="lbl"> · '+esc(m.label)+'</span>':"");
    var txt=m.text?'<div class="txt">'+esc(m.text)+'</div>':"";
    html+='<li data-hex="'+esc(m.hex||"")+'" class="'+trk+isnew+'">'+
      '<span class="ts">'+fmtT(m.t)+'</span>'+
      '<span class="ty '+tycls+'">'+esc(m.type||"")+'</span>'+
      '<div class="body"><span class="fl">'+fl+'</span>'+tail+lbl+txt+'</div></li>';
  });
  ol.innerHTML=html;
  recent.forEach(function(m){if(m.uid)AC_SEEN[m.uid]=1});
  var ks=Object.keys(AC_SEEN);if(ks.length>600)ks.slice(0,ks.length-300)
    .forEach(function(k){delete AC_SEEN[k]});
}

function updateAdsb(el,d){
  if(!el.dataset.init){
    el.innerHTML=adsbShell(d);el.dataset.init="1";
    RADAR.attach(el.querySelector("canvas.radar"));
    var log=el.querySelector(".aclog");
    log.addEventListener("mouseover",function(e){
      var li=e.target.closest("li[data-hex]");
      el.querySelectorAll(".aclog li.hl").forEach(function(n){n.classList.remove("hl")});
      if(li&&li.getAttribute("data-hex")){li.classList.add("hl");
        RADAR.setHover(li.getAttribute("data-hex"))}else{RADAR.setHover(null)}});
    log.addEventListener("mouseleave",function(){RADAR.setHover(null);
      el.querySelectorAll(".aclog li.hl").forEach(function(n){n.classList.remove("hl")})});
  }
  var st=d.state||"unknown";
  var dot=el.querySelector(".dot");dot.className="dot "+st;dot.title=STATES[st];
  el.querySelector(".headline").textContent=d.headline||"";
  el.querySelector(".detail").textContent=d.detail||"";
  var sl=el.querySelector(".state-label");if(sl)sl.textContent=STATES[st];
  var sc=d.scope||{range_nm:0,aircraft:[]};RADAR.set(sc);
  el.querySelector(".scope-rng").textContent=sc.range_nm?sc.range_nm+" nm":"";
  el.querySelector(".scope-meta").textContent=(sc.aircraft?sc.aircraft.length:0)+" tracked";
  var ac=d.acars||{},live=el.querySelector(".live");
  live.innerHTML=ac.connected?
    '<b>●</b> '+(ac.rate_min!=null?ac.rate_min+"/min":"live"):
    '<span style="color:var(--dim)">○ link down</span>';
  renderAcLog(el.querySelector(".aclog"),ac.recent||[]);
}

var CARDS={};
function ensure(key){var el=CARDS[key];if(!el){el=document.createElement("article");
  el.className="card"+(key==="adsb"?" feature":"");el.id="card-"+key;CARDS[key]=el}return el}

function updateCard(key,d){var el=ensure(key);
  if(key==="adsb"){updateAdsb(el,d);return}
  // Rebuilding the tile replaces its <audio>, and a media element removed
  // from the document is paused (HTML spec) - so every 10 s poll used to kill
  // the Radio/Weather/Scanner players. Carry the live element across the
  // re-render: swapping it back in within the same task never pauses it.
  var old=el.querySelector("audio");
  el.innerHTML=cardShell(key,d);
  var nu=el.querySelector("audio");
  if(old&&nu&&old.getAttribute("src")===nu.getAttribute("src"))nu.parentNode.replaceChild(old,nu);
}

function render(s){
  var dom=s.domains||{};
  var w=dom.weather||{}, eas=$("eas");
  if(w.alert){eas.hidden=false;eas.className="eas "+(w.alert.tier==="extreme"||w.alert.tier==="severe"?"":"warn");
    $("eastxt").textContent=w.alert.event+" — "+(w.alert.tier||"")+" alert active"+
      (w.alert.areas&&w.alert.areas.length?" ("+w.alert.areas.join(", ")+")":"");}
  else{eas.hidden=true;}
  var grid=$("grid"),sum="";
  ORDER.forEach(function(k){if(!dom[k])return;
    var el=ensure(k);if(!el.parentNode)grid.appendChild(el);
    try{updateCard(k,dom[k])}catch(e){/* one bad tile must never blank the rest */}
    sum+='<span class="dot '+(dom[k].state||"unknown")+'" title="'+esc(dom[k].title)+'"></span>'});
  $("summary").innerHTML=sum;
  if(s.updated){var ago=Math.max(0,Math.round(Date.now()/1000-s.updated));
    $("updated").textContent="updated "+(ago<2?"just now":ago+"s ago");}
}

function poll(){fetch("/api/dashboard",{cache:"no-store"})
  .then(function(r){return r.json()}).then(render)
  .catch(function(){$("updated").textContent="reconnecting…"})}
$("ivl").textContent="10";
poll();setInterval(poll,10000);
</script>
</body></html>"""


def main():
    # ACARS Hub live feed runs continuously (socket.io); the ADS-B poller reads
    # its ring buffer each cycle. Start it before warming the snapshot.
    threading.Thread(target=ACARS.run, daemon=True, name="acars").start()
    poll_once()  # warm the snapshot before serving
    threading.Thread(target=poller_loop, daemon=True, name="poller").start()
    print(f"dashboard on :{PORT} title={SITE_TITLE!r} interval={POLL_INTERVAL}s",
          flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
