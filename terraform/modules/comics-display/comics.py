#!/usr/bin/env python3
"""comics.py — rotating classic-comics server for the Seeed reTerminal E1002.

The E1002 is a 7.3" E Ink Spectra 6 (6-colour) 800x480 ePaper panel on an
ESP32-S3. The device is dumb on purpose: it wakes from deep sleep every few
hours, does ONE HTTP GET for a pre-rendered image, draws it, and sleeps again
(see firmware/reterminal-e1002-comics.yaml). ALL the work lives here:

  * scrape a rotating pool of comic sources (XKCD, GoComics strips such as
    Calvin and Hobbes, The Far Side daily dose, or any page via its og:image),
  * fit each to 800x480 (letterboxed on paper-white),
  * dither to the panel's 6-colour palette (black/white/red/green/blue/yellow),
  * serve the current pick at a stable URL, advancing on /next.png.

A small web UI at / lets you add / drop / enable / disable sources live — no
redeploy. Sources persist in DATA_DIR/sources.json (NOT provisioner-managed, so
UI edits survive a re-apply); rendered frames cache in DATA_DIR/pool.

Stdlib + Pillow only (mirrors dashboard.py / goes_gallery.py). Config via env
(see /etc/comics-display/comics.env). Every scrape is wrapped + timeout-bounded;
a failing source degrades to its last good frame and never blocks rotation.

Legal note: this is a single personal device pulling each source's own
current strip for private display — no redistribution. XKCD is CC-licensed with
a real JSON API; the scraped strips (Calvin and Hobbes, The Far Side, …) have no
official feed, so those handlers are best-effort against the public pages.
"""
import io
import ipaddress
import json
import os
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, urljoin

from PIL import Image, ImageDraw, ImageFont

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover — py<3.9 / no tzdata
    ZoneInfo = None

# ---- Config ---------------------------------------------------------------
PORT = int(os.environ.get("COMICS_PORT", "8080"))
DATA_DIR = os.environ.get("COMICS_DATA_DIR", "/var/lib/comics-display")
# How long a fetched frame is considered fresh before the scraper re-pulls it.
# Comics update at most daily, so 6 h keeps them current without hammering.
REFRESH_SEC = int(os.environ.get("COMICS_REFRESH_SEC", "21600"))  # 6 h
# Optional wall-clock auto-advance for the web preview. 0 = device-driven only
# (every /next.png from the panel advances; nothing rotates on its own).
AUTO_ADVANCE_SEC = int(os.environ.get("COMICS_AUTO_ADVANCE_SEC", "0"))
TIMEOUT = float(os.environ.get("COMICS_TIMEOUT", "12"))
LOCAL_TZ = os.environ.get("COMICS_TZ", "America/Chicago")
# Panel geometry — the E1002 is 800x480 landscape.
W = int(os.environ.get("COMICS_WIDTH", "800"))
H = int(os.environ.get("COMICS_HEIGHT", "480"))
# Paper-white letterbox behind the strip; comics rarely match 5:3.
BG = (255, 255, 255)
# A browser-ish UA — several comic hosts 403 the stdlib default.
UA = os.environ.get(
    "COMICS_UA",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
)

POOL_DIR = os.path.join(DATA_DIR, "pool")
SOURCES_PATH = os.path.join(DATA_DIR, "sources.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")

# The E Ink Spectra 6 primaries. The panel itself is not pure sRGB (its red is
# ~ (180,40,30)), but we hand the firmware clean primaries and let the display
# driver map them — dithering to pure points gives the most predictable result.
E6_PALETTE = [
    (0, 0, 0),        # black
    (255, 255, 255),  # white
    (255, 0, 0),      # red
    (0, 255, 0),      # green
    (0, 0, 255),      # blue
    (255, 255, 0),    # yellow
]
MONO_PALETTE = [(0, 0, 0), (255, 255, 255)]

# Seed sources on first run only (afterwards the UI owns sources.json).
DEFAULT_SOURCES = [
    {"id": "xkcd", "name": "xkcd", "type": "xkcd", "mode": "random",
     "palette": "auto", "enabled": True},
    {"id": "calvinandhobbes", "name": "Calvin and Hobbes", "type": "gocomics",
     "slug": "calvinandhobbes", "palette": "auto", "enabled": True},
    {"id": "farside", "name": "The Far Side", "type": "farside",
     "palette": "auto", "enabled": True},
]

# ---- State ----------------------------------------------------------------
_LOCK = threading.RLock()
_SOURCES = []          # list of source dicts
_META = {}             # id -> {fetched_at, ok, error, palette_used, src_url}
_STATE = {"current": None, "order_pos": -1, "advanced_at": 0}


# ---- Small helpers --------------------------------------------------------
def _now():
    return int(time.time())


def _local_now():
    if ZoneInfo:
        try:
            return datetime.now(ZoneInfo(LOCAL_TZ))
        except Exception:  # noqa: BLE001
            pass
    return datetime.now(timezone.utc)


MAX_FETCH_BYTES = 20 << 20  # 20 MB cap on fetched pages/images
# Largest source image render() will decode. Decoding costs 1-4 bytes per
# pixel before the picture can be shrunk, and the LXC has 512 MB: 24 MP peaks
# near 150 MB. Checked from the header, so an oversized file is never decoded.
MAX_SOURCE_PIXELS = int(os.environ.get("COMICS_MAX_SOURCE_PIXELS", "24000000"))
# A failing source is retried after 1, 2, 4 ... minutes, at most this often.
# (It used to be every 30 s for as long as the site refused.)
RETRY_MIN_SEC = 60
RETRY_MAX_SEC = int(os.environ.get("COMICS_RETRY_MAX_SEC", "1800"))


def _retry_delay(fails):
    """Seconds to wait after the fails-th consecutive failure (1-based)."""
    return min(RETRY_MAX_SEC, RETRY_MIN_SEC * (2 ** max(0, min(fails, 16) - 1)))
MAX_REDIRECTS = 5
_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ALLOWED_PALETTES = frozenset({"auto", "color", "mono"})
_ALLOWED_MODES = frozenset({"random", "latest"})
# Hostnames exempt from the public-address rule: our own sites resolve to the
# reverse proxy's private address from inside the LAN (split DNS), so a source
# such as an image served by another rg2.io host would otherwise be refused.
# Exact hostnames only, comma-separated; scheme/credential checks still apply.
FETCH_ALLOW_HOSTS = frozenset(
    h.strip().lower().rstrip(".")
    for h in os.environ.get("COMICS_FETCH_ALLOW_HOSTS", "").split(",") if h.strip())


def _validate_public_url(url):
    """Allow only http(s) URLs whose resolved IPs are all globally routable.
    Blocks file://, embedded credentials, control chars, loopback, RFC1918,
    link-local, CGNAT, and IPv6 private/local ranges."""
    if not isinstance(url, str):
        raise ValueError("url must be a string")
    s = url.strip()
    if not s or any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        raise ValueError("invalid url")
    parts = urlsplit(s)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("url must use http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url credentials are not allowed")
    if parts.hostname.lower().rstrip(".") in FETCH_ALLOW_HOSTS:
        return s
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise ValueError(f"cannot resolve host {parts.hostname!r}: {e}") from e
    if not infos:
        raise ValueError(f"host {parts.hostname!r} resolved to no addresses")
    for info in infos:
        ip_str = info[4][0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError as e:
            raise ValueError(f"invalid resolved address {ip_str!r}") from e
        if not addr.is_global:
            raise ValueError(f"disallowed non-public address {ip_str}")
    return s


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# ONE opener for the life of the process. Building one per request also built
# a TLS context (the whole CA store) per request, and each discarded opener is
# a reference cycle that only the cycle collector frees.
_OPENER = urllib.request.build_opener(_SafeRedirectHandler)


def _http_get(url, as_json=False):
    """GET url (public http(s) only, size-bounded). Returns bytes (or parsed JSON)."""
    url = _validate_public_url(url)
    # Full browser-like headers: gocomics (Cloudflare-fronted) 403s a bare
    # UA+*/* request; sending the Accept/Accept-Language/Sec-Fetch set a real
    # Chrome sends gets a 200. Accept-Encoding=identity so we never have to
    # gunzip (stdlib urllib doesn't auto-decompress). Harmless for xkcd's JSON
    # API and direct image fetches.
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                  "image/avif,image/webp,image/png,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Upgrade-Insecure-Requests": "1",
    })
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as r:
            data = r.read(MAX_FETCH_BYTES + 1)
    except urllib.error.HTTPError as e:
        # An HTTPError IS the response and holds its socket. Nothing closed it,
        # so every refused fetch (gocomics 403s for hours at a time) left a
        # connection in CLOSE-WAIT: 52 of them and 200 MB within half an hour.
        code, reason = e.code, e.reason
        e.close()
        raise OSError("HTTP Error %s: %s" % (code, reason)) from None
    if len(data) > MAX_FETCH_BYTES:
        raise ValueError("response exceeds size limit")
    if as_json:
        return json.loads(data.decode("utf-8", "replace"))
    return data


def _meta_re(html, prop):
    """Pull a <meta property/name="prop" content="..."> value out of HTML.

    Tiny hand-rolled matcher (no bs4 dep) tolerant of attribute order and of
    single/double quotes. Returns the content or None.
    """
    import re
    for pat in (
        r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]+content=["\']([^"\']+)["\']' % re.escape(prop),
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']%s["\']' % re.escape(prop),
    ):
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def _all_imgs(html, base):
    """All <img src>/data-srcs in HTML, resolved absolute. Order-preserving."""
    import re
    out, seen = [], set()
    for m in re.finditer(r'<img[^>]+?(?:data-src|src)=["\']([^"\']+)["\']',
                         html, re.IGNORECASE):
        u = urljoin(base, m.group(1))
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


# ---- Source fetchers ------------------------------------------------------
# Each returns (image_bytes, source_url) or (image_bytes, source_url, caption)
# when the joke text is separate HTML. Raises on failure. Best-effort: the
# scraped hosts have no API contract, so parsing is defensive with og:image as
# the near-universal fallback.
def _fetch_xkcd(src):
    latest = _http_get("https://xkcd.com/info.0.json", as_json=True)
    num = latest.get("num", 1)
    if src.get("mode", "random") == "random" and num > 1:
        n = random.randint(1, num)
        info = _http_get("https://xkcd.com/%d/info.0.json" % n, as_json=True)
    else:
        info = latest
    img_url = info["img"]
    return _http_get(img_url), img_url


def _fetch_gocomics(src):
    slug = src["slug"]
    d = _local_now()
    # Try today then walk back a few days — the current strip may not be posted
    # yet in our timezone, and GoComics 404s a date with no strip.
    last_err = None
    for back in range(0, 5):
        day = d.fromordinal(d.toordinal() - back)
        url = "https://www.gocomics.com/%s/%04d/%02d/%02d" % (
            slug, day.year, day.month, day.day)
        try:
            html = _http_get(url).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last_err = e
            continue
        img = _meta_re(html, "og:image")
        if img and "gocomics" in img.lower():
            return _http_get(img), img
        last_err = RuntimeError("no strip image on %s" % url)
    raise last_err or RuntimeError("gocomics fetch failed")


def _fetch_farside(src):
    # thefarside.com's homepage "Daily Dose" cards ARE in the raw HTML, but the
    # cartoons are lazy-loaded: <img data-src="https://featureassets.amuniversal
    # .com/assets/<hex>"> inside the js-daily-dose section, with the caption as a
    # sibling <figcaption> (the caption is the joke — it is NOT in the image).
    # The earlier /uploads/post_preview_images/ match was WRONG: those are the
    # two static Comic Collections promo tiles at the bottom of the page —
    # cropped caption-less teasers that basically never change (the "partial,
    # stale comic" bug, root-caused 2026-07-02). Pick a random card per fetch so
    # pulls vary within the day; keep the preview tiles as a last-ditch fallback.
    html = _http_get("https://www.thefarside.com/").decode("utf-8", "replace")
    dose = html[html.find("js-daily-dose"):]
    cards = []
    for chunk in dose.split('js-comic"')[1:]:
        img = re.search(
            r'data-src="(https://featureassets\.amuniversal\.com/assets/[^"]+)"',
            chunk)
        if not img:
            continue
        cap = re.search(
            r'<figcaption[^>]*>\s*(.*?)\s*</figcaption>', chunk, re.S)
        caption = unescape(re.sub(r"\s+", " ", cap.group(1))) if cap else None
        cards.append((img.group(1), caption))
    if cards:
        url, caption = random.choice(cards)
        return _http_get(url), url, caption
    imgs = list(set(re.findall(
        r'https?://[^\s"\'<>)]+?/uploads/post_preview_images/[^\s"\'<>)]+', html)))
    if imgs:
        url = random.choice(imgs)
        return _http_get(url), url
    raise RuntimeError("no far side cartoon found on homepage")


def _fetch_ogimage(src):
    """Generic: fetch a page, use its og:image. Covers most comic sites."""
    url = src["url"]
    html = _http_get(url).decode("utf-8", "replace")
    img = _meta_re(html, "og:image") or _meta_re(html, "twitter:image")
    if not img:
        raise RuntimeError("no og:image on %s" % url)
    img = urljoin(url, img)
    return _http_get(img), img


def _fetch_image(src):
    """Generic: the URL points straight at an image file."""
    url = src["url"]
    return _http_get(url), url


FETCHERS = {
    "xkcd": _fetch_xkcd,
    "gocomics": _fetch_gocomics,
    "farside": _fetch_farside,
    "ogimage": _fetch_ogimage,
    "image": _fetch_image,
}


# ---- Rendering ------------------------------------------------------------
def _palette_image(colors):
    pal = Image.new("P", (1, 1))
    flat = []
    for c in colors:
        flat += list(c)
    flat += [0] * (768 - len(flat))
    pal.putpalette(flat)
    return pal


def _mean_saturation(img):
    """Rough mean saturation (0..255) of a downsampled RGB image."""
    small = img.convert("RGB").resize((64, 64))
    s = small.convert("HSV").getchannel("S")
    px = list(s.getdata())
    return sum(px) / len(px) if px else 0


def _caption_font(size):
    try:
        return ImageFont.load_default(size=size)  # scalable, Pillow >= 10.1
    except TypeError:  # pragma: no cover — old Pillow, tiny bitmap font
        return ImageFont.load_default()


def _wrap_caption(draw, text, font, max_w, max_lines=4):
    """Greedy word-wrap to max_w px; ellipsize past max_lines."""
    lines, line = [], ""
    for word in text.split():
        cand = (line + " " + word).strip()
        if draw.textlength(cand, font=font) <= max_w or not line:
            line = cand
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][:max(0, len(lines[-1]) - 2)] + "…"
    return lines


def render(raw_bytes, palette_mode="auto", caption=None):
    """Raw image bytes -> 800x480 PNG + BMP dithered to the panel palette.

    palette_mode: 'color' (full 6), 'mono' (black/white — best for line-art
    dailies like The Far Side, avoids JPEG-speckle colour), or 'auto' (mono when
    the source is nearly greyscale, else colour). caption, if given, is drawn
    black-on-white under the artwork (Far Side jokes live in the caption text —
    the scraped image is art-only).
    """
    src = Image.open(io.BytesIO(raw_bytes))  # header only: nothing decoded yet
    if src.width * src.height > MAX_SOURCE_PIXELS:
        raise ValueError("source image too large: %dx%d (limit %d MP)" % (
            src.width, src.height, MAX_SOURCE_PIXELS // 1000000))

    # Caption layout first: it decides how much height the artwork gets.
    canvas = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(canvas)
    strip_h = 0
    lines, font, line_h = [], None, 0
    if caption:
        font = _caption_font(20)
        lines = _wrap_caption(draw, caption, font, W - 32)
        line_h = 26
        strip_h = len(lines) * line_h + 10
    box = (W, H - strip_h)

    # Shrink to the panel BEFORE anything that copies the picture. A full-size
    # RGBA copy plus a white backdrop plus a working copy cost ~12 bytes per
    # source pixel (760 MB for a 63 MP comic in a 512 MB container); this way
    # the peak is the decoded image plus one converted copy. thumbnail() on a
    # not-yet-decoded JPEG also has it decoded at a reduced scale.
    if src.mode in ("RGBA", "LA", "PA") or "transparency" in src.info:
        src = src.convert("RGBA")
        src.thumbnail(box, Image.LANCZOS)
        # Flatten transparency onto paper white (panel-sized by now).
        flat = Image.new("RGBA", src.size, (255, 255, 255, 255))
        flat.alpha_composite(src)
        fitted = flat.convert("RGB")
    else:
        if src.mode != "RGB":
            src = src.convert("RGB")
        src.thumbnail(box, Image.LANCZOS)
        fitted = src

    mode = palette_mode
    if mode == "auto":
        mode = "mono" if _mean_saturation(fitted) < 18 else "color"
    palette = MONO_PALETTE if mode == "mono" else E6_PALETTE

    # Letterbox on white.
    canvas.paste(fitted, ((W - fitted.width) // 2, (H - strip_h - fitted.height) // 2))
    y = H - strip_h + 4
    for ln in lines:
        draw.text(((W - draw.textlength(ln, font=font)) // 2, y),
                  ln, fill=(0, 0, 0), font=font)
        y += line_h

    dithered = canvas.quantize(
        palette=_palette_image(palette), dither=Image.Dither.FLOYDSTEINBERG
    ).convert("RGB")

    png = io.BytesIO()
    dithered.save(png, format="PNG")
    bmp = io.BytesIO()
    dithered.save(bmp, format="BMP")
    return png.getvalue(), bmp.getvalue(), mode


# ---- Pool / persistence ---------------------------------------------------
def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _atomic_write(path, data, binary=False):
    tmp = path + ".tmp"
    flags = "wb" if binary else "w"
    with open(tmp, flags) as f:
        f.write(data)
    os.replace(tmp, path)


def _save_sources():
    _atomic_write(SOURCES_PATH, json.dumps({"sources": _SOURCES}, indent=2))


def _save_state():
    _atomic_write(STATE_PATH, json.dumps(_STATE))


def _pool_paths(sid):
    return (os.path.join(POOL_DIR, sid + ".png"),
            os.path.join(POOL_DIR, sid + ".bmp"))


def _has_frame(sid):
    return os.path.exists(_pool_paths(sid)[0])


def fetch_source(src, force=False):
    """Scrape + render one source into the pool. Returns True on success."""
    sid = src["id"]
    with _LOCK:
        m = _META.get(sid, {})
        fresh = (not force and m.get("ok") and _has_frame(sid)
                 and _now() - m.get("fetched_at", 0) < REFRESH_SEC)
        fails = m.get("fails", 0)
        waiting = (not force and not m.get("ok") and fails
                   and _now() - m.get("fetched_at", 0) < _retry_delay(fails))
    if fresh:
        return True
    if waiting:
        return False
    fetcher = FETCHERS.get(src["type"])
    if not fetcher:
        with _LOCK:
            _META[sid] = {"ok": False, "error": "unknown type %r" % src["type"],
                          "fetched_at": _now()}
        return False
    try:
        res = fetcher(src)  # (bytes, url) or (bytes, url, caption)
        raw, url = res[0], res[1]
        caption = res[2] if len(res) > 2 else None
        png, bmp, mode_used = render(raw, src.get("palette", "auto"), caption)
        ppath, bpath = _pool_paths(sid)
        _atomic_write(ppath, png, binary=True)
        _atomic_write(bpath, bmp, binary=True)
        with _LOCK:
            _META[sid] = {"ok": True, "error": None, "fetched_at": _now(),
                          "palette_used": mode_used, "src_url": url}
        return True
    except Exception as e:  # noqa: BLE001 — any scrape/render failure
        with _LOCK:
            _META[sid] = {"ok": False, "error": str(e)[:300],
                          "fetched_at": _now(), "fails": fails + 1,
                          "had_frame": _has_frame(sid)}
        return False


def _enabled_ordered():
    return [s for s in _SOURCES if s.get("enabled")]


def _ready_ids():
    """Enabled sources that currently have a rendered frame, in order."""
    return [s["id"] for s in _enabled_ordered() if _has_frame(s["id"])]


def advance():
    """Move the pointer to the next ready source (round-robin). Returns id."""
    with _LOCK:
        ready = _ready_ids()
        if not ready:
            return None
        cur = _STATE.get("current")
        if cur in ready:
            nxt = ready[(ready.index(cur) + 1) % len(ready)]
        else:
            nxt = ready[0]
        _STATE["current"] = nxt
        _STATE["advanced_at"] = _now()
        _save_state()
        return nxt


def current_id():
    with _LOCK:
        cur = _STATE.get("current")
        if cur and _has_frame(cur) and any(
                s["id"] == cur and s.get("enabled") for s in _SOURCES):
            return cur
    return advance()


# ---- Background scraper ---------------------------------------------------
def scraper_loop():
    while True:
        try:
            for src in list(_enabled_ordered()):
                fetch_source(src)
            # Make sure something is selected once frames exist.
            if current_id() is None:
                pass
            if AUTO_ADVANCE_SEC > 0 and _now() - _STATE.get("advanced_at", 0) >= AUTO_ADVANCE_SEC:
                advance()
        except Exception:  # noqa: BLE001 — never let the loop die
            pass
        time.sleep(30)


# ---- access control (platform spec 2026-10-01-radio-authentik-access) -------
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
# Keep in step with registry/auth.json lan_cidrs (tools/validate_registry.py checks).
DEFAULT_TRUSTED_CIDRS = (
    "192.168.6.0/24,192.168.85.0/24,192.168.4.0/24,192.168.15.0/24,"
    "192.168.152.0/24,192.168.20.0/24,192.168.2.0/24,192.168.3.0/24,"
    "192.168.10.0/24,100.64.0.0/10,127.0.0.0/8")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS", DEFAULT_TRUSTED_CIDRS).split(",")
    if c.strip())
# Reverse proxies allowed to assert X-Real-IP / X-authentik-*. Fail closed:
# an empty list trusts NO proxy headers.
DEFAULT_TRUSTED_PROXIES = "127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,192.168.40.49/32"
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
    """peer = socket remote address. Fails closed when neither header nor peer is trusted."""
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


# ---- HTTP -----------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "comics-display/1.0"

    def log_message(self, *a):  # quiet
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def _serve_frame(self, sid, ext):
        if not sid:
            return self._send(503, "no comic available", "text/plain")
        ppath, bpath = _pool_paths(sid)
        path = ppath if ext == "png" else bpath
        try:
            with open(path, "rb") as f:
                data = f.read()
        except Exception:  # noqa: BLE001
            return self._send(503, "frame missing", "text/plain")
        ctype = "image/png" if ext == "png" else "image/bmp"
        self._send(200, data, ctype, extra={"X-Comic-Source": sid})

    def _body_json(self):
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if n < 0 or n > MAX_BODY:
            raise ValueError("body too large")
        if not n:
            return {}
        try:
            obj = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    # -- routing --
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/whoami":
            return self._json(200, auth_context(self.headers, self.client_address[0]))
        if path == "/":
            return self._send(200, PAGE_HTML, "text/html; charset=utf-8")
        if path in ("/current.png", "/current.bmp"):
            return self._serve_frame(current_id(), path.rsplit(".", 1)[1])
        if path in ("/next.png", "/next.bmp"):
            return self._serve_frame(advance(), path.rsplit(".", 1)[1])
        if path == "/api/state":
            return self._json(200, self._state_obj())
        if path.startswith("/preview/"):
            sid = path[len("/preview/"):].rsplit(".", 1)[0]
            return self._serve_frame(sid if _has_frame(sid) else None, "png")
        return self._send(404, "not found", "text/plain")

    def do_POST(self):
        if is_forbidden_write("POST", self.headers, self.client_address[0]):
            return self._json(403, {"ok": False, "error": "admin required"})
        if not is_json_request(self.headers):
            return self._json(415, {"ok": False, "error": "Content-Type must be application/json"})
        try:
            body = self._body_json()
        except ValueError as e:
            return self._json(413, {"ok": False, "error": str(e)})
        path = urlsplit(self.path).path
        if path == "/api/sources":
            return self._add_source(body)
        if path == "/api/next":
            advance()
            return self._json(200, self._state_obj())
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "sources":
            sid, action = parts[2], parts[3]
            if action == "toggle":
                return self._toggle(sid)
            if action == "refresh":
                return self._refresh(sid)
        return self._send(404, "not found", "text/plain")

    def do_DELETE(self):
        if is_forbidden_write("DELETE", self.headers, self.client_address[0]):
            return self._json(403, {"ok": False, "error": "admin required"})
        parts = urlsplit(self.path).path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "sources":
            return self._delete(parts[2])
        return self._send(404, "not found", "text/plain")

    # -- api impl --
    def _state_obj(self):
        with _LOCK:
            srcs = []
            for s in _SOURCES:
                m = _META.get(s["id"], {})
                srcs.append({**s, "status": {
                    "ok": m.get("ok"), "error": m.get("error"),
                    "fetched_at": m.get("fetched_at"),
                    "palette_used": m.get("palette_used"),
                    "has_frame": _has_frame(s["id"]),
                }})
            return {"current": _STATE.get("current"),
                    "auto_advance_sec": AUTO_ADVANCE_SEC,
                    "refresh_sec": REFRESH_SEC,
                    "sources": srcs}

    def _add_source(self, body):
        t = (body.get("type") or "").strip()
        name = (body.get("name") or "").strip()
        palette = (body.get("palette") or "auto").strip()
        if t not in FETCHERS:
            return self._json(400, {"error": "type must be one of %s"
                                    % ", ".join(FETCHERS)})
        if not name:
            return self._json(400, {"error": "name required"})
        if palette not in _ALLOWED_PALETTES:
            return self._json(400, {"error": "palette must be auto, color, or mono"})
        mode = (body.get("mode") or "").strip()
        if mode and mode not in _ALLOWED_MODES:
            return self._json(400, {"error": "mode must be random or latest"})
        extra_fields = {}
        if mode:
            extra_fields["mode"] = mode
        if t == "gocomics":
            slug = (body.get("slug") or "").strip()
            if not _SLUG_RE.match(slug):
                return self._json(400, {"error": "invalid gocomics slug"})
            extra_fields["slug"] = slug
        elif t in ("ogimage", "image"):
            raw_url = (body.get("url") or "").strip()
            try:
                extra_fields["url"] = _validate_public_url(raw_url)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
        # Derive a stable id from the name; ensure uniqueness.
        base = "".join(c.lower() if c.isalnum() else "-" for c in name).strip("-") or "src"
        with _LOCK:
            sid, i = base, 1
            existing = {s["id"] for s in _SOURCES}
            while sid in existing:
                i += 1
                sid = "%s-%d" % (base, i)
            src = {"id": sid, "name": name, "type": t,
                   "palette": palette,
                   "enabled": bool(body.get("enabled", True)),
                   **extra_fields}
            _SOURCES.append(src)
            _save_sources()
        # Kick an immediate fetch so the UI shows a result fast.
        threading.Thread(target=fetch_source, args=(src,),
                         kwargs={"force": True}, daemon=True).start()
        return self._json(200, {"ok": True, "id": sid})

    def _find(self, sid):
        for s in _SOURCES:
            if s["id"] == sid:
                return s
        return None

    def _toggle(self, sid):
        with _LOCK:
            s = self._find(sid)
            if not s:
                return self._json(404, {"error": "no such source"})
            s["enabled"] = not s.get("enabled")
            _save_sources()
        return self._json(200, {"ok": True, "enabled": s["enabled"]})

    def _refresh(self, sid):
        s = self._find(sid)
        if not s:
            return self._json(404, {"error": "no such source"})
        ok = fetch_source(s, force=True)
        return self._json(200, {"ok": ok, "status": _META.get(sid, {})})

    def _delete(self, sid):
        with _LOCK:
            s = self._find(sid)
            if not s:
                return self._json(404, {"error": "no such source"})
            _SOURCES.remove(s)
            _META.pop(sid, None)
            for p in _pool_paths(sid):
                try:
                    os.remove(p)
                except OSError:
                    pass
            if _STATE.get("current") == sid:
                _STATE["current"] = None
            _save_sources()
            _save_state()
        return self._json(200, {"ok": True})


# ---- Web UI ---------------------------------------------------------------
PAGE_HTML = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>comics-display</title><style>
:root{color-scheme:dark}
body{margin:0;font:15px/1.5 system-ui,sans-serif;background:#121212;color:#e6e6e6}
header{padding:16px 20px;background:#1c1c1e;border-bottom:1px solid #2c2c2e}
h1{margin:0;font-size:19px}h1 small{color:#8e8e93;font-weight:400;font-size:13px}
main{max-width:920px;margin:0 auto;padding:20px}
.preview{background:#000;border:1px solid #2c2c2e;border-radius:10px;padding:10px;text-align:center;margin-bottom:20px}
.preview img{max-width:100%;image-rendering:pixelated;border-radius:4px}
.bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}
button{background:#0a84ff;color:#fff;border:0;border-radius:8px;padding:8px 14px;font-size:14px;cursor:pointer}
button.sec{background:#2c2c2e}button.warn{background:#5c1f1f}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:9px 8px;border-bottom:1px solid #262628;font-size:14px;vertical-align:middle}
th{color:#8e8e93;font-weight:500}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}
.ok{background:#30d158}.bad{background:#ff453a}.off{background:#48484a}
.muted{color:#8e8e93;font-size:12px}
.add{background:#1c1c1e;border:1px solid #2c2c2e;border-radius:10px;padding:16px;margin-top:22px}
.add h2{margin:0 0 12px;font-size:16px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:end;margin-bottom:10px}
label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:#8e8e93}
input,select{background:#2c2c2e;color:#fff;border:1px solid #3a3a3c;border-radius:7px;padding:8px;font-size:14px;min-width:150px}
code{background:#2c2c2e;padding:1px 5px;border-radius:4px;font-size:12px}
</style></head><body>
<header><h1>comics-display <small>&nbsp;reTerminal E1002 &middot; 800&times;480 &middot; Spectra&nbsp;6</small></h1></header>
<main>
<div class=preview>
  <img id=pv alt="current comic" src="/current.png">
  <div class=bar>
    <button onclick="next()">Next &rarr;</button>
    <button class=sec onclick="load()">Reload preview</button>
    <span class=muted id=curlbl></span>
    <span class=muted style=margin-left:auto>device URL: <code id=devurl></code></span>
  </div>
</div>

<table><thead><tr><th>Source</th><th>Type</th><th>Palette</th><th>Status</th><th></th></tr></thead>
<tbody id=rows></tbody></table>

<div class=add>
  <h2>Add a source</h2>
  <div class=row>
    <label>Name<input id=n placeholder="e.g. Garfield"></label>
    <label>Type<select id=t onchange="hint()">
      <option value=xkcd>xkcd (API)</option>
      <option value=gocomics>gocomics (slug)</option>
      <option value=farside>farside (daily dose)</option>
      <option value=ogimage>og:image (any page URL)</option>
      <option value=image>image (direct URL)</option>
    </select></label>
    <label>Palette<select id=p>
      <option value=auto>auto</option><option value=color>color</option><option value=mono>mono</option>
    </select></label>
    <label id=argwrap>Argument<input id=arg placeholder="slug or URL"></label>
    <button onclick="add()">Add</button>
  </div>
  <div class=muted id=hint></div>
</div>
</main>
<script>
const $=s=>document.querySelector(s);
function esc(s){return String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
function fmtAge(t){if(!t)return"never";const s=Math.floor(Date.now()/1000)-t;
 if(s<90)return s+"s ago";if(s<5400)return Math.floor(s/60)+"m ago";
 if(s<172800)return Math.floor(s/3600)+"h ago";return Math.floor(s/86400)+"d ago";}
function load(){$("#pv").src="/current.png?"+Date.now();
 $("#devurl").textContent=location.origin+"/next.png";
 fetch("/api/state").then(r=>r.json()).then(render);}
function render(st){
 $("#curlbl").textContent=st.current?("showing: "+st.current):"no comic ready";
 const rows=st.sources.map(s=>{
  const m=s.status||{};
  const cls=!s.enabled?"off":(m.ok?"ok":"bad");
  const stat=!s.enabled?"disabled":(m.ok?("ok &middot; "+fmtAge(m.fetched_at)+(m.palette_used?(" &middot; "+esc(m.palette_used)):"")):
    ('<span title="'+esc(m.error||"")+'">error</span>'+(m.has_frame?" (using last good)":"")));
  const arg=s.slug||s.url||s.mode||"";
  const id=esc(s.id);
  return `<tr><td><span class="dot ${cls}"></span>${esc(s.name)}${arg?` <span class=muted>${esc(arg)}</span>`:""}</td>
   <td>${esc(s.type)}</td><td>${esc(s.palette||"auto")}</td><td class=muted>${stat}</td>
   <td style=white-space:nowrap>
    <button class=sec onclick="ref('${id}')">Refresh</button>
    <button class=sec onclick="tog('${id}')">${s.enabled?"Disable":"Enable"}</button>
    <button class=warn onclick="del('${id}')">Drop</button></td></tr>`;
 }).join("");
 $("#rows").innerHTML=rows||"<tr><td colspan=5 class=muted>no sources yet</td></tr>";
}
function next(){fetch("/api/next",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}).then(load);}
function tog(id){fetch("/api/sources/"+encodeURIComponent(id)+"/toggle",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}).then(load);}
function ref(id){fetch("/api/sources/"+encodeURIComponent(id)+"/refresh",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}).then(load);}
function del(id){if(confirm("Drop this source?"))fetch("/api/sources/"+encodeURIComponent(id),{method:"DELETE"}).then(load);}
function hint(){const t=$("#t").value;const w=$("#argwrap"),h=$("#hint");
 if(t=="gocomics"){w.style.display="";$("#arg").placeholder="slug (e.g. calvinandhobbes, garfield, peanuts)";
   h.innerHTML="GoComics URL slug — the bit after gocomics.com/. Pulls today's strip.";}
 else if(t=="ogimage"||t=="image"){w.style.display="";$("#arg").placeholder="https://…";
   h.innerHTML=t=="ogimage"?"Any comic page URL; uses its og:image (works for most sites).":"A direct link to an image file.";}
 else{w.style.display="none";h.innerHTML=t=="xkcd"?"Random XKCD via its JSON API — no argument needed.":"The Far Side daily dose homepage — no argument needed.";}}
function add(){const t=$("#t").value,body={name:$("#n").value,type:t,palette:$("#p").value};
 const a=$("#arg").value.trim();
 if(t=="gocomics")body.slug=a;else if(t=="ogimage"||t=="image")body.url=a;
 fetch("/api/sources",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})
  .then(r=>r.json()).then(j=>{if(j.error)alert(j.error);else{$("#n").value="";$("#arg").value="";setTimeout(load,600);}});}
hint();load();setInterval(load,15000);
</script></body></html>"""


# ---- Bootstrap ------------------------------------------------------------
def _bootstrap():
    os.makedirs(POOL_DIR, exist_ok=True)
    global _SOURCES, _STATE
    if os.path.exists(SOURCES_PATH):
        _SOURCES = _load_json(SOURCES_PATH, {"sources": []}).get("sources", [])
    else:
        _SOURCES = [dict(s) for s in DEFAULT_SOURCES]
        _save_sources()
    _STATE.update(_load_json(STATE_PATH, {}))
    _STATE.setdefault("current", None)


def main():
    _bootstrap()
    threading.Thread(target=scraper_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("comics-display on :%d  data=%s  panel=%dx%d" % (PORT, DATA_DIR, W, H),
          flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
