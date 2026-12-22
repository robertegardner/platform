#!/usr/bin/env python3
"""fm_multi.py — several FM stations at once from ONE wideband dx-R2 stream.

ka9q-radio's `radiod` is the dx-R2's single client. It takes one 8 Msps slice
of the FM band and channelizes it with a single forward FFT shared by every
station, which is why six stations cost about what one used to. For each
station it emits two RTP streams on loopback multicast:

  audio group : 48 kHz stereo s16 (WFM demod + stereo decode + de-emphasis)
  iq group    : 250 kHz complex s16 of the raw channel (for RDS + a signal meter)

This supervisor:
  * writes radiod's config from the station list and runs radiod,
  * feeds each station's audio to its own ffmpeg -> Icecast mount
    (the PRIMARY station keeps the classic /fm.mp3, so fm-duck, icy-pusher and
    captions see no change; the others get /fm-<freq>.mp3),
  * FM-demodulates each raw channel into `redsea | rds_watcher.py` - the same
    RDS tail the single-station chain uses - so the primary still writes
    /run/sdr-streams/now_playing.json and the others now_playing-<mount>.json,
  * serves the station grid UI and its JSON API,
  * pushes each SIDE mount's now-playing line to Icecast as its StreamTitle
    (/fm.mp3 and /fm-duck.mp3 stay with icy-pusher on the Icecast host).

It exits (systemd restarts it) if radiod dies or the sample stream stops, the
same contract as the single-station chain. fm-multi.service Conflicts= with
sdr-fm@active: starting either one stands the other down (one client per device).

Deaf guard (2026-11-21): radiod sometimes comes up hearing NO station anywhere
in the slice (cause unknown) and then every mount is hiss. Nothing is published
until at least one station shows a real carrier on its raw channel; a deaf start
exits without ever opening a mount, the unit retries, and after
FM_MULTI_DEAF_TRIES deaf starts inside FM_MULTI_DEAF_WINDOW it exits with
EXIT_DEAF, which the unit turns into `fm-mode fallback` (single-station chain +
ntfy). The same check runs while on air.

Dead-source guard (2026-11-25): the Pi's SoapySDRServer hung while still
"active", every radiod start failed to connect, and the unit retried every 8 s
for 32 hours with FM off the air - a failed connect was never a "deaf" start,
and fm-watch stands down in multi mode. A start that gets no samples (or a
radiod that dies on air) now counts too: FM_MULTI_DEAD_TRIES of them inside
FM_MULTI_DEAF_WINDOW also exit EXIT_DEAF, and the fallback's Pi source bounce
is the cure for that wedge.

Stdlib + numpy. Config: /etc/radio-compute/fm-multi.env (keep-if-absent) and the
station list /var/lib/radio-compute/fm-multi.json (edited by the UI).
"""
import base64
import collections
import ipaddress
import json
import math
import os
import queue
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

ENV = os.environ.get
PORT = int(ENV("FM_MULTI_PORT", "8092"))
RADIOD = ENV("FM_MULTI_RADIOD", "/opt/ka9q/sbin/radiod")
# radiod announces itself with avahi-publish-*; these stubs keep it quiet and local
STUB_PATH = ENV("FM_MULTI_STUB_PATH", "/opt/ka9q/stub")
PAGE_FILE = ENV("FM_MULTI_PAGE", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                               "fm_multi.html"))
RUN_DIR = ENV("FM_MULTI_RUN_DIR", "/run/fm-multi")
STATE_FILE = ENV("FM_MULTI_STATE", "/var/lib/radio-compute/fm-multi.json")
SOAPY_ARGS = ENV("SOAPY_ARGS", "driver=remote,remote=tcp://radio.srvr:55001,remote:driver=sdrplay")
# 8 Msps = a ~7.5 MHz slice, and the dx-R2 ceiling on one USB hub. 6000000 is the
# lighter fallback (~5.6 MHz, radiod ~73% of a core instead of ~82%).
SAMPRATE = int(ENV("FM_MULTI_SAMPRATE", "8000000"))
IF_FRACTION = 0.47                       # radiod's usable half-width, as a fraction of samprate
ANTENNA = ENV("FM_MULTI_ANTENNA", "Antenna A")
GAIN = ENV("FM_MULTI_GAIN", "30")
# yes = leave the tuner's own AGC on and set NO fixed gain (what the working
# single-station client does). no = radiod's fixed gain (FM_MULTI_GAIN), which
# started deaf in 3 of 4 starts on 2026-11-21; with AGC on, 4 of 4 heard the band.
TUNER_AGC = ENV("FM_MULTI_TUNER_AGC", "yes").strip().lower() in ("yes", "true", "1", "on")
DEFAULT_STATIONS = ENV("FM_MULTI_STATIONS", "96.3,96.5,96.7,99.3,100.7,100.9")
DEFAULT_PRIMARY = float(ENV("FM_MULTI_PRIMARY", "100.7"))
BITRATE = ENV("FM_MULTI_BITRATE", "128k")
PRIMARY_BITRATE = ENV("FM_MULTI_PRIMARY_BITRATE", "256k")
RDS = ENV("FM_MULTI_RDS", "all")         # all | primary | off
STALL_SEC = int(ENV("FM_MULTI_STALL_SEC", "30"))
RADIOD_ARGS = ENV("FM_MULTI_RADIOD_ARGS", "-v").split()
# Deaf guard. The figure is FmDemod.snr_db of the BEST station: pure noise reads
# about 1-3 dB, a real FM carrier well above 10. Set the threshold to -99 to
# switch the guard off.
DEAF_SNR_DB = float(ENV("FM_MULTI_DEAF_SNR_DB", "8"))
SIGNAL_HOLD = float(ENV("FM_MULTI_SIGNAL_HOLD", "2"))     # s above threshold = signal
SIGNAL_WAIT = float(ENV("FM_MULTI_SIGNAL_WAIT", "15"))    # s of samples with none = deaf
SAMPLE_WAIT = float(ENV("FM_MULTI_SAMPLE_WAIT", "45"))    # s for radiod's first samples
DEAF_SEC = float(ENV("FM_MULTI_DEAF_SEC", "60"))          # on air: this long deaf = exit
DEAF_TRIES = int(ENV("FM_MULTI_DEAF_TRIES", "3"))
DEAF_WINDOW = int(ENV("FM_MULTI_DEAF_WINDOW", "900"))
DEAF_FILE = ENV("FM_MULTI_DEAF_FILE", "/var/lib/radio-compute/fm-multi.deaf")
EXIT_DEAF = 75                           # fm-multi.service: no restart, ExecStopPost= fallback
# Dead-source guard: starts with no samples at all (source unreachable, radiod
# crashed). More tries than the deaf guard - a routine restart of the Pi source
# costs a few 8 s retries and must not end multi mode. 0 = guard off.
DEAD_TRIES = int(ENV("FM_MULTI_DEAD_TRIES", "10"))
DEAD_FILE = ENV("FM_MULTI_DEAD_FILE", "/var/lib/radio-compute/fm-multi.dead")
# One line for `fm-mode fallback` to put in its ntfy push: why multi mode gave up.
GIVEUP_FILE = ENV("FM_MULTI_GIVEUP_FILE", "/var/lib/radio-compute/fm-multi.giveup")
# radiod's stereo decoder could latch a channel into all-zero audio at start-up
# (a NaN in its de-emphasis state; patched in our build, 2026-11-21). Real audio,
# even hiss, is never exactly zero: this long of it on the primary = bad start.
SILENT_SEC = float(ENV("FM_MULTI_SILENT_SEC", "20"))
AUDIO_GROUP = ENV("FM_MULTI_AUDIO_GROUP", "239.84.100.1")
IQ_GROUP = ENV("FM_MULTI_IQ_GROUP", "239.84.100.3")
STATUS_GROUP = ENV("FM_MULTI_STATUS_GROUP", "239.84.100.2")
RTP_PORT = 5004
AUDIO_RATE, IQ_RATE = 48000, 250000
ICECAST_HOST = ENV("ICECAST_HOST", "192.168.6.82")
ICECAST_PORT = ENV("ICECAST_PORT", "8000")
ICECAST_USER = "source"
ICECAST_PASS = ENV("ICECAST_PASS", "")
PUBLIC_BASE = ENV("FM_MULTI_PUBLIC_BASE", "https://icecast.rg2.io")
LAN_BASE = ENV("FM_MULTI_LAN_BASE", f"http://{ICECAST_HOST}:{ICECAST_PORT}")
# Where the page gets audio when it is itself served over HTTPS (behind NPM).
# Empty = the page's own origin: the NPM host forwards /fm* to Icecast, so the
# <audio> rides that host's Authentik session. The page falls back to
# PUBLIC_BASE if the same-origin stream does not play.
PROXIED_BASE = ENV("FM_MULTI_PROXIED_BASE", "").rstrip("/")
# Side-mount StreamTitle pushes: how often to look for a changed title. 0 = off.
TITLE_SEC = float(ENV("FM_MULTI_TITLE_SEC", "5"))
PRIMARY_MOUNT = ENV("FM_MULTI_PRIMARY_MOUNT", "fm.mp3")
NOW_PLAYING_DIR = ENV("FM_MULTI_NOW_PLAYING_DIR", "/run/sdr-streams")
RDS_WATCHER = ENV("FM_MULTI_RDS_WATCHER", "/opt/sdr-tuner/rds_watcher.py")
FCC_DB = ENV("FM_MULTI_FCC_DB", "/var/lib/sdr-streams/fcc.json")
FM_LOW, FM_HIGH = 87.9, 107.9


def log(msg):
    print(f"fm-multi: {msg}", flush=True)


# ---- station list ----------------------------------------------------------
def norm_freq(v):
    """A US FM channel in MHz (odd tenths, 87.9-107.9), or None."""
    try:
        f = round(float(v), 1)
    except (TypeError, ValueError):
        return None
    if not FM_LOW <= f <= FM_HIGH or round(f * 10) % 2 != 1:
        return None
    return f


def mount_for(freq, primary):
    """The primary keeps the classic mount; the rest are derived, never chosen."""
    if freq == primary:
        return PRIMARY_MOUNT
    return "fm-%s.mp3" % f"{freq:.1f}".replace(".", "_")


def now_playing_path(mount):
    """Where rds_watcher.py keeps a mount's RDS state (the tuner app's convention)."""
    base = mount.rsplit(".", 1)[0]
    return os.path.join(NOW_PLAYING_DIR,
                        "now_playing.json" if mount == PRIMARY_MOUNT else f"now_playing-{base}.json")


def fcc_names():
    """{freq: 'CALL City'} from the tuner app's FCC database, if it is there."""
    try:
        with open(FCC_DB) as f:
            fm = json.load(f).get("fm", {})
    except (OSError, ValueError):
        return {}
    out = {}
    for k, r in fm.items():
        f = norm_freq(k)
        if f and isinstance(r, dict) and r.get("call"):
            out[f] = {"call": str(r["call"]).split("-")[0], "city": str(r.get("city") or "").title(),
                      "state": str(r.get("state") or "")}
    return out


def ssrc_for(freq):
    return int(round(freq * 1000))       # radiod's own default: the frequency in kHz


def plan_slice(freqs, samprate=None):
    """Centre the slice on the station set; say which stations fall outside it.

    Returns (centre_mhz, inside, outside). The centre is put on a 100 kHz
    multiple that is NOT a station channel, so the tuner's DC spike lands
    between stations."""
    samprate = samprate or SAMPRATE
    half = IF_FRACTION * samprate / 1e6 - 0.1          # keep the whole 200 kHz channel in
    lo, hi = min(freqs), max(freqs)
    centre = round((lo + hi) / 2, 1)
    if round(centre * 10) % 2 == 1:                     # that's a channel: step off it
        centre = round(centre + 0.1, 1)
    inside = [f for f in freqs if abs(f - centre) <= half + 1e-9]
    return centre, inside, [f for f in freqs if f not in inside]


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    freqs = [norm_freq(s.get("freq")) for s in st.get("stations", [])] if st.get("stations") \
        else [norm_freq(x) for x in DEFAULT_STATIONS.split(",")]
    names = {norm_freq(s.get("freq")): str(s.get("name") or "")[:40] for s in st.get("stations", [])}
    freqs = sorted({f for f in freqs if f})
    primary = norm_freq(st.get("primary")) or DEFAULT_PRIMARY
    if primary not in freqs and freqs:
        primary = freqs[0]
    return {"primary": primary,
            "stations": [{"freq": f, "name": names.get(f, "")} for f in freqs]}


def save_state(st):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


def radiod_conf(freqs, centre):
    """radiod config: one stereo WFM channel and one raw IQ channel per station."""
    def flist(fs):
        return " ".join(f"{int(round(f * 10)) // 10}m{int(round(f * 10)) % 10}00" for f in fs)
    # Always present, even with RDS off: the raw channel is also the signal meter
    # the deaf guard reads.
    rds = f"""
[iq]
mode = iq
data = {IQ_GROUP}
samprate = {IQ_RATE}
low = -120k
high = +120k
encoding = s16le
freq = "{flist(freqs)}"
"""
    # radiod switches the tuner AGC off whenever a gain is given, so AGC = no gain line
    gain = "agc = yes" if TUNER_AGC else f"gain = {GAIN}\nagc = no"
    return f"""# Generated by fm_multi.py - do not edit (rewritten on every start).
[global]
hardware = dxr2
status = {STATUS_GROUP}
data = {AUDIO_GROUP}
mode = wfm
ttl = 0

[dxr2]
device = soapy
args = "{SOAPY_ARGS}"
description = "dx-R2 FM multi"
samprate = {SAMPRATE}
frequency = {int(round(centre * 10)) // 10}m{int(round(centre * 10)) % 10}00
antenna = "{ANTENNA}"
{gain}

[audio]
stereo = yes
encoding = s16le
# Always open: a weak station hisses like a real radio instead of going silent.
# radiod clamps a negative SNR estimate to 0 and compares it with this threshold
# as a power ratio, so only a threshold that underflows to 0 never closes
# (-30 dB still chopped every station next to a strong neighbour, 2026-11-21).
squelch-open = -999
squelch-close = -999
freq = "{flist(freqs)}"
{rds}"""


# ---- RTP -------------------------------------------------------------------
def rtp_payload(pkt):
    """(ssrc, payload) from an RTP datagram, or None."""
    if len(pkt) < 12 or pkt[0] >> 6 != 2:
        return None
    off = 12 + 4 * (pkt[0] & 0x0F)
    if pkt[0] & 0x10:                                   # header extension
        if len(pkt) < off + 4:
            return None
        off += 4 + 4 * struct.unpack_from("!H", pkt, off + 2)[0]
    if off > len(pkt):
        return None
    return struct.unpack_from("!I", pkt, 8)[0], pkt[off:]


def rtp_fields(pkt):
    """(ssrc, payload_type, seq, timestamp, payload) from an RTP datagram, or None."""
    got = rtp_payload(pkt)
    if not got:
        return None
    seq, ts = struct.unpack_from("!HI", pkt, 2)
    return got[0], pkt[1] & 0x7F, seq, ts, got[1]


class ChannelSniffer:
    """Is a station's audio packet mono or stereo?

    radiod sends a weak station (no stereo pilot) as MONO, switches back and
    forth as the pilot comes and goes, and marks the two with payload types it
    picks itself. The RTP timestamp counts audio frames, so two consecutive
    packets give bytes-per-frame for a payload type: 2 = mono, 4 = stereo.
    Feeding mono to the stereo encoder played it at double speed (2026-11-21)."""

    def __init__(self):
        self.frame_bytes = {}                            # payload type -> 2 | 4
        self.last = None                                 # (pt, seq, ts, nbytes)

    def to_stereo(self, pt, seq, ts, payload):
        """The packet as stereo s16, or None while its payload type is unknown."""
        last, self.last = self.last, (pt, seq, ts, len(payload))
        if pt not in self.frame_bytes and last and last[0] == pt \
                and seq == (last[1] + 1) & 0xFFFF:
            frames = (ts - last[2]) & 0xFFFFFFFF
            if frames and last[3] / frames in (2, 4):
                self.frame_bytes[pt] = last[3] // frames
        fb = self.frame_bytes.get(pt)
        if fb == 4:
            return payload
        if fb == 2:
            return np.frombuffer(payload[:len(payload) // 2 * 2], "<i2").repeat(2).tobytes()
        return None


def mcast_socket(group):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    s.bind((group, RTP_PORT))                           # bound to the group: no cross-talk
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                 socket.inet_aton(group) + socket.inet_aton("127.0.0.1"))
    s.settimeout(1.0)
    return s


# ---- per-station work ------------------------------------------------------
class FmDemod:
    """Raw channel -> FM composite (MPX) for redsea, plus a signal-quality figure.

    FM is constant-envelope, so how steady |z| is measures the channel SNR
    directly: snr = mean^2 / (2 * var) for a carrier in complex noise."""

    def __init__(self):
        self.prev = np.complex64(1)
        self.snr_db = None

    def process(self, raw, want_mpx=True):
        iq = np.frombuffer(raw, "<i2").astype(np.float32).view(np.complex64)
        if not len(iq):
            return b""
        mag = np.abs(iq)
        mean, var = float(mag.mean()), float(mag.var())
        if mean > 0:
            snr = 10 * math.log10(max(mean * mean / (2 * var), 1e-3)) if var > 0 else 40.0
            self.snr_db = snr if self.snr_db is None else 0.9 * self.snr_db + 0.1 * snr
        if not want_mpx:
            return b""
        d = np.empty(len(iq), np.complex64)
        d[0] = iq[0] * np.conj(self.prev)
        d[1:] = iq[1:] * np.conj(iq[:-1])
        self.prev = iq[-1]
        # 75 kHz deviation -> half scale
        mpx = np.angle(d) * (IQ_RATE / (2 * math.pi * 75000) * 0.5 * 32767)
        return np.clip(mpx, -32767, 32767).astype("<i2").tobytes()


class Station:
    def __init__(self, freq, name, primary):
        self.freq, self.name, self.primary = freq, name, primary
        self.mount = mount_for(freq, freq if primary else None)
        self.audio_q = queue.Queue(maxsize=200)
        self.iq_buf = bytearray()
        self.demod = FmDemod()
        self.np_path = now_playing_path(self.mount)
        self.fcc = {}
        self.audio_at = 0
        self.sniffer = ChannelSniffer()
        self.mono = False                                # radiod is sending this one in mono
        self.silent_since = None                         # radiod sending all-zero audio since
        self.silent_logged = False
        self.level_db = None
        self.encoder = self.redsea = self.watcher = None

    def rds(self):
        try:
            with open(self.np_path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def public(self, now):
        return {"freq": self.freq, "name": self.name, "primary": self.primary,
                "mount": self.mount, "live": now - self.audio_at < 3,
                "silent": self.silent_since is not None and now - self.silent_since >= SILENT_SEC,
                "stereo": not self.mono,
                "snr_db": None if self.demod.snr_db is None else round(self.demod.snr_db, 1),
                "level_db": None if self.level_db is None else round(self.level_db, 1),
                "bitrate": PRIMARY_BITRATE if self.primary else BITRATE,
                "call": self.fcc.get("call", ""), "city": self.fcc.get("city", ""),
                **rds_public(self.rds(), now)}


def rds_public(d, now):
    """The fields the UI shows, from an rds_watcher.py state file."""
    seen = d.get("rds_seen")
    fresh = isinstance(seen, (int, float)) and now - seen < 120
    def s(k):
        return str(d.get(k) or "").strip() if fresh else ""
    return {"ps": s("ps"), "radiotext": s("rt"), "artist": s("artist"), "title": s("title"),
            "pi": s("pi"), "prog_type": s("prog_type"), "rds": bool(fresh)}


# ---- deaf guard ------------------------------------------------------------
class SignalGate:
    """Start-up verdict from the best station's SNR: 'ok' once it has stayed at
    or above the threshold for `hold` seconds, 'deaf' when `wait` seconds of
    samples have gone by without that. None while undecided or before samples."""

    def __init__(self, threshold=None, hold=None, wait=None):
        self.threshold = DEAF_SNR_DB if threshold is None else threshold
        self.hold = SIGNAL_HOLD if hold is None else hold
        self.wait = SIGNAL_WAIT if wait is None else wait
        self.first = self.good_since = None

    def update(self, best, now):
        if best is None:
            return None
        if self.first is None:
            self.first = now
        if best >= self.threshold:
            if self.good_since is None:
                self.good_since = now
            if now - self.good_since >= self.hold:
                return "ok"
        else:
            self.good_since = None
        if now - self.first >= self.wait:
            return "deaf"
        return None


def deaf_strike(now, path=None, window=None):
    """Record one deaf start and return how many fell inside the window. Kept on
    disk because every deaf start is a fresh process."""
    path, window = path or DEAF_FILE, window or DEAF_WINDOW
    try:
        with open(path) as f:
            old = [t for t in json.load(f) if isinstance(t, (int, float))]
    except (OSError, ValueError, TypeError):
        old = []
    strikes = [t for t in old if 0 <= now - t < window] + [now]
    try:
        with open(path + ".tmp", "w") as f:
            json.dump(strikes, f)
        os.replace(path + ".tmp", path)
    except OSError as e:
        log(f"cannot record the deaf start ({e})")
    return len(strikes)


def encoder_cmd(mount, bitrate):
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "s16le", "-ar", str(AUDIO_RATE), "-ac", "2", "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", bitrate, "-content_type", "audio/mpeg",
            "-f", "mp3", f"icecast://{ICECAST_USER}:{ICECAST_PASS}@{ICECAST_HOST}:{ICECAST_PORT}/{mount}"]


# ---- now-playing titles on the side mounts ---------------------------------
def clean_title(text, limit=120):
    """One printable line: control characters out, whitespace collapsed."""
    text = "".join(c if c.isprintable() else " " for c in str(text or ""))
    return " ".join(text.split())[:limit]


def title_line(pub):
    """The StreamTitle for a station, from its public() record: the song when
    its RDS names one, else the station (given name, call sign + frequency,
    RDS PS, bare frequency)."""
    song = " - ".join(x for x in (clean_title(pub.get("artist")), clean_title(pub.get("title"))) if x)
    if song:
        return song
    freq = f"{pub['freq']:.1f}"
    call = clean_title(pub.get("call"))
    return (clean_title(pub.get("name")) or (f"{call} {freq}" if call else "")
            or clean_title(pub.get("ps")) or f"FM {freq}")


def push_title(mount, song, opener=None):
    """Set a mount's StreamTitle through Icecast's metadata endpoint, as the
    source user that owns the mount. Returns (ok, why): why is None when the
    mount simply has no source yet (HTTP 400 - try again later), else a short
    reason. The password travels in the Authorization header only and is never
    part of anything returned or logged."""
    qs = urllib.parse.urlencode({"mode": "updinfo", "mount": "/" + mount.lstrip("/"),
                                 "song": song, "charset": "UTF-8"})
    req = urllib.request.Request(f"http://{ICECAST_HOST}:{ICECAST_PORT}/admin/metadata?{qs}")
    req.add_header("Authorization", "Basic " + base64.b64encode(
        f"{ICECAST_USER}:{ICECAST_PASS}".encode()).decode())
    try:
        with (opener or urllib.request.urlopen)(req, timeout=5):
            return True, None
    except urllib.error.HTTPError as e:
        return False, None if e.code == 400 else f"HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, type(e).__name__


class TitlePusher:
    """Keeps each side mount's StreamTitle on its own station's now-playing.

    The primary is skipped: /fm.mp3 (and /fm-duck.mp3, with its commercial
    marker) are icy-pusher's. A title is pushed only when it changes, or when
    the mount's encoder is a new process - a reconnected mount has lost its
    title. A failed push is retried on the next tick and logged once."""

    def __init__(self, push=push_title, say=log):
        self.push, self.say = push, say
        self.sent = {}                                   # mount -> (encoder pid, title)
        self.failing = set()

    def tick(self, stations, now):
        mounts = set()
        for st in stations:
            if st.primary or st.encoder is None:
                continue
            mounts.add(st.mount)
            want = (st.encoder.pid, title_line(st.public(now)))
            if self.sent.get(st.mount) == want:
                continue
            ok, why = self.push(st.mount, want[1])
            if ok:
                self.sent[st.mount] = want
                self.failing.discard(st.mount)
                self.say(f'title /{st.mount}: "{want[1]}"')
            elif why and st.mount not in self.failing:
                self.failing.add(st.mount)
                self.say(f"title push for /{st.mount} failed ({why}) - will keep trying")
        for gone in set(self.sent) - mounts:             # a mount that is no longer ours
            del self.sent[gone]
        self.failing &= mounts


class Supervisor:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = load_state()
        self.stations = {}
        self.radiod = None
        self.centre = None
        self.outside = []
        self.started = time.time()
        self.last_audio = time.time()
        self.stop = threading.Event()
        self.restart = threading.Event()
        self.phase = "checking"                          # checking -> on_air
        self.deaf_since = None

    # -- lifecycle
    def start(self):
        freqs = [s["freq"] for s in self.state["stations"]]
        self.centre, inside, self.outside = plan_slice(freqs)
        if self.outside:
            log(f"outside the {SAMPRATE / 1e6:g} Msps slice, not served: {self.outside}")
        names = {s["freq"]: s["name"] for s in self.state["stations"]}
        primary = self.state["primary"] if self.state["primary"] in inside else inside[0]
        self.stations = {ssrc_for(f): Station(f, names.get(f, ""), f == primary) for f in inside}
        fcc = fcc_names()
        for st in self.stations.values():
            st.fcc = fcc.get(st.freq, {})
        os.makedirs(RUN_DIR, exist_ok=True)
        conf = os.path.join(RUN_DIR, "radiod.conf")
        with open(conf, "w") as f:
            f.write(radiod_conf(inside, self.centre))
        env = dict(os.environ, SOAPY_STREAM_ARGS="remote:prot=tcp",
                   PATH=STUB_PATH + ":" + os.environ.get("PATH", "/usr/sbin:/usr/bin:/sbin:/bin"))
        env.pop("ICECAST_PASS", None)
        # radiod's own output goes to the journal with ours: it is the only
        # record of what the tuner was told at start-up.
        self.radiod = subprocess.Popen([RADIOD, *RADIOD_ARGS, conf], env=env, cwd=RUN_DIR)
        log(f"radiod up: centre {self.centre} MHz, {SAMPRATE / 1e6:g} Msps, "
            f"tuner {'AGC' if TUNER_AGC else 'gain ' + GAIN}, stations {inside}, primary {primary}")
        for st in self.stations.values():
            try:
                open(st.np_path, "w").close()           # no stale title from the last run
            except OSError:
                pass
            if RDS == "all" or (RDS == "primary" and st.primary):
                st.redsea = subprocess.Popen(
                    ["redsea", "-r", str(IQ_RATE), "--output", "json"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                st.watcher = subprocess.Popen(
                    [sys.executable, RDS_WATCHER], stdin=st.redsea.stdout,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                         "FREQ": f"{st.freq:.1f}M", "NOW_PLAYING_PATH": st.np_path})
                st.redsea.stdout.close()
        threading.Thread(target=self.audio_rx, daemon=True).start()
        threading.Thread(target=self.iq_rx, daemon=True).start()

    def publish(self):
        """Open the Icecast mounts. Only called once the signal gate has passed."""
        for st in self.stations.values():
            while not st.audio_q.empty():                # drop what queued during the check
                try:
                    st.audio_q.get_nowait()
                except queue.Empty:
                    break
            st.encoder = self.spawn_encoder(st)
            threading.Thread(target=self.audio_writer, args=(st,), daemon=True).start()
        self.last_audio = time.time()
        self.phase = "on_air"
        if TITLE_SEC > 0:
            threading.Thread(target=self.title_loop, daemon=True).start()

    def title_loop(self):
        pusher = TitlePusher()
        while not self.stop.wait(TITLE_SEC):
            try:
                pusher.tick(list(self.stations.values()), time.time())
            except Exception as e:                       # titles must never hurt the audio
                log(f"title pusher: {type(e).__name__}")

    # -- deaf guard
    def best_snr(self):
        vals = [s.demod.snr_db for s in self.stations.values() if s.demod.snr_db is not None]
        return max(vals) if vals else None

    def signal_report(self):
        return ", ".join(f"{s.freq:.1f}: " + ("-" if s.demod.snr_db is None else f"{s.demod.snr_db:.1f}")
                         for s in sorted(self.stations.values(), key=lambda s: s.freq)) + " dB"

    def wait_signal(self):
        """Block until the start-up verdict: ok | deaf | dead | stop."""
        gate, t0 = SignalGate(), time.time()
        while True:
            if self.restart.wait(0.5):
                return "stop"
            if self.radiod.poll() is not None:
                return "dead"
            now = time.time()
            verdict = gate.update(self.best_snr(), now)
            if verdict:
                return verdict
            if gate.first is None and now - t0 > SAMPLE_WAIT:
                return "dead"

    @staticmethod
    def spawn_encoder(st):
        return subprocess.Popen(encoder_cmd(st.mount, PRIMARY_BITRATE if st.primary else BITRATE),
                                stdin=subprocess.PIPE)

    def shutdown(self):
        self.stop.set()
        procs = [self.radiod] + [p for st in self.stations.values()
                                 for p in (st.encoder, st.redsea, st.watcher)]
        for p in procs:
            if p and p.poll() is None:
                p.terminate()
        deadline = time.time() + 4
        for p in procs:
            if p:
                try:
                    p.wait(max(0.1, deadline - time.time()))
                except subprocess.TimeoutExpired:
                    p.kill()
        for st in self.stations.values():
            try:
                if st.primary:
                    open(st.np_path, "w").close()
                else:
                    os.unlink(st.np_path)
            except OSError:
                pass

    def station_for(self, ssrc):
        """radiod numbers a channel by its frequency in kHz, and bumps the number
        by one when the other channel on that frequency (audio vs raw) took it
        first. Which one wins varies from start to start, so accept both."""
        return self.stations.get(ssrc) or self.stations.get(ssrc - 1)

    # -- audio: RTP -> per-station queue -> ffmpeg
    def audio_rx(self):
        sock = mcast_socket(AUDIO_GROUP)
        while not self.stop.is_set():
            try:
                pkt = sock.recv(4096)
            except socket.timeout:
                continue
            got = rtp_fields(pkt)
            st = got and self.station_for(got[0])
            if not st:
                continue
            self.last_audio = st.audio_at = now = time.time()
            self.note_audio(st, got[4], now)
            audio = st.sniffer.to_stereo(*got[1:])
            if audio is None:                            # first packet of a new payload type
                continue
            st.mono = len(audio) != len(got[4])
            try:
                st.audio_q.put_nowait(audio)
            except queue.Full:
                pass                                    # a stuck encoder never blocks the rest

    @staticmethod
    def note_audio(st, payload, now):
        """Track how long radiod has been sending this station digital silence."""
        if payload.strip(b"\0"):
            st.silent_since = None
            st.silent_logged = False
        elif st.silent_since is None:
            st.silent_since = now

    def silent_primary(self, now):
        """The primary station if its audio has been all zeros for SILENT_SEC.
        Other stations are only logged: one dead side channel is not worth
        interrupting /fm.mp3 for."""
        hit = None
        for st in self.stations.values():
            if st.silent_since is None or now - st.silent_since < SILENT_SEC:
                continue
            if st.primary:
                hit = st
            elif not st.silent_logged:
                st.silent_logged = True
                log(f"{st.freq:.1f}: radiod is sending digital silence on /{st.mount} "
                    f"(not the primary - left running; a restart clears it)")
        return hit

    def audio_writer(self, st):
        """Feed the encoder; pad with silence when the channel goes quiet so the
        Icecast mount never times out."""
        silence = bytes(AUDIO_RATE // 5 * 4)            # 200 ms stereo s16
        n = 0
        while not self.stop.is_set():
            try:
                buf = st.audio_q.get(timeout=0.25)
            except queue.Empty:
                buf = silence
            try:
                st.encoder.stdin.write(buf)
            except (BrokenPipeError, ValueError, OSError):
                if self.stop.is_set():
                    return
                log(f"{st.freq}: encoder for /{st.mount} died - restarting it")
                time.sleep(2)
                st.encoder = self.spawn_encoder(st)
                continue
            n += 1
            if n % 50 == 0 and buf is not silence:      # cheap level meter, ~1/s
                a = np.frombuffer(buf, "<i2").astype(np.float32)
                rms = float(np.sqrt((a * a).mean())) if len(a) else 0.0
                st.level_db = 20 * math.log10(rms / 32768) if rms > 0 else -100.0

    # -- RDS: raw channel -> FM demod -> redsea
    def iq_rx(self):
        sock = mcast_socket(IQ_GROUP)
        batch = IQ_RATE // 10 * 4                       # demod in 100 ms pieces
        while not self.stop.is_set():
            try:
                pkt = sock.recv(4096)
            except socket.timeout:
                continue
            got = rtp_payload(pkt)
            st = got and self.station_for(got[0])
            if not st:
                continue
            st.iq_buf += got[1]
            if len(st.iq_buf) < batch:
                continue
            raw, st.iq_buf = bytes(st.iq_buf[:batch]), st.iq_buf[batch:]
            mpx = st.demod.process(raw, want_mpx=st.redsea is not None)
            if st.redsea and st.redsea.poll() is None:
                try:
                    st.redsea.stdin.write(mpx)
                    st.redsea.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass

    # -- API payloads
    def status(self):
        now = time.time()
        with self.lock:
            sts = [s.public(now) for s in sorted(self.stations.values(), key=lambda s: s.freq)]
        return {"centre_mhz": self.centre, "samprate": SAMPRATE,
                "span_mhz": [round(self.centre - IF_FRACTION * SAMPRATE / 1e6, 2),
                             round(self.centre + IF_FRACTION * SAMPRATE / 1e6, 2)],
                "uptime": int(now - self.started), "outside": self.outside,
                "phase": self.phase,
                "public_base": PUBLIC_BASE, "lan_base": LAN_BASE,
                "proxied_base": PROXIED_BASE, "stations": sts}

    def healthy(self):
        if self.radiod.poll() is not None:
            return "radiod exited"
        if time.time() - self.last_audio > STALL_SEC:
            return f"no audio from radiod for {STALL_SEC}s"
        return None

    def gone_deaf(self, now):
        """True once no station has shown a carrier for DEAF_SEC while on air."""
        best = self.best_snr()
        if best is None or best >= DEAF_SNR_DB:
            self.deaf_since = None
            return False
        if self.deaf_since is None:
            self.deaf_since = now
        return now - self.deaf_since >= DEAF_SEC


SUP = None


def page():
    try:
        with open(PAGE_FILE, "rb") as f:
            return f.read()
    except OSError:
        return b"<!doctype html><title>FM</title><p>fm_multi.html is missing."


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, page(), "text/html; charset=utf-8")
        elif path == "/api/stations":
            self._send(200, SUP.status())
        elif path == "/api/whoami":
            self._send(200, auth_context(self.headers, self.client_address[0]))
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        peer = self.client_address[0]
        if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            return self._send(415, {"ok": False, "error": "Content-Type must be application/json"})
        if is_forbidden_write("POST", self.headers, peer):
            return self._send(403, {"ok": False,
                                    "error": f"off-LAN changes need the {ADMIN_GROUP} group"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if 0 <= n <= 65536 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return self._send(400, {"ok": False, "error": "bad JSON"})
        path = self.path.split("?", 1)[0]
        if path == "/api/primary":
            f = norm_freq(body.get("freq"))
            if f not in [s["freq"] for s in SUP.state["stations"]]:
                return self._send(400, {"ok": False, "error": "not a served station"})
            SUP.state["primary"] = f
        elif path == "/api/name":
            f = norm_freq(body.get("freq"))
            for s in SUP.state["stations"]:
                if s["freq"] == f:
                    s["name"] = str(body.get("name") or "")[:40]
                    break
            else:
                return self._send(400, {"ok": False, "error": "not a served station"})
            save_state(SUP.state)
            with SUP.lock:
                for st in SUP.stations.values():
                    if st.freq == f:
                        st.name = str(body.get("name") or "")[:40]
            return self._send(200, {"ok": True})
        elif path == "/api/stations":
            freqs = sorted({norm_freq(x) for x in body.get("freqs", [])} - {None})
            if not freqs:
                return self._send(400, {"ok": False, "error": "no valid FM channels"})
            _, _, outside = plan_slice(freqs)
            if outside:
                return self._send(400, {"ok": False, "outside": outside,
                                        "error": f"does not fit one {SAMPRATE / 1e6:g} Msps slice"})
            names = {s["freq"]: s["name"] for s in SUP.state["stations"]}
            SUP.state["stations"] = [{"freq": f, "name": names.get(f, "")} for f in freqs]
            if SUP.state["primary"] not in freqs:
                SUP.state["primary"] = freqs[0]
        else:
            return self._send(404, {"error": "not found"})
        save_state(SUP.state)
        self._send(200, {"ok": True, "restarting": True})
        SUP.restart.set()                                # exit; systemd brings up the new set


# ---- access control (spec 2026-10-01-radio-authentik-access; same guard as
# rf_inventory.py) -------------------------------------------------------------
# NPMplus sets X-Real-IP to the true client and, for off-LAN requests, forwards
# Authentik's X-authentik-* identity. LAN/tailnet clients (and direct calls that
# never touched NPM) are trusted; an off-LAN write needs ADMIN_GROUP.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = ENV("ADMIN_GROUP", "homelab-admin")
# Keep in step with registry/auth.json lan_cidrs (tools/validate_registry.py checks).
DEFAULT_TRUSTED_CIDRS = (
    "192.168.6.0/24,192.168.85.0/24,192.168.4.0/24,192.168.15.0/24,"
    "192.168.152.0/24,192.168.20.0/24,192.168.2.0/24,192.168.3.0/24,"
    "192.168.10.0/24,100.64.0.0/10,127.0.0.0/8")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in ENV("TRUSTED_CIDRS", DEFAULT_TRUSTED_CIDRS).split(",") if c.strip())
# Reverse proxies allowed to assert X-Real-IP / X-authentik-*. Fail closed:
# an empty list trusts NO proxy headers.
DEFAULT_TRUSTED_PROXIES = "127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,192.168.40.49/32"
TRUSTED_PROXIES = tuple(
    ipaddress.ip_network(c.strip())
    for c in ENV("TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES).split(",") if c.strip())


def _in_nets(ip, nets):
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(addr in net for net in nets)


def auth_context(headers, peer=None):
    """Who is asking. peer = the socket's remote address. Fails closed: with no
    X-Real-IP the caller is judged by its peer address, and with neither it is
    untrusted."""
    via_proxy = bool(TRUSTED_PROXIES) and _in_nets(peer, TRUSTED_PROXIES)
    real_ip = (headers.get("X-Real-IP") or "").strip() if via_proxy else ""
    user = (headers.get("X-authentik-username") or "") if via_proxy else ""
    groups = ([g for g in (headers.get("X-authentik-groups") or "").split("|") if g]
              if via_proxy else [])
    real_ip = real_ip or (peer or "")
    trusted = _in_nets(real_ip, TRUSTED_NETS)
    return {"real_ip": real_ip, "user": user, "groups": groups,
            "trusted": trusted, "admin": trusted or ADMIN_GROUP in groups}


def is_forbidden_write(method, headers, peer=None):
    return method.upper() in WRITE_METHODS and not auth_context(headers, peer)["admin"]


def main():
    global SUP
    if not ICECAST_PASS:
        sys.exit("fm-multi: ICECAST_PASS is not set (EnvironmentFile=/etc/sdr-streams/tuner.env)")
    SUP = Supervisor()
    signal.signal(signal.SIGTERM, lambda *a: SUP.restart.set())
    signal.signal(signal.SIGINT, lambda *a: SUP.restart.set())
    SUP.start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    code = 0
    verdict = SUP.wait_signal()
    if verdict == "ok":
        log(f"signal check passed ({SUP.signal_report()}) - opening the mounts")
        SUP.publish()
        while not SUP.restart.wait(2):
            why = SUP.healthy()
            if why:
                code = dead_exit(why)
                break
            if SUP.gone_deaf(time.time()):
                code = deaf_exit(f"on air but no station above {DEAF_SNR_DB:g} dB for {DEAF_SEC:g}s")
                break
            st = SUP.silent_primary(time.time())
            if st:
                code = deaf_exit(f"radiod has sent digital silence for {st.freq:.1f} "
                                 f"(/{st.mount}) for {SILENT_SEC:g}s")
                break
    elif verdict == "deaf":
        code = deaf_exit("radiod started deaf, nothing published")
    elif verdict == "dead":
        code = dead_exit("radiod exited or sent no samples")
    SUP.shutdown()
    sys.exit(code)


def deaf_exit(why):
    """Log a bad-start verdict (deaf, or a silent primary), count it, and pick
    the exit code: 1 = let the unit retry, EXIT_DEAF = stop retrying and fall
    back to the single-station chain."""
    n = deaf_strike(time.time())
    log(f"BAD START: {why} ({SUP.signal_report()}; need {DEAF_SNR_DB:g}). "
        f"Bad start {n} of {DEAF_TRIES} in {DEAF_WINDOW // 60} min")
    if n >= DEAF_TRIES:
        return give_up("ka9q radiod kept starting deaf (no station above the signal "
                       "threshold), so nothing was published.")
    return 1


def dead_exit(why):
    """Log a start (or an on-air run) that ended with no samples, count it, and
    pick the exit code like deaf_exit: enough of them in the window means the
    source itself is gone, and only the fallback's Pi source bounce cures that."""
    if DEAD_TRIES <= 0:
        log(f"{why} - exiting for a clean unit restart")
        return 1
    n = deaf_strike(time.time(), DEAD_FILE)
    log(f"{why} - exiting for a clean unit restart (dead start {n} of {DEAD_TRIES} "
        f"in {DEAF_WINDOW // 60} min)")
    if n >= DEAD_TRIES:
        return give_up(f"radiod got no samples from the dx-R2 source {n} times in "
                       f"{DEAF_WINDOW // 60} min (source unreachable or wedged?).")
    return 1


def give_up(reason):
    log("giving up on multi mode - handing FM back to the single-station chain")
    try:
        with open(GIVEUP_FILE, "w") as f:
            f.write(reason + "\n")
    except OSError as e:
        log(f"cannot record the give-up reason ({e})")
    return EXIT_DEAF


if __name__ == "__main__":
    main()
