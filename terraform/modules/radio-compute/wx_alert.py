#!/usr/bin/env python3
"""wx_alert.py — NOAA Weather Radio page + SAME/EAS alert decoder (wx.rg2.io).

Serves a weather page (player for the continuous /wx.mp3 + a live alert banner)
and decodes SAME (Specific Area Message Encoding) alerts off the same audio:

    ffmpeg -i <wx.mp3> -f s16le -ar 22050 -ac 1 - | multimon-ng -a EAS -t raw -

On a decoded SAME header it parses the event (TOR/SVR/FFW…), the FIPS areas and
the valid time, classifies it into a 3-tier severity (extreme/severe/advisory)
plus a category (warning/watch/statement/test), then RESPONDS: shows a
tier-colored banner, fires a configurable webhook (Home Assistant — the payload
carries `tier`/`category` so one automation can scale the house response by
severity), and logs it. Stdlib only.

On an active alert it also pulls the live warning text from api.weather.gov (best
effort, matched by SAME geocode) and links the county's NWS hazards page. A right
rail lists the tri-state counties with on/off toggles (Cape Girardeau locked on);
the active set is persisted to WX_FIPS_STATE and gates which alerts fire.

Env: WX_PORT (8090), WX_DECODE_URL (internal mount to decode),
     WX_PUBLIC_URL (public mount for the page player), HA_WEBHOOK_URL (optional),
     WX_FIPS_FILTER (comma-separated SAME allowlist — SEEDS the active county set
     on first run; thereafter the page toggles own it), WX_FIPS_STATE (persisted
     active-set path, default /var/lib/radio-compute/wx-fips.json).
"""
import collections
import datetime
import ipaddress
import json
import math
import os
import statistics
import struct
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("WX_PORT", "8090"))
DECODE_URL = os.environ.get("WX_DECODE_URL", "http://192.168.6.82:8000/wx.mp3")
PUBLIC_URL = os.environ.get("WX_PUBLIC_URL", "https://icecast.rg2.io/wx.mp3")
HA_WEBHOOK_URL = os.environ.get("HA_WEBHOOK_URL", "")
ALERT_LOG = os.environ.get("WX_ALERT_LOG", "/var/lib/radio-compute/wx-alerts.jsonl")
# ---- County allowlist ------------------------------------------------------
# The local NWR transmitter (KPAH, NWS Paducah) carries SAME for the whole
# tri-state region, so we alert ONLY for counties in the active set. Cape
# Girardeau (home) is locked on; the neighbours are toggled at runtime from the
# page and persisted to disk. Codes are compared on the trailing 5-digit FIPS
# (SSCCC) so a whole-county SAME code (P=0) and a partial one (P=1..9) both match.
FIPS_STATE = os.environ.get("WX_FIPS_STATE", "/var/lib/radio-compute/wx-fips.json")
ST_USPS = {"01": "AL", "05": "AR", "17": "IL", "18": "IN", "21": "KY",
           "29": "MO", "47": "TN"}                  # SAME state digits -> USPS

# fips: 6-digit SAME code. lat/lon = a point in the county for the NWS link.
COUNTIES = [
    {"fips": "029031", "name": "Cape Girardeau", "st": "MO", "lat": 37.30, "lon": -89.52, "locked": True},
    {"fips": "029017", "name": "Bollinger",      "st": "MO", "lat": 37.30, "lon": -89.97},
    {"fips": "029157", "name": "Perry",          "st": "MO", "lat": 37.72, "lon": -89.86},
    {"fips": "029201", "name": "Scott",          "st": "MO", "lat": 37.05, "lon": -89.57},
    {"fips": "017077", "name": "Alexander",      "st": "IL", "lat": 37.00, "lon": -89.18},
    {"fips": "017181", "name": "Union",          "st": "IL", "lat": 37.45, "lon": -89.24},
]
BY_FIPS5 = {c["fips"][-5:]: c for c in COUNTIES}
LOCKED = {c["fips"][-5:] for c in COUNTIES if c.get("locked")}
# Seed set used only when no state file exists yet: locked + the env allowlist.
_SEED = LOCKED | {c.strip()[-5:] for c in os.environ.get("WX_FIPS_FILTER", "").split(",") if c.strip()}


def load_active():
    """Active 5-digit FIPS set from disk (seeded on first run); locked always in."""
    try:
        with open(FIPS_STATE) as f:
            saved = {str(c)[-5:] for c in json.load(f)}
    except (OSError, ValueError):
        saved = set(_SEED)
    return saved | LOCKED


def save_active(active):
    try:
        os.makedirs(os.path.dirname(FIPS_STATE), exist_ok=True)
        tmp = FIPS_STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(sorted(active | LOCKED), f)
        os.replace(tmp, FIPS_STATE)
    except OSError as e:  # noqa: BLE001
        print(f"save_active failed: {e}", flush=True)


ACTIVE_FIPS = load_active()                          # mutated by /api/counties

# SAME event code -> human name (the common NWS set; unknown codes fall through).
EVENT_NAMES = {
    "TOR": "Tornado Warning", "TOA": "Tornado Watch", "SVR": "Severe Thunderstorm Warning",
    "SVA": "Severe Thunderstorm Watch", "SVS": "Severe Weather Statement",
    "FFW": "Flash Flood Warning", "FFA": "Flash Flood Watch", "FFS": "Flash Flood Statement",
    "FLW": "Flood Warning", "FLA": "Flood Watch", "FLS": "Flood Statement",
    "WSW": "Winter Storm Warning", "WSA": "Winter Storm Watch", "BZW": "Blizzard Warning",
    "HWW": "High Wind Warning", "HWA": "High Wind Watch", "TRW": "Tropical Storm Warning",
    "HUW": "Hurricane Warning", "EWW": "Extreme Wind Warning", "DSW": "Dust Storm Warning",
    "EQW": "Earthquake Warning", "FRW": "Fire Warning", "CFW": "Coastal Flood Warning",
    "SMW": "Special Marine Warning", "EAN": "Emergency Action Notification",
    "RWT": "Required Weekly Test", "RMT": "Required Monthly Test", "DMO": "Practice/Demo",
    "ADR": "Administrative Message", "NPT": "National Periodic Test",
}
# ---- Response tiers --------------------------------------------------------
# The house reaction is keyed off a 3-tier severity, NOT the raw event code, so
# Home Assistant automations branch on a stable `tier` instead of a SAME table:
#   extreme  -> whole-house response (all speakers/lights)
#   severe   -> a lesser, main-room response
#   advisory -> banner + log only, NO house action (watches, statements, tests).
# Unlisted codes fall through to advisory. `priority` (extreme|severe) is kept
# for the red banner pulse and backward compatibility with existing webhooks.
TIER_EXTREME = frozenset({"TOR", "FFW", "BZW", "EWW", "HUW", "EQW", "EAN",
                          "DSW", "FRW", "TSW"})
TIER_SEVERE = frozenset({"SVR", "FLW", "WSW", "HWW", "TRW", "CFW", "SMW", "SVS"})
# A few statement codes that NWS issues to UPDATE an in-force warning ride along
# at the warning's tier (TOR/SVR/FFW have W-then-S follow-ups) — handled by the
# explicit SVS membership above; other statements stay advisory.


def tier_for(code):
    if code in TIER_EXTREME:
        return "extreme"
    if code in TIER_SEVERE:
        return "severe"
    return "advisory"


# SAME EEE convention: 3rd letter W=warning, A=watch, S=statement. Tests/admin
# are special-cased, and TOR/SVR are the two legacy warning codes that end in R
# rather than W (the convention pre-dates them) so they need an explicit override.
_TEST_CODES = frozenset({"RWT", "RMT", "DMO", "NPT", "ADR"})
_CATEGORY_OVERRIDE = {"TOR": "warning", "SVR": "warning", "EAN": "warning"}


def category_for(code):
    if code in _TEST_CODES:
        return "test"
    if code in _CATEGORY_OVERRIDE:
        return _CATEGORY_OVERRIDE[code]
    return {"W": "warning", "A": "watch", "S": "statement"}.get(code[2:3], "other")

STATE = {"active": None, "recent": [], "decoder": False, "updated": 0}
_LOCK = threading.Lock()


def log(msg):
    print(msg, flush=True)


def parse_same(header):
    """ZCZC-ORG-EEE-PSSCCC-...+TTTT-JJJHHMM-LLLLLLLL- -> alert dict (or None)."""
    h = header.strip().strip("-")
    if not h.startswith("ZCZC"):
        return None
    try:
        head, tail = h.split("+", 1)
        parts = head.split("-")            # ZCZC, ORG, EEE, area, area, ...
        org, event = parts[1], parts[2]
        areas = [p for p in parts[3:] if p]
        tbits = tail.split("-")            # TTTT, JJJHHMM, LLLLLLLL
        duration, issued, station = tbits[0], tbits[1], (tbits[2] if len(tbits) > 2 else "")
        ts = int(time.time())
        try:                               # +TTTT purge time is HHMM
            dur_secs = int(duration[:2]) * 3600 + int(duration[2:]) * 60
        except (ValueError, IndexError):
            dur_secs = 1800
        tier = tier_for(event)
        return {
            "event_code": event,
            "event": EVENT_NAMES.get(event, event),
            "org": org, "areas": areas, "duration": duration,
            "issued": issued, "station": station,
            "tier": tier, "category": category_for(event),
            "priority": tier in ("extreme", "severe"),
            "raw": h, "ts": ts, "expires": ts + (dur_secs or 1800),
            "source": "same",
        }
    except (IndexError, ValueError):
        ts = int(time.time())
        return {"event_code": "???", "event": "Unparsed SAME", "raw": h,
                "tier": "advisory", "category": "other", "source": "same",
                "priority": False, "areas": [], "ts": ts, "expires": ts + 1800}


def fips_allowed(alert):
    """True if any of the alert's areas is in the active county set (trailing 5)."""
    with _LOCK:
        active = set(ACTIVE_FIPS)
    return any(a[-5:] in active for a in alert.get("areas", []))


def counties_payload():
    """County catalog + current enabled/locked flags + a per-county NWS link."""
    with _LOCK:
        active = set(ACTIVE_FIPS)
    return {"counties": [{
        "fips": c["fips"], "name": c["name"], "st": c["st"],
        "locked": bool(c.get("locked")), "enabled": c["fips"][-5:] in active,
        "url": nws_link(c["fips"]),
    } for c in COUNTIES]}


def nws_link(area):
    """Human NWS hazards page (MapClick by county point) for a SAME area code."""
    c = BY_FIPS5.get(area[-5:])
    if c:
        return f"https://forecast.weather.gov/MapClick.php?lat={c['lat']}&lon={c['lon']}"
    return "https://www.weather.gov/"


def fetch_nws_text(alert):
    """Best-effort: the live NWS warning text matching this SAME burst, or None.

    Queries api.weather.gov active alerts for each state in the alert's areas and
    matches on SAME geocode (preferring an exact event match). Network failures are
    swallowed — the banner still shows the raw SAME + a county link without text.
    """
    want = {a[-5:] for a in alert.get("areas", [])}
    states = {ST_USPS.get(a[-5:][:2]) for a in alert.get("areas", [])} - {None}
    code = alert.get("event_code", "")
    best = None
    for usps in states:
        try:
            req = urllib.request.Request(
                f"https://api.weather.gov/alerts/active?area={usps}",
                headers={"User-Agent": "wx-alert/1.0 (rg2.io homelab; robertegardner@gmail.com)",
                         "Accept": "application/geo+json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                feats = json.load(r).get("features", [])
        except Exception:  # noqa: BLE001
            continue
        for ft in feats:
            p = ft.get("properties", {})
            same = {str(s)[-5:] for s in p.get("geocode", {}).get("SAME", [])}
            if not (same & want):
                continue
            cand = {"event": p.get("event") or "", "headline": p.get("headline") or "",
                    "areaDesc": p.get("areaDesc") or "", "description": p.get("description") or "",
                    "instruction": p.get("instruction") or "",
                    # NWS's own grading — surfaced alongside our tier.
                    "severity": p.get("severity") or "", "urgency": p.get("urgency") or "",
                    "certainty": p.get("certainty") or "", "messageType": p.get("messageType") or ""}
            if EVENT_NAMES.get(code, "").lower() == str(p.get("event", "")).lower():
                return cand                 # exact event match wins
            best = best or cand
    return best


def enrich_alert_bg(alert):
    """Pull full NWS text in the background and attach it to the live alert dict."""
    text = fetch_nws_text(alert)
    if not text:
        return
    with _LOCK:
        alert["nws"] = text                 # same dict object that lives in STATE
        STATE["updated"] = int(time.time())
    log(f"nws text matched: {text.get('event')} / {text.get('areaDesc', '')[:50]}")


def fire_webhook(alert):
    if not HA_WEBHOOK_URL:
        return
    try:
        data = json.dumps(alert).encode()
        req = urllib.request.Request(HA_WEBHOOK_URL, data=data,
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "wx-alert/1.0"})
        urllib.request.urlopen(req, timeout=8)
        log(f"webhook fired: {alert['event']}")
    except Exception as e:  # noqa: BLE001
        log(f"webhook failed: {e}")


def handle_alert(alert):
    if alert.get("areas"):
        alert["nws_url"] = nws_link(alert["areas"][0])   # county hazards link, now
    with _LOCK:
        STATE["active"] = alert
        STATE["recent"] = ([alert] + STATE["recent"])[:25]
        STATE["updated"] = int(time.time())
    log(f"ALERT: {alert['event']} areas={alert.get('areas')} raw={alert['raw']}")
    try:
        os.makedirs(os.path.dirname(ALERT_LOG), exist_ok=True)
        with open(ALERT_LOG, "a") as f:
            f.write(json.dumps(alert) + "\n")
    except OSError:
        pass
    threading.Thread(target=fire_webhook, args=(alert,), daemon=True).start()
    threading.Thread(target=enrich_alert_bg, args=(alert,), daemon=True).start()


# ---- NWS active-alerts poller ---------------------------------------------
# The SAME audio decoder only fires on a broadcast SAME burst. Long-fuse events
# (heat, air quality, some flood/wind products) are routinely issued WITHOUT a
# dedicated SAME tone on the local NWR, so they never reach the decoder (e.g. an
# Extreme Heat Warning carries eventCode SAME='NWS', no EEE). This poller queries
# api.weather.gov for alerts ACTIVE over the home point, filters to the active
# county set, and marks the most significant one active so it shows on the page +
# flows to the dashboard. DISPLAY ONLY — it does NOT fire the HA webhook; the
# on-air SAME burst remains the webhook (house-response) trigger.
NWS_POINT = os.environ.get("WX_NWS_POINT", "37.30,-89.52")
NWS_POLL_SEC = int(os.environ.get("WX_NWS_POLL_SEC", "120"))
NWS_UA = "wx-alert/1.0 (rg2.io homelab; robertegardner@gmail.com)"
_TIER_RANK = {"extreme": 3, "severe": 2, "advisory": 1}


def _rank(a):
    return _TIER_RANK.get((a or {}).get("tier"), 0)


def _iso_epoch(s):
    if not s:
        return None
    try:
        return int(datetime.datetime.fromisoformat(
            str(s).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return None


def _nws_tier(p):
    """Map an NWS alert to our 3-tier scale: NWS severity first, then SAME code."""
    sev = (p.get("severity") or "").lower()
    if sev == "extreme":
        return "extreme"
    if sev == "severe":
        return "severe"
    return tier_for(((p.get("eventCode") or {}).get("SAME") or [""])[0])


def nws_to_alert(p, active):
    """Build an internal alert dict from NWS alert properties (source='nws')."""
    code = ((p.get("eventCode") or {}).get("SAME") or [None])[0]
    if not code or code == "NWS":                  # no dedicated SAME EEE
        nwsc = (p.get("eventCode") or {}).get("NationalWeatherService") or []
        code = (nwsc[0] if nwsc else (p.get("event") or "")[:3].upper()) or "???"
    # Only the user's active counties (not all ~60 in a regional product).
    areas = sorted(s for s in (p.get("geocode") or {}).get("SAME", [])
                   if str(s)[-5:] in active)
    ev = p.get("event") or EVENT_NAMES.get(code, code)
    evl = ev.lower()
    cat = "warning" if "warning" in evl else ("watch" if "watch" in evl
                                              else "statement")
    tier = _nws_tier(p)
    ends = _iso_epoch(p.get("ends")) or _iso_epoch(p.get("expires"))
    onset = _iso_epoch(p.get("onset")) or _iso_epoch(p.get("effective")) \
        or int(time.time())
    return {
        "event_code": code, "event": ev, "org": "NWS", "areas": areas,
        "tier": tier, "category": cat, "priority": tier in ("extreme", "severe"),
        "source": "nws", "id": p.get("id"), "station": p.get("senderName") or "NWS",
        "ts": onset, "expires": ends or (int(time.time()) + 21600),
        "nws_url": nws_link(areas[0]) if areas else "https://www.weather.gov/",
        "nws": {"event": ev, "headline": p.get("headline") or "",
                "areaDesc": p.get("areaDesc") or "",
                "description": p.get("description") or "",
                "instruction": p.get("instruction") or "",
                "severity": p.get("severity") or "", "urgency": p.get("urgency") or "",
                "certainty": p.get("certainty") or "",
                "messageType": p.get("messageType") or ""},
    }


def nws_best_active():
    """Most significant NWS alert active over the home point AND an active county.

    Returns an alert dict, None (nothing active), or 'error' (poll failed — caller
    leaves STATE untouched so a transient outage can't clear a real alert)."""
    try:
        req = urllib.request.Request(
            f"https://api.weather.gov/alerts/active?point={NWS_POINT}",
            headers={"User-Agent": NWS_UA, "Accept": "application/geo+json"})
        with urllib.request.urlopen(req, timeout=12) as r:
            feats = json.load(r).get("features", [])
    except Exception as e:  # noqa: BLE001
        log(f"nws poll error: {e}")
        return "error"
    with _LOCK:
        active = set(ACTIVE_FIPS)
    cands = []
    for ft in feats:
        p = ft.get("properties", {})
        same = {str(s)[-5:] for s in (p.get("geocode") or {}).get("SAME", [])}
        if same & active:
            cands.append(nws_to_alert(p, active))
    if not cands:
        return None
    cands.sort(key=lambda a: (_rank(a), a.get("ts", 0)), reverse=True)
    return cands[0]


def nws_poll_loop():
    while True:
        best = nws_best_active()
        if best != "error":
            now = int(time.time())
            with _LOCK:
                cur = STATE["active"]
                cur_valid = cur and (not cur.get("expires") or cur["expires"] > now)
                if best:
                    take = (not cur_valid) or _rank(best) > _rank(cur) \
                        or cur.get("source") == "nws"
                    # A still-valid on-air SAME alert of >= tier wins ties.
                    if cur_valid and cur.get("source") == "same" \
                            and _rank(cur) >= _rank(best):
                        take = False
                    if take:
                        STATE["active"] = best
                        STATE["updated"] = now
                        log(f"nws active: {best['event']} tier={best['tier']} "
                            f"areas={best['areas']}")
                elif cur and cur.get("source") == "nws":
                    STATE["active"] = None          # the NWS alert ended
                    STATE["updated"] = now
                    log("nws active cleared")
        time.sleep(NWS_POLL_SEC)


def decoder_loop():
    """ffmpeg(/wx.mp3) -> multimon-ng EAS; parse ZCZC headers forever."""
    while True:
        try:
            ff = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", DECODE_URL,
                 "-f", "s16le", "-ar", "22050", "-ac", "1", "-"],
                stdout=subprocess.PIPE)
            mm = subprocess.Popen(
                ["multimon-ng", "-a", "EAS", "-t", "raw", "-"],
                stdin=ff.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True)
            with _LOCK:
                STATE["decoder"] = True
            log("decoder: ffmpeg|multimon-ng up")
            for line in mm.stdout:
                if "ZCZC" in line:
                    idx = line.find("ZCZC")
                    alert = parse_same(line[idx:])
                    if alert and fips_allowed(alert):
                        handle_alert(alert)
                    elif alert:
                        log(f"filtered: {alert['event']} areas={alert.get('areas')} "
                            f"not in active counties")
            ff.kill(); mm.kill()
        except Exception as e:  # noqa: BLE001
            log(f"decoder error: {e}")
        with _LOCK:
            STATE["decoder"] = False
        time.sleep(5)


# ---- Stream quality monitor ("is it speech, or static?") --------------------
# 2026-11-20: the whip lost the transmitter and /wx.mp3 was pure FM hiss for
# hours. Every watchdog was happy (mount up, bytes flowing, units active) while
# no SAME burst could have decoded. NWR is continuous speech, so its loudness
# swings by many dB from one 100 ms frame to the next; discriminator hiss and a
# dead carrier do not. Measured that night over 30 s windows: speech 4.2-6.5 dB
# standard deviation, static 0.6-0.9 dB.
#
# Its own ffmpeg reader, on purpose: nothing here can stall or break the SAME
# decode pipe. A missing mount is wx-watch's job, not this one's (state "down"
# is shown but never pushed).
QUALITY_RATE = 8000
QUALITY_FRAME = QUALITY_RATE // 10                 # samples per 100 ms frame
QUALITY_WINDOW = int(os.environ.get("WX_QUALITY_WINDOW_SEC", "30")) * 10   # frames
QUALITY_STATIC_STD_DB = float(os.environ.get("WX_QUALITY_STATIC_STD_DB", "2.0"))
QUALITY_SILENT_DB = float(os.environ.get("WX_QUALITY_SILENT_DB", "-55"))
QUALITY_ALARM_SEC = int(os.environ.get("WX_QUALITY_ALARM_SEC", "300"))
QUALITY_RECOVER_SEC = int(os.environ.get("WX_QUALITY_RECOVER_SEC", "120"))
QUALITY_REMIND_SEC = int(os.environ.get("WX_QUALITY_REMIND_SEC", "21600"))
# Self-hosted ntfy ONLY (never ntfy.sh). Empty topic list = journal + page only.
QUALITY_NTFY_URL = os.environ.get("WX_QUALITY_NTFY_URL", "https://ntfy.bobgardner.org")
QUALITY_NTFY_TOPICS = [t.strip() for t in os.environ.get(
    "WX_QUALITY_NTFY_TOPICS", "weather-cape,sdr-critical").split(",") if t.strip()]

STATE["quality"] = {"state": "unknown", "since": 0, "level_db": None,
                    "spread_db": None, "alarm": False}


def frame_db(buf):
    """RMS level of one s16le frame in dBFS (floor -100)."""
    n = len(buf) // 2
    if not n:
        return -100.0
    acc = sum(v * v for v in struct.unpack(f"<{n}h", buf[:2 * n]))
    return 10.0 * math.log10(acc / n / 32768.0 ** 2) if acc else -100.0


def classify_levels(levels):
    """(state, median level, spread) for a full window of frame levels in dB.

    'silent' = nothing there (dead carrier / muted source); 'static' = a steady
    roar with no speech rhythm; 'ok' = level moves the way speech does."""
    med = statistics.median(levels)
    spread = statistics.pstdev(levels)
    if med < QUALITY_SILENT_DB:
        return "silent", med, spread
    if spread < QUALITY_STATIC_STD_DB:
        return "static", med, spread
    return "ok", med, spread


class QualityAlarm:
    """Turns a run of window verdicts into alarm / reminder / recovered events.

    Bad for alarm_sec -> 'alarm' (then 'remind' every remind_sec); once alarmed,
    good for recover_sec -> 'recovered'. One good window resets a pending alarm,
    one bad window resets a pending recovery, so a borderline signal can't flap."""

    def __init__(self, alarm_sec, recover_sec, remind_sec):
        self.alarm_sec, self.recover_sec, self.remind_sec = alarm_sec, recover_sec, remind_sec
        self.bad_since = self.good_since = None
        self.alarmed = False
        self.last_push = 0

    def update(self, state, now):
        if state == "ok":
            self.bad_since = None
            if self.good_since is None:
                self.good_since = now
            if self.alarmed and now - self.good_since >= self.recover_sec:
                self.alarmed = False
                return "recovered"
            return None
        self.good_since = None
        if self.bad_since is None:
            self.bad_since = now
        if not self.alarmed:
            if now - self.bad_since >= self.alarm_sec:
                self.alarmed, self.last_push = True, now
                return "alarm"
        elif self.remind_sec and now - self.last_push >= self.remind_sec:
            self.last_push = now
            return "remind"
        return None


def quality_push(title, body, priority="high", tags="warning"):
    for topic in QUALITY_NTFY_TOPICS:
        try:
            req = urllib.request.Request(
                f"{QUALITY_NTFY_URL.rstrip('/')}/{topic}", data=body.encode(),
                headers={"Title": title, "Priority": priority, "Tags": tags,
                         "User-Agent": "wx-alert/1.0"})
            urllib.request.urlopen(req, timeout=8)
        except Exception as e:  # noqa: BLE001
            log(f"quality push to {topic} failed: {e}")


_QUALITY_WORDS = {"static": "static (no speech)", "silent": "silent"}


def quality_event(event, state, since, now):
    mins = max(1, int((now - since) // 60))
    if event == "recovered":
        log("quality: speech is back")
        quality_push("NOAA Weather Radio audio is back",
                     "/wx.mp3 carries speech again; on-air SAME alerts can decode.",
                     priority="default", tags="white_check_mark")
        return
    what = _QUALITY_WORDS.get(state, state)
    log(f"quality: /wx.mp3 has been {what} for {mins} min ({event})")
    quality_push(f"NOAA Weather Radio is {what}",
                 f"/wx.mp3 has been {what} for {mins} min. On-air SAME alerts "
                 "cannot decode until the signal returns (the NWS poll still "
                 "works). Check the whip and its coax at sdr-indoor.")


def quality_loop():
    """Second ffmpeg reader on the mount: classify 30 s windows every 10 s."""
    alarm = QualityAlarm(QUALITY_ALARM_SEC, QUALITY_RECOVER_SEC, QUALITY_REMIND_SEC)
    nbytes = QUALITY_FRAME * 2
    while True:
        ff = None
        try:
            ff = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "quiet", "-i", DECODE_URL,
                 "-f", "s16le", "-ar", str(QUALITY_RATE), "-ac", "1", "-"],
                stdout=subprocess.PIPE)
            levels = collections.deque(maxlen=QUALITY_WINDOW)
            while True:
                buf = ff.stdout.read(nbytes)
                if len(buf) < nbytes:
                    break
                levels.append(frame_db(buf))
                if len(levels) < QUALITY_WINDOW or len(levels) % 100:
                    continue
                state, med, spread = classify_levels(list(levels))
                for _ in range(100):               # next verdict in 10 s
                    levels.popleft()
                now = int(time.time())
                event = alarm.update(state, now)
                with _LOCK:
                    q = STATE["quality"]
                    if q["state"] != state:
                        q["state"], q["since"] = state, now
                        log(f"quality: {state} (level {med:.1f} dB, spread {spread:.1f} dB)")
                    q["level_db"], q["spread_db"] = round(med, 1), round(spread, 1)
                    q["alarm"] = alarm.alarmed
                    since = alarm.bad_since or q["since"]
                if event:
                    threading.Thread(target=quality_event, daemon=True,
                                     args=(event, state, since, now)).start()
        except Exception as e:  # noqa: BLE001
            log(f"quality monitor error: {e}")
        finally:
            if ff:
                ff.kill()
        with _LOCK:
            if STATE["quality"]["state"] != "down":
                STATE["quality"].update(state="down", since=int(time.time()))
        time.sleep(10)


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NOAA Weather Radio</title>
<style>
:root{--bg:#0b0f17;--panel:#141b27;--line:#243245;--text:#e6edf5;--dim:#8a99b0;--accent:#4ea1ff;--green:#5ce08a;--red:#ff5a5a;--amber:#ffb03a}
*{box-sizing:border-box;margin:0;padding:0}
body{background:radial-gradient(circle at 50% -10%,#16263d 0%,var(--bg) 65%);color:var(--text);font:15px/1.5 system-ui,-apple-system,sans-serif;min-height:100vh}
a{color:var(--accent)}
header{padding:14px 20px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:12px}
header h1{font-size:1.05rem;font-weight:650}
.dim{color:#8a99b0;font-size:.8rem}
.dot{width:9px;height:9px;border-radius:50%;background:#445;display:inline-block}
.dot.on{background:var(--green);box-shadow:0 0 8px var(--green)}
.sig{margin-left:auto;font-size:.8rem;font-weight:600;color:var(--amber)}
.sig.bad{color:var(--red)}
.wrap{max-width:1040px;margin:0 auto;padding:1.2rem;display:flex;gap:1.2rem;align-items:flex-start}
main{flex:1;min-width:0}
.side{width:260px;flex:none}
@media(max-width:820px){.wrap{flex-direction:column}.side{width:100%}}
.banner{border-radius:12px;padding:1.1rem 1.2rem;margin-bottom:1.2rem;border:1px solid var(--line);background:var(--panel)}
.banner.alert{background:linear-gradient(180deg,#3a1416,#241016);border-color:#6e2630}
.banner.alert.warn{animation:pulse 1.4s infinite}
.banner.alert.severe{background:linear-gradient(180deg,#3a2a10,#241c10);border-color:#6e5326}
.banner.alert.severe .ev{color:var(--amber)}
.banner.alert.advisory{background:linear-gradient(180deg,#14233a,#101826);border-color:#2c4366}
.banner.alert.advisory .ev{color:var(--accent)}
.banner .tier{display:inline-block;font-size:.68rem;font-weight:700;letter-spacing:.06em;text-transform:uppercase;border-radius:999px;padding:.1rem .5rem;margin-right:.5rem;vertical-align:middle;border:1px solid var(--line)}
.banner.alert.warn .tier{color:var(--red);border-color:#6e2630}
.banner.alert.severe .tier{color:var(--amber);border-color:#6e5326}
.banner.alert.advisory .tier{color:var(--accent);border-color:#2c4366}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 rgba(255,90,90,.0)}50%{box-shadow:0 0 24px 0 rgba(255,90,90,.35)}}
.banner .ev{font-size:1.5rem;font-weight:700}
.banner.alert .ev{color:var(--red)}
.banner .meta{color:#b9c6d6;font-size:.85rem;margin-top:.35rem}
.banner .raw{margin-top:.6rem;padding:.5rem .6rem;background:#0b0f17;border:1px solid var(--line);border-radius:7px;font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;color:#9fb0c4;word-break:break-all}
.banner .nwslink{margin-top:.7rem;font-size:.9rem;font-weight:600}
.banner .nws{margin-top:.7rem;padding:.7rem .8rem;background:rgba(0,0,0,.25);border:1px solid var(--line);border-radius:8px}
.banner .nws .nh{font-weight:650;color:#ffd9a8}
.banner .nws .na{color:#b9c6d6;font-size:.82rem;margin:.2rem 0 .5rem}
.banner .nws .nd{white-space:pre-wrap;font-size:.88rem;color:#dce6f1;max-height:280px;overflow:auto}
.banner .nws .ni{white-space:pre-wrap;font-size:.88rem;color:#ffd9a8;margin-top:.5rem}
.banner .ok{color:var(--green);font-size:1.1rem;font-weight:600}
.player{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:1rem 1.2rem;display:flex;align-items:center;gap:14px;margin-bottom:1.2rem;flex-wrap:wrap}
.player b{font-weight:650}
audio{height:38px}
.btn{background:#1d2837;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:.5rem .8rem;font:inherit;font-size:.85rem;cursor:pointer}
.btn:hover{background:#243245}
.recent{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.recent h2,.card h2{font-size:.72rem;color:#8a99b0;text-transform:uppercase;letter-spacing:.06em;padding:.6rem 1rem;border-bottom:1px solid var(--line)}
.r{padding:.55rem 1rem;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;gap:1rem}
.r:last-child{border-bottom:0}.r .e{font-weight:600}.r time{color:#8a99b0;font-size:.8rem;white-space:nowrap}
.empty{color:#8a99b0;padding:1rem;text-align:center}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.cty{display:flex;align-items:center;justify-content:space-between;gap:.6rem;padding:.55rem 1rem;border-bottom:1px solid var(--line)}
.cty:last-of-type{border-bottom:0}
.cty .cn{font-weight:600}.cty .cn .st{color:#8a99b0;font-weight:400;font-size:.8rem;margin-left:.25rem}
.pill{font-size:.7rem;color:var(--green);border:1px solid #2c5a3f;background:rgba(92,224,138,.08);border-radius:999px;padding:.12rem .5rem;white-space:nowrap}
.note{color:#8a99b0;font-size:.76rem;padding:.6rem 1rem;border-top:1px solid var(--line)}
.sw{position:relative;display:inline-block;width:40px;height:22px;flex:none}
.sw input{opacity:0;width:0;height:0}
.sw .track{position:absolute;inset:0;background:#2a3647;border-radius:999px;transition:.18s;cursor:pointer}
.sw .track:before{content:"";position:absolute;height:16px;width:16px;left:3px;top:3px;background:#cdd8e6;border-radius:50%;transition:.18s}
.sw input:checked+.track{background:var(--green)}
.sw input:checked+.track:before{transform:translateX(18px);background:#0b0f17}
</style></head><body>
<header><span class="dot" id="dot"></span><h1>NOAA Weather Radio</h1><span class="dim">162.550 MHz &middot; SAME alert monitor</span><span class="sig" id="sig"></span></header>
<div class="wrap">
<main>
<div class="banner" id="banner"><div class="ok">No active alerts</div><div class="meta">monitoring SAME &mdash; the banner turns red on a warning.</div></div>
<div class="player"><b>Live</b><audio controls preload="none" src="__PUBLIC__"></audio><span class="dim" style="flex:1"></span><button class="btn" id="testbtn">Test alert</button></div>
<div class="recent"><h2>Recent alerts</h2><div id="rows"><div class="empty">none yet</div></div></div>
</main>
<aside class="side">
<div class="card"><h2>Alert counties</h2><div id="counties"><div class="empty">loading&hellip;</div></div>
<div class="note">Cape Girardeau is always on. Toggle a neighbor to include its NWS SAME alerts &mdash; it stays on until you switch it off.</div></div>
</aside>
</div>
<script>
var $=function(i){return document.getElementById(i)};
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(m){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]})}
function safeUrl(u){return /^https?:\\/\\//i.test(String(u||''))?String(u):'#'}
function fmtTs(t){if(!t)return'';var d=new Date(t*1000);return d.toLocaleString()}
function render(d){
 $('dot').classList.toggle('on',!!d.decoder);
 var q=d.quality||{},sg=$('sig'),qw={'static':'Signal: static, no speech','silent':'Signal: silent','down':'Stream down'}[q.state];
 sg.textContent=qw?qw+' since '+new Date(q.since*1000).toLocaleTimeString()+(q.alarm?' \\u2014 SAME alerts cannot decode':''):'';
 sg.className='sig'+(q.alarm?' bad':'');
 var b=$('banner'),a=d.active;
 if(a){
  var tier=a.tier||(a.priority?'extreme':'advisory');
  b.className='banner alert '+(tier==='extreme'?'warn':tier);
  var tb='<span class="tier">'+esc(tier)+(a.category&&a.category!=='other'?' &middot; '+esc(a.category):'')+'</span>';
  var h='<div class="ev">'+tb+esc(a.event)+'</div><div class="meta">'+(a.areas&&a.areas.length?'FIPS '+esc(a.areas.join(', '))+' &middot; ':'')+'issued '+fmtTs(a.ts)+(a.station?' &middot; '+esc(a.station):'')+'</div>';
  if(a.raw)h+='<div class="raw">'+esc(a.raw)+'</div>';
  if(a.nws_url)h+='<div class="nwslink"><a href="'+esc(safeUrl(a.nws_url))+'" target="_blank" rel="noopener">View on weather.gov &#8599;</a></div>';
  if(a.nws){var n=a.nws;h+='<div class="nws">'
   +(n.headline?'<div class="nh">'+esc(n.headline)+'</div>':'')
   +(n.areaDesc?'<div class="na">'+esc(n.areaDesc)+'</div>':'')
   +((n.severity||n.urgency||n.certainty)?'<div class="na">NWS: '+esc([n.severity,n.urgency,n.certainty].filter(Boolean).join(' / '))+'</div>':'')
   +(n.description?'<div class="nd">'+esc(n.description)+'</div>':'')
   +(n.instruction?'<div class="ni"><b>Instructions:</b>\\n'+esc(n.instruction)+'</div>':'')
   +'</div>';}
  b.innerHTML=h;}
 else{b.className='banner';b.innerHTML='<div class="ok">No active alerts</div><div class="meta">monitoring SAME &mdash; the banner turns red on a warning.</div>';}
 var r=d.recent||[];
 $('rows').innerHTML=r.length?r.map(function(x){return '<div class="r"><span class="e">'+esc(x.event)+'</span><time>'+fmtTs(x.ts)+'</time></div>'}).join(''):'<div class="empty">none yet</div>';
}
function renderCounties(d){
 var el=$('counties'),cs=(d&&d.counties)||[];
 if(!cs.length){el.innerHTML='<div class="empty">none</div>';return;}
 el.innerHTML=cs.map(function(c){
  var sw=c.locked?'<span class="pill">always on</span>'
   :'<label class="sw"><input type="checkbox" data-fips="'+esc(c.fips)+'"'+(c.enabled?' checked':'')+'><span class="track"></span></label>';
  return '<div class="cty"><div class="cn"><a href="'+esc(safeUrl(c.url))+'" target="_blank" rel="noopener">'+esc(c.name)+'</a><span class="st">'+esc(c.st)+'</span></div>'+sw+'</div>';
 }).join('');
 Array.prototype.forEach.call(el.querySelectorAll('input[data-fips]'),function(inp){
  inp.addEventListener('change',function(){
   inp.disabled=true;
   fetch('/api/counties',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({fips:inp.getAttribute('data-fips'),enabled:inp.checked})})
    .then(function(r){return r.json()}).then(renderCounties).catch(function(){inp.disabled=false;});
  });
 });
}
function poll(){fetch('/api/alert',{cache:'no-store'}).then(function(r){return r.json()}).then(render).catch(function(){})}
function loadCounties(){fetch('/api/counties',{cache:'no-store'}).then(function(r){return r.json()}).then(renderCounties).catch(function(){})}
$('testbtn').addEventListener('click',function(){fetch('/api/test',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).then(poll)});
poll();setInterval(poll,4000);loadCounties();
</script></body></html>"""


# ---- access control (spec 2026-10-01-radio-authentik-access) ----------------
# NPMplus always sets X-Real-IP to the true client ($remote_addr) and, for
# off-LAN requests, forwards Authentik's X-authentik-* identity. LAN/tailnet
# (and direct calls that never touched NPM — no X-Real-IP) are fully trusted;
# off-LAN writes need ADMIN_GROUP.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
# Trusted = Servers, Default, Infrastructure, Management, Secured, the VPN VLAN,
# the three remote-user VPN pools and the tailnet (keep in step with
# registry/auth.json lan_cidrs). NOT Guest/IoT/Cameras/DMZ/phones/sonosnet.
DEFAULT_TRUSTED_CIDRS = (
    "192.168.6.0/24,192.168.85.0/24,192.168.4.0/24,192.168.15.0/24,"
    "192.168.152.0/24,192.168.20.0/24,192.168.2.0/24,192.168.3.0/24,"
    "192.168.10.0/24,100.64.0.0/10,127.0.0.0/8")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS", DEFAULT_TRUSTED_CIDRS).split(",")
    if c.strip())


def _ip_trusted(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_NETS)


# Optional: the reverse proxies allowed to assert X-Real-IP / X-authentik-*.
# Empty (default) = honour those headers from any peer, as before. Set it to
# NPM's source address(es) and a caller that reaches this port directly can no
# longer forge an identity — it is judged by its own socket address.
TRUSTED_PROXIES = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_PROXIES", "").split(",") if c.strip())
MAX_BODY = 1 << 20  # 1 MB — every legitimate write here is a small JSON doc


def _from_proxy(peer):
    if not TRUSTED_PROXIES:
        return True
    try:
        addr = ipaddress.ip_address(peer or "")
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_PROXIES)


def auth_context(headers, peer=None):
    """peer = the socket's remote address. FAIL CLOSED: with no X-Real-IP (a
    call that never touched NPM) the caller is judged by its peer address, and
    with neither it is untrusted — an absent header is never a free pass."""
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
    """CSRF hardening (same rule as tg_http): a cross-site <form>/simple fetch
    can only send urlencoded/multipart/text-plain without a CORS preflight, and
    this server answers no preflight — so demand the real content type."""
    return (headers.get("Content-Type") or "").strip().lower().startswith("application/json")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        d = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(d)))
        # Public read-only JSON — allow the cross-origin embed
        # (weather.bobgardner.org) to poll /api/alert. Simple GET, no preflight.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(d)

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/api/whoami":
            return self._json(200, auth_context(self.headers, self.client_address[0]))
        if self.path == "/" or self.path.startswith("/?"):
            body = PAGE.replace("__PUBLIC__", PUBLIC_URL).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/alert":
            with _LOCK:
                a = STATE["active"]
                if a and a.get("expires") and time.time() > a["expires"]:
                    STATE["active"] = None     # warning's valid-time has passed
                self._json(200, dict(STATE))
        elif self.path == "/api/counties":
            self._json(200, counties_payload())
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if is_forbidden_write("POST", self.headers, self.client_address[0]):
            return self._json(403, {"ok": False, "error": "admin required"})
        if not is_json_request(self.headers):
            return self._json(415, {"ok": False,
                                    "error": "Content-Type must be application/json"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            return self._json(413, {"ok": False, "error": "body too large"})
        raw = self.rfile.read(length) if length else b""
        if self.path == "/api/counties":
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {}
            f5 = str(body.get("fips", ""))[-5:]
            want = bool(body.get("enabled"))
            if f5 in BY_FIPS5 and f5 not in LOCKED:
                with _LOCK:
                    ACTIVE_FIPS.add(f5) if want else ACTIVE_FIPS.discard(f5)
                    save_active(ACTIVE_FIPS)
                log(f"county {f5} -> {'on' if want else 'off'}")
            self._json(200, counties_payload())
        elif self.path == "/api/test":
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {}
            code = str(body.get("event_code", "RWT")).upper()[:3] or "RWT"
            now = int(time.time())
            tier = tier_for(code)
            handle_alert({"event_code": code,
                          "event": EVENT_NAMES.get(code, code) + " (manual test)",
                          "org": "WXR", "areas": ["029031"], "duration": "0015",
                          "issued": "", "station": "TEST",
                          "tier": tier, "category": category_for(code),
                          "priority": tier in ("extreme", "severe"),
                          "raw": f"ZCZC-WXR-{code}-029031+0015-TEST-",
                          "ts": now, "expires": now + 30})  # short so the demo clears
            self._json(200, {"ok": True, "event_code": code, "tier": tier})
        else:
            self._json(404, {"error": "not found"})


def main():
    threading.Thread(target=decoder_loop, daemon=True, name="same-decoder").start()
    threading.Thread(target=nws_poll_loop, daemon=True, name="nws-poller").start()
    threading.Thread(target=quality_loop, daemon=True, name="quality").start()
    log(f"wx-alert on :{PORT} decode={DECODE_URL} webhook={'set' if HA_WEBHOOK_URL else 'none'} "
        f"counties={','.join(sorted(ACTIVE_FIPS))}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
