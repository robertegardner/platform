#!/usr/bin/env python3
"""goes_gallery.py — browsable GOES archive + the weather2 headline API (goes.rg2.io).

The GOES Pi (goes.srvr) decodes GOES-19 HRIT live with SatDump and this rack LXC
rsync-pulls the image products into GOES_ARCHIVE_DIR. This service:

  * serves a browsable gallery of recent captures (Full Disk + the two roaming
    Mesoscale sectors), grouped by sector, newest first, with cached thumbnails;
  * serves /api/goes/latest — the single "current local image" the weather2
    widget (tools/goes-embed.html) embeds. GOES-19 HRIT emits only Full Disk +
    two Mesoscale sectors (no fixed CONUS), and the mesoscale floaters roam, so
    the headline is normally the Full Disk **cropped** to a fixed Cape-Girardeau
    box (GOES is geostationary, so the crop is constant), and falls back to a
    Mesoscale sector only when one is actually parked over the local area.

The cropped headline defaults to the Clean Longwave IR composite — it carries
cloud structure day AND night (False Color is a daytime-only visible product,
black at the local pre-dawn hours).

Stdlib + Pillow (crop/thumbnail) + cbor2 (read SatDump's projection_cfg to place
the mesoscale sectors). All read-only; pruning is a separate systemd timer.

Env: GOES_PORT (8095), GOES_ARCHIVE_DIR (/var/lib/goes-archive), GOES_SAT
     (GOES-19), GOES_PREFERRED_COMPOSITE (abi_rgb_Clean_Longwave_IR_Window_Band),
     GOES_CROP_BOX ("left,top,right,bottom" px in the 5424² full disk),
     GOES_HOME_LAT/LON (Cape Girardeau), GOES_LOCAL_SCAN_WINDOW ("dx,dy" rad —
     how close a mesoscale centre must be to home to win the headline),
     GOES_MESO_MAX_AGE_SEC (1800), GOES_PUBLIC_BASE (e.g. https://goes.rg2.io for
     absolute image URLs in the embed), GOES_INDEX_TTL (30).
"""
import calendar
import json
import math
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote

from PIL import Image, ImageDraw, ImageFont

try:
    import cbor2
except ImportError:                       # mesoscale fallback degrades to crop-only
    cbor2 = None

try:
    import numpy as np
except ImportError:                       # wxlayer warps degrade to unavailable
    np = None

PORT = int(os.environ.get("GOES_PORT", "8095"))
ARCHIVE = os.environ.get("GOES_ARCHIVE_DIR", "/var/lib/goes-archive")
SAT = os.environ.get("GOES_SAT", "GOES-19")
IMAGES_ROOT = os.path.join(ARCHIVE, "IMAGES", SAT)
DERIVED = os.environ.get("GOES_DERIVED_DIR", os.path.join(ARCHIVE, "derived"))
PREFERRED = os.environ.get("GOES_PREFERRED_COMPOSITE",
                           "abi_rgb_Clean_Longwave_IR_Window_Band")
# Headline prefers the visible-based False Color by DAY and falls back to the
# IR PREFERRED when the Cape crop is dark (False Color goes black at night —
# a luminance check beats sun-angle math and self-corrects at dusk/dawn).
DAY_PREFERRED = os.environ.get("GOES_HEADLINE_DAY_COMPOSITE",
                               "abi_rgb_ABI_False_Color")
DARK_MEAN = float(os.environ.get("GOES_HEADLINE_DARK_MEAN", "16"))
# GeoColor is a CIRA product built from GRB-only bands (1 + 3 + the night
# blend) that HRIT simply does not carry — the ONE gallery item fetched from
# the internet (NOAA STAR CDN), and it is labeled as such in the UI.
# The FULL-RES (5424²) disk is fetched so the Cape view can crop it with the
# SAME fixed-grid CROP_BOX the self-received headline uses; CONUS comes as the
# CDN's dedicated sector (better than cropping the disk). Display copies are
# downscaled server-side so the tile never ships a 5 MB JPEG.
GEOCOLOR_FULL_URL = os.environ.get(
    "GOES_GEOCOLOR_FULL_URL",
    "https://cdn.star.nesdis.noaa.gov/GOES19/ABI/FD/GEOCOLOR/5424x5424.jpg")
GEOCOLOR_CONUS_URL = os.environ.get(
    "GOES_GEOCOLOR_CONUS_URL",
    "https://cdn.star.nesdis.noaa.gov/GOES19/ABI/CONUS/GEOCOLOR/2500x1500.jpg")
GEOCOLOR_REFRESH_S = int(os.environ.get("GOES_GEOCOLOR_REFRESH_S", "600"))
GEOCOLOR_DIR = os.path.join(DERIVED, "internet")
GEOCOLOR_PATH = os.path.join(GEOCOLOR_DIR, "geocolor_fd.jpg")          # display-sized disk
GEOCOLOR_CAPE_PATH = os.path.join(GEOCOLOR_DIR, "geocolor_cape.jpg")   # headline-geometry crop
GEOCOLOR_CONUS_PATH = os.path.join(GEOCOLOR_DIR, "geocolor_conus.jpg")
CROP_BOX = tuple(int(x) for x in
                 os.environ.get("GOES_CROP_BOX", "1878,758,2321,1000").split(","))
# Viewer zoom views (the dialog's Full/CONUS/Local pills, mirroring the GeoColor
# inset): pixel boxes on the 5424² fixed-grid full disk, scaled fractionally to
# each image's real size (L2 full-disk products render smaller). "local" is the
# headline Cape box; "conus" is lat 23–51 / lon −127…−65 projected through the
# GOES-East geos math (+12 px margin) — GOES is geostationary, so both are constant.
VIEW_REF = 5424.0
VIEW_BOXES = {
    "local": CROP_BOX,
    "conus": tuple(int(x) for x in os.environ.get(
        "GOES_VIEW_CONUS_BOX", "570,402,3223,1578").split(",")),
}
HOME_LAT = float(os.environ.get("GOES_HOME_LAT", "37.30"))
HOME_LON = float(os.environ.get("GOES_HOME_LON", "-89.52"))
# wxlayer (the radar app's satellite overlays): each frame is warped from the
# geos fixed grid into a FIXED web-mercator window and served as an RGBA WebP
# the Leaflet client drapes with L.imageOverlay. Output rows are equal-spaced
# in MERCATOR Y (not latitude), so Leaflet's linear stretch between the corner
# bounds is exact. Window: s,w,n,e degrees.
WXLAYER_W = int(os.environ.get("GOES_WXLAYER_W", "2048"))
_wxb = os.environ.get("GOES_WXLAYER_BOUNDS", "21,-130,52,-60").split(",")
WXL_S, WXL_WEST, WXL_N, WXL_EAST = (float(x) for x in _wxb)
WXLAYER_FRAMES = int(os.environ.get("GOES_WXLAYER_FRAMES", "8"))
GEOCOLOR_FULLRES_PATH = os.path.join(GEOCOLOR_DIR, "geocolor_fd_full.jpg")
_win = os.environ.get("GOES_LOCAL_SCAN_WINDOW", "0.020,0.020").split(",")
LOCAL_DX, LOCAL_DY = float(_win[0]), float(_win[-1])
MESO_MAX_AGE = int(os.environ.get("GOES_MESO_MAX_AGE_SEC", "1800"))
# Headline (weather2 embed): default to the fixed Cape-cropped Full Disk. Set
# GOES_HEADLINE_PREFER_MESO=1 to instead show a fresh mesoscale when one is parked
# over the local area (the old default — disabled because the roaming sectors are
# hard to place at a glance).
HEADLINE_PREFER_MESO = os.environ.get("GOES_HEADLINE_PREFER_MESO", "0") == "1"
PUBLIC_BASE = os.environ.get("GOES_PUBLIC_BASE", "").rstrip("/")
INDEX_TTL = int(os.environ.get("GOES_INDEX_TTL", "30"))
THUMB_W = int(os.environ.get("GOES_THUMB_W", "340"))
# Full-res source PNGs are huge (Full Disk 5424² ≈ 23 MB). The viewer serves a
# downscaled JPEG "preview" (≈0.6 MB) instead; a "full resolution" link still
# points at the raw PNG. Thumbs + previews are JPEG and pre-generated in the
# background so nothing is decoded on-demand.
PREVIEW_W = int(os.environ.get("GOES_PREVIEW_W", "2048"))
JPEG_Q = int(os.environ.get("GOES_JPEG_Q", "82"))
PREGEN_INTERVAL = int(os.environ.get("GOES_PREGEN_INTERVAL", "45"))
# Map overlay (drawn rack-side via the GOES projection — SatDump only ships
# coastline/country shapefiles, not US state lines). On for the headline by default.
OVERLAY_ON = os.environ.get("GOES_OVERLAY", "1") == "1"
STATES_GEOJSON = os.environ.get("GOES_STATES_GEOJSON", "/opt/goes-archive/us_states.geojson")
HOME_LABEL = os.environ.get("GOES_HOME_LABEL", "Cape Girardeau")

# A timestamped capture dir, e.g. "2026-06-29_11-30-21" (UTC, matches the Z files).
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")


def log(msg):
    print(msg, flush=True)


# ---- GOES-R ABI fixed-grid geostationary projection (PUG vol.3) -------------
# Forward: geodetic lat/lon -> satellite scan angles (x=E/W, y=N/S) in radians.
# We compare *scan angles* directly (home vs a mesoscale centre) for the locality
# test, so no inverse projection is needed. lon0 is the sub-satellite longitude
# from SatDump's projection_cfg (-75.0 for GOES-East).
R_EQ = 6378137.0
R_POL = 6356752.31414
H = 42164160.0                            # altitude + r_eq (PUG perspective point)
E2 = 1.0 - (R_POL ** 2) / (R_EQ ** 2)


def latlon_to_scan(lat_deg, lon_deg, lon0_deg=-75.0):
    """(lat, lon) degrees -> (x, y) scan angle radians, or None if off the disk."""
    phi = math.radians(lat_deg)
    lam = math.radians(lon_deg)
    lam0 = math.radians(lon0_deg)
    phi_c = math.atan((R_POL ** 2 / R_EQ ** 2) * math.tan(phi))
    rc = R_POL / math.sqrt(1.0 - E2 * math.cos(phi_c) ** 2)
    sx = H - rc * math.cos(phi_c) * math.cos(lam - lam0)
    sy = -rc * math.cos(phi_c) * math.sin(lam - lam0)
    sz = rc * math.sin(phi_c)
    # Visibility: the point must be on the near face of the geoid.
    if H * (H - sx) < sy * sy + (R_EQ ** 2 / R_POL ** 2) * sz * sz:
        return None
    y = math.atan(sz / sx)
    x = math.asin(-sy / math.sqrt(sx * sx + sy * sy + sz * sz))
    return x, y


def proj_center_scan(cfg):
    """Centre scan angle (x, y) of a SatDump geos projection_cfg, or None.

    SatDump stores projected metres: X = offset_x + col*scalar_x (and Y likewise),
    where X = scan_angle * altitude. The image centre is at (width/2, height/2).
    """
    try:
        if cfg.get("type") != "geos":
            return None
        alt = float(cfg["altitude"])
        cx = float(cfg["offset_x"]) + (float(cfg["width"]) / 2.0) * float(cfg["scalar_x"])
        cy = float(cfg["offset_y"]) + (float(cfg["height"]) / 2.0) * float(cfg["scalar_y"])
        return cx / alt, cy / alt
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


HOME_SCAN = latlon_to_scan(HOME_LAT, HOME_LON)    # computed once at boot


def read_projection(capture_dir):
    """projection_cfg dict from a capture's product.cbor, or None."""
    if cbor2 is None:
        return None
    pc = os.path.join(capture_dir, "product.cbor")
    try:
        with open(pc, "rb") as f:
            return cbor2.load(f).get("projection_cfg")
    except (OSError, ValueError, KeyError):
        return None


def mesoscale_is_local(capture_dir):
    """True if this mesoscale sector's centre sits within the home scan window."""
    if HOME_SCAN is None:
        return False
    cfg = read_projection(capture_dir)
    c = proj_center_scan(cfg) if cfg else None
    if not c:
        return False
    return abs(c[0] - HOME_SCAN[0]) <= LOCAL_DX and abs(c[1] - HOME_SCAN[1]) <= LOCAL_DY


# ---- map overlay (state lines, cities, home marker) ------------------------
# Curated regional cities (name, lat, lon); only those landing in-frame are drawn.
CITIES = [
    ("St. Louis", 38.63, -90.20), ("Memphis", 35.15, -90.05),
    ("Nashville", 36.16, -86.78), ("Louisville", 38.25, -85.76),
    ("Little Rock", 34.74, -92.29), ("Kansas City", 39.10, -94.58),
    ("Springfield MO", 37.21, -93.29), ("Evansville", 37.97, -87.57),
    ("Paducah", 37.08, -88.60), ("Indianapolis", 39.77, -86.16),
    ("Chicago", 41.88, -87.63), ("Tulsa", 36.15, -95.99),
]
COL_STATE = (255, 214, 64)      # amber state lines
COL_CITY = (245, 245, 245)
COL_HOME = (255, 70, 70)
_STATES = {"rings": None}


def _state_rings():
    """US state boundary rings as [(lon,lat),...], loaded once from the GeoJSON."""
    if _STATES["rings"] is None:
        rings = []
        try:
            with open(STATES_GEOJSON) as f:
                gj = json.load(f)
            for feat in gj.get("features", []):
                g = feat.get("geometry") or {}
                cs = g.get("coordinates") or []
                polys = cs if g.get("type") == "MultiPolygon" else (
                    [cs] if g.get("type") == "Polygon" else [])
                for poly in polys:
                    for ring in poly:
                        rings.append([(pt[0], pt[1]) for pt in ring])
        except (OSError, ValueError, KeyError, TypeError) as e:
            log(f"states geojson load failed ({STATES_GEOJSON}): {e}")
            rings = []
        _STATES["rings"] = rings
    return _STATES["rings"]


def projector(cfg):
    """f(lat,lon)->(col,row) in the cfg image's pixel grid (None off-disk).

    Inverts SatDump's geos projection_cfg: col=(x*alt-offset_x)/scalar_x (x = scan
    angle from latlon_to_scan). Validated against Cape's known full-disk pixel.
    """
    try:
        alt = float(cfg["altitude"]); ox = float(cfg["offset_x"]); oy = float(cfg["offset_y"])
        sx = float(cfg["scalar_x"]); sy = float(cfg["scalar_y"]); lon0 = float(cfg.get("lon0", -75.0))
    except (KeyError, TypeError, ValueError):
        return None

    def f(lat, lon):
        s = latlon_to_scan(lat, lon, lon0)
        if not s:
            return None
        return (s[0] * alt - ox) / sx, (s[1] * alt - oy) / sy
    return f


def draw_overlay(img, cfg, ox=0, oy=0, layers=("states", "cities", "home")):
    """Draw map overlays onto a PIL image. cfg = the SOURCE image's projection_cfg;
    (ox,oy) = the source-pixel origin if img is a crop of that source (else 0,0)."""
    proj = projector(cfg)
    if not proj:
        return img.convert("RGB")
    im = img.convert("RGB")
    d = ImageDraw.Draw(im)
    W, H = im.size
    lw = max(1, round(W / 1200))
    fsize = max(11, round(W / 90))
    try:
        font = ImageFont.load_default(size=fsize)
    except TypeError:                       # older Pillow: fixed-size default only
        font = ImageFont.load_default()

    def px(lat, lon):
        p = proj(lat, lon)
        return (p[0] - ox, p[1] - oy) if p else None

    if "states" in layers:
        for ring in _state_rings():
            seg = []
            for lon, lat in ring:
                p = px(lat, lon)
                if p and -W < p[0] < 2 * W and -H < p[1] < 2 * H:
                    seg.append(p)
                elif len(seg) > 1:          # break the polyline at off-frame points
                    d.line(seg, fill=COL_STATE, width=lw); seg = []
                else:
                    seg = []
            if len(seg) > 1:
                d.line(seg, fill=COL_STATE, width=lw)
    if "cities" in layers:
        r = max(2, lw + 1)
        for name, lat, lon in CITIES:
            p = px(lat, lon)
            if not p or not (0 <= p[0] < W and 0 <= p[1] < H):
                continue
            x, y = p
            d.ellipse([x - r, y - r, x + r, y + r], fill=COL_CITY, outline=(0, 0, 0))
            d.text((x + r + 2, y - fsize // 2), name, fill=COL_CITY, font=font,
                   stroke_width=1, stroke_fill=(0, 0, 0))
    if "home" in layers:
        p = px(HOME_LAT, HOME_LON)
        if p and 0 <= p[0] < W and 0 <= p[1] < H:
            x, y = p
            r = max(5, lw + 4)
            d.ellipse([x - r, y - r, x + r, y + r], outline=COL_HOME, width=lw + 1)
            d.line([x - r - 3, y, x + r + 3, y], fill=COL_HOME, width=lw)
            d.line([x, y - r - 3, x, y + r + 3], fill=COL_HOME, width=lw)
            d.text((x + r + 4, y - fsize), HOME_LABEL, fill=COL_HOME, font=font,
                   stroke_width=1, stroke_fill=(0, 0, 0))
    return im


def _ensure_overlay(relpath, layers=("states", "cities", "home")):
    """Overlay a full archive image (no crop); cache under derived/overlay/.
    Returns the cached relpath, or None (caller falls back to the raw image)."""
    src = _safe_path(relpath)
    if not src:
        return None
    cfg = read_projection(os.path.dirname(src))
    if not cfg:
        return None
    out = os.path.join(DERIVED, "overlay", relpath)
    try:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
            return os.path.relpath(out, ARCHIVE)
        with _GEN_SEM:                       # bound concurrent 5424² decodes
            if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
                return os.path.relpath(out, ARCHIVE)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with Image.open(src) as im:
                draw_overlay(im, cfg, 0, 0, layers).save(out)
        return os.path.relpath(out, ARCHIVE)
    except (OSError, ValueError) as e:
        log(f"overlay failed {src}: {e}")
        return None


# ---- archive index ---------------------------------------------------------
_INDEX = {"captures": [], "scanned": 0.0, "src_mtime": -1.0}
_ILOCK = threading.Lock()

# Cap concurrent heavy image generation. ThreadingHTTPServer has no thread limit,
# so a stampede of thumb/preview/anim requests (each decoding a ~88 MB Full-Disk
# PNG or stacking N frames) can exhaust the LXC's RAM and OOM the container. This
# bounds peak memory to ~N concurrent decodes regardless of request volume.
_GEN_SEM = threading.BoundedSemaphore(int(os.environ.get("GOES_GEN_CONCURRENCY", "2")))


def _dir_unix(name):
    """'2026-06-29_11-30-21' (UTC) -> unix seconds, or None."""
    try:
        dt = datetime.strptime(name, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _product_label(name):
    """L2 product filename -> human label, e.g.
    'abi_rgb_AWG_Cloud_Height_Algorithm_(ACHA).png' -> 'AWG Cloud Height Algorithm (ACHA)'."""
    n = (name or "").rsplit("/", 1)[-1]
    for suf in ("_map.png", ".png"):
        if n.endswith(suf):
            n = n[: -len(suf)]
    if n.startswith("abi_rgb_"):
        n = n[len("abi_rgb_"):]
    return n.replace("_", " ").strip() or "product"


def _group_for(kind, sat, sector, preferred):
    """The browse-tab label for a capture. GOES-19 imagery keeps its plain sector
    names (the primary feed); other satellites and L2 products are prefixed so they
    sort into their own tabs."""
    if kind == "L2":
        return "L2 · " + _product_label(preferred)
    if sat == "GOES-19":
        return sector
    if sat in ("NWS", "Unknown"):
        return sat
    return f"{sat} · {sector}"


def _scan_archive():
    """Walk IMAGES/<sat>/<sector>/<ts>/ AND L2/<sat>/<sector>/<ts>/ -> capture
    records (newest first). Multi-satellite (GOES-19 East, GOES-18 West rebroadcast,
    NWS, Unknown) + L2 derived products. OSError-tolerant (in-flight rsync)."""
    caps = []
    for kind in ("IMAGES", "L2"):
        base = os.path.join(ARCHIVE, kind)
        try:
            sats = [e for e in os.scandir(base) if e.is_dir()]
        except OSError:
            continue
        for sat in sats:
            try:
                sectors = [e for e in os.scandir(sat.path) if e.is_dir()]
            except OSError:
                continue
            for sec in sectors:
                try:
                    tsdirs = [e for e in os.scandir(sec.path) if e.is_dir() and TS_RE.match(e.name)]
                except OSError:
                    continue
                for td in tsdirs:
                    ts = _dir_unix(td.name)
                    if ts is None:
                        continue
                    try:
                        pngs = [e.name for e in os.scandir(td.path)
                                if e.is_file() and e.name.endswith(".png")
                                and not e.name.endswith("_map.png")]
                    except OSError:
                        continue
                    if not pngs:
                        continue
                    composites = sorted(n for n in pngs if n.startswith("abi_rgb_"))
                    bands = sorted(n for n in pngs if not n.startswith("abi_rgb_"))
                    pref = ((PREFERRED + ".png") if (PREFERRED + ".png") in pngs
                            else (composites[0] if composites else bands[0]))
                    caps.append({
                        "id": f"{kind}/{sat.name}/{sec.name}/{td.name}".replace(" ", "_"),
                        "kind": kind,
                        "satellite": sat.name,
                        "sector": sec.name,
                        "group": _group_for(kind, sat.name, sec.name, pref),
                        "timestamp": ts,
                        "dir": os.path.relpath(td.path, ARCHIVE),
                        "composites": composites,
                        "bands": bands,
                        "preferred": pref,
                    })
    caps.sort(key=lambda c: c["timestamp"], reverse=True)
    return caps


def get_index(force=False):
    """Cached archive index; rescans on TTL expiry or when IMAGES/L2 mtime changed."""
    now = time.time()
    src_mtime = 0.0
    for k in ("IMAGES", "L2"):
        try:
            src_mtime += os.stat(os.path.join(ARCHIVE, k)).st_mtime
        except OSError:
            pass
    with _ILOCK:
        fresh = (now - _INDEX["scanned"] < INDEX_TTL) and _INDEX["src_mtime"] == src_mtime
        if fresh and not force:
            return _INDEX["captures"]
    caps = _scan_archive()                        # scan outside the lock
    with _ILOCK:
        _INDEX["captures"] = caps
        _INDEX["scanned"] = now
        _INDEX["src_mtime"] = src_mtime
        return caps


def latest_in(sector, caps, sat="GOES-19"):
    for c in caps:                                # caps already newest-first
        if c["sector"] == sector and c["satellite"] == sat:
            return c
    return None


# ---- headline (the weather2 image) -----------------------------------------
def _ensure_crop(capture, composite):
    """Crop a Full Disk composite to the Cape box (+ overlay if on); cache under
    DERIVED. Returns relpath."""
    src = os.path.join(ARCHIVE, capture["dir"], composite)
    out_dir = os.path.join(DERIVED, capture["dir"])
    suffix = "__cape_ov.png" if OVERLAY_ON else "__cape.png"
    out = os.path.join(out_dir, composite.replace(".png", suffix))
    rel = os.path.relpath(out, ARCHIVE)
    try:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
            return rel
        with _GEN_SEM:                       # bound concurrent 5424² decodes
            if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
                return rel                   # built by another thread while we waited
            os.makedirs(out_dir, exist_ok=True)
            with Image.open(src) as im:
                crop = im.crop(CROP_BOX)
                if OVERLAY_ON:
                    cfg = read_projection(os.path.join(ARCHIVE, capture["dir"]))
                    if cfg:
                        crop = draw_overlay(crop, cfg, CROP_BOX[0], CROP_BOX[1])
                crop.save(out)
        return rel
    except (OSError, ValueError) as e:
        log(f"crop failed {src}: {e}")
        return None


def _image_url(relpath):
    # quote() keeps "/" safe; this encodes the spaces in sector names ("Full Disk").
    u = "/api/goes/image/" + quote(relpath.replace(os.sep, "/"))
    return (PUBLIC_BASE + u) if PUBLIC_BASE else u


def _crop_is_dark(relpath):
    """True if a (small) crop image is essentially black — nighttime for a
    visible-band composite. Errs dark on any problem so the IR fallback wins."""
    p = _safe_path(relpath)
    if not p:
        return True
    try:
        from PIL import ImageStat
        with Image.open(p) as im:
            im.thumbnail((64, 64))
            return ImageStat.Stat(im.convert("L")).mean[0] < DARK_MEAN
    except (OSError, ValueError):
        return True


def headline():
    """The current local image: the Cape-cropped Full Disk by default (a fixed,
    clearly-local zoom). Optionally a fresh local mesoscale when GOES_HEADLINE_PREFER_MESO
    is set. Returns a JSON-able dict (or {} if the archive is empty)."""
    caps = get_index()
    if not caps:
        return {}
    now = time.time()
    # 1) OPTIONALLY prefer a fresh mesoscale sector parked over the local area. Off
    #    by default: the mesoscale floaters roam, so it's hard to tell where they're
    #    aimed — the fixed Cape crop (#2) is the clearer, consistent local view.
    if HEADLINE_PREFER_MESO:
        for sector in ("Mesoscale 1", "Mesoscale 2"):
            m = latest_in(sector, caps)
            if not m or (now - m["timestamp"]) > MESO_MAX_AGE:
                continue
            cap_dir = os.path.join(ARCHIVE, m["dir"])
            if mesoscale_is_local(cap_dir) and m["preferred"]:
                rel = os.path.join(m["dir"], m["preferred"])
                if OVERLAY_ON:
                    rel = _ensure_overlay(rel) or rel    # overlaid mesoscale, else raw
                return {"satellite": SAT, "sector": sector, "source": "mesoscale",
                        "composite": m["preferred"], "timestamp": m["timestamp"],
                        "age_sec": int(now - m["timestamp"]),
                        "image_url": _image_url(rel)}
    # 2) Default: the Cape-cropped ABI Full Disk (always covers home, day or night).
    #    Match the "Full Disk" GROUP, not the sector — L2 full-disk products share
    #    sector="Full Disk" and would otherwise win, giving a derived-product crop
    #    instead of the Clean Longwave IR satellite view.
    fd = next((c for c in caps if c.get("group") == "Full Disk"), None)
    if fd:
        ir = (PREFERRED + ".png") if (PREFERRED + ".png") in fd["composites"] \
            else (fd["composites"][0] if fd["composites"] else fd["preferred"])
        # Day preference: False Color when it actually has daylight, else IR.
        candidates = []
        if (DAY_PREFERRED + ".png") in fd["composites"]:
            candidates.append(DAY_PREFERRED + ".png")
        if ir and ir not in candidates:
            candidates.append(ir)
        for comp in candidates:
            rel = _ensure_crop(fd, comp)
            if not rel:
                continue
            if comp == DAY_PREFERRED + ".png" and _crop_is_dark(rel):
                continue                       # nighttime — fall through to IR
            return {"satellite": SAT, "sector": "Full Disk", "source": "fulldisk-crop",
                    "composite": comp, "timestamp": fd["timestamp"],
                    "age_sec": int(now - fd["timestamp"]),
                    "image_url": _image_url(rel)}
    # 3) Last resort: newest anything, uncropped.
    c = caps[0]
    if c["preferred"]:
        rel = os.path.join(c["dir"], c["preferred"])
        return {"satellite": SAT, "sector": c["sector"], "source": "raw",
                "composite": c["preferred"], "timestamp": c["timestamp"],
                "age_sec": int(now - c["timestamp"]), "image_url": _image_url(rel)}
    return {}


# ---- thumbnails ------------------------------------------------------------
def _scaled(relpath, maxdim, subdir):
    """Cached ≤maxdim JPEG of an archive image under derived/<subdir>/. Returns the
    absolute path, or None. Decoding the 5424² source is the cost (~1s), so these
    are cached and pre-generated (see _pregen_loop) — never made on the hot path
    if it can be helped."""
    src = _safe_path(relpath)
    if not src:
        return None
    out = os.path.join(DERIVED, subdir, relpath.replace(os.sep, "__") + ".jpg")
    try:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
            return out
        with _GEN_SEM:                       # bound concurrent 5424² decodes
            if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
                return out                   # built by another thread while we waited
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with Image.open(src) as im:
                im.thumbnail((maxdim, maxdim))
                im.convert("RGB").save(out, "JPEG", quality=JPEG_Q, optimize=True)
        return out
    except (OSError, ValueError) as e:
        log(f"scale failed {src}: {e}")
        return None


def ensure_thumb(relpath):
    """Cached JPEG grid thumbnail."""
    return _scaled(relpath, THUMB_W, "thumbs")


def ensure_preview(relpath):
    """Cached JPEG viewer preview (≤PREVIEW_W) — what the dialog shows by default
    instead of the 23 MB raw PNG."""
    return _scaled(relpath, PREVIEW_W, "preview")


def ensure_view(relpath, view, overlay=False):
    """Cached JPEG crop of a full-disk archive image to a named VIEW_BOXES box
    (scaled from the 5424² reference grid to the image's real size). The crop is
    NATIVE resolution — the whole point is local detail without shipping the raw
    PNG. Returns the cached absolute path, or None."""
    box = VIEW_BOXES.get(view)
    src = _safe_path(relpath)
    if not box or not src:
        return None
    out = os.path.join(DERIVED, "views", relpath.replace(os.sep, "__")
                       + "__" + view + ("_ov" if overlay else "") + ".jpg")
    try:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
            return out
        with _GEN_SEM:                       # bound concurrent 5424² decodes
            if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
                return out                   # built by another thread while we waited
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with Image.open(src) as im:
                fx, fy = im.width / VIEW_REF, im.height / VIEW_REF
                b = (max(0, int(box[0] * fx)), max(0, int(box[1] * fy)),
                     min(im.width, int(box[2] * fx)), min(im.height, int(box[3] * fy)))
                if b[2] - b[0] < 8 or b[3] - b[1] < 8:
                    return None              # image too small / box degenerate
                crop = im.crop(b)
                if overlay:
                    cfg = read_projection(os.path.dirname(src))
                    if cfg:
                        crop = draw_overlay(crop, cfg, b[0], b[1])
                crop.convert("RGB").save(out, "JPEG", quality=JPEG_Q, optimize=True)
        return out
    except (OSError, ValueError) as e:
        log(f"view crop failed {src}: {e}")
        return None


# ---- wxlayer: geos -> web-mercator warps (the radar app's satellite layers) --
def _merc_y(lat_deg):
    """Unit-sphere web-mercator y (R cancels — only ratios matter here)."""
    return math.log(math.tan(math.pi / 4.0 + math.radians(lat_deg) / 2.0))


def wxlayer_shape():
    """(W, H) of the fixed output window; H preserves the mercator aspect."""
    h = round(WXLAYER_W * (_merc_y(WXL_N) - _merc_y(WXL_S))
              / math.radians(WXL_EAST - WXL_WEST))
    return WXLAYER_W, int(h)


_WXGRID = {}


def _wxgrid():
    """Per-output-pixel (lat[H], lon[W]) 1-D arrays, pixel centers; cached."""
    key = (WXLAYER_W, WXL_S, WXL_WEST, WXL_N, WXL_EAST)
    g = _WXGRID.get(key)
    if g is None:
        w, h = wxlayer_shape()
        dlon = (WXL_EAST - WXL_WEST) / w
        lon = np.linspace(WXL_WEST + dlon / 2.0, WXL_EAST - dlon / 2.0, w)
        y_n, y_s = _merc_y(WXL_N), _merc_y(WXL_S)
        dy = (y_n - y_s) / h
        y = np.linspace(y_n - dy / 2.0, y_s + dy / 2.0, h)      # top row first
        lat = np.degrees(2.0 * np.arctan(np.exp(y)) - math.pi / 2.0)
        g = _WXGRID[key] = (lat, lon)
    return g


def latlon_to_scan_np(lat_deg, lon_deg, lon0_deg=-75.0):
    """Vectorized latlon_to_scan: broadcastable arrays -> (x, y, visible).
    Same geodesy as the scalar original; off-disk cells are masked, not None."""
    phi = np.radians(np.asarray(lat_deg, dtype=np.float64))
    lam = np.radians(np.asarray(lon_deg, dtype=np.float64))
    lam0 = math.radians(lon0_deg)
    phi_c = np.arctan((R_POL ** 2 / R_EQ ** 2) * np.tan(phi))
    rc = R_POL / np.sqrt(1.0 - E2 * np.cos(phi_c) ** 2)
    sx = H - rc * np.cos(phi_c) * np.cos(lam - lam0)
    sy = -rc * np.cos(phi_c) * np.sin(lam - lam0)
    sz = rc * np.sin(phi_c)
    visible = H * (H - sx) >= sy * sy + (R_EQ ** 2 / R_POL ** 2) * sz * sz
    with np.errstate(invalid="ignore", divide="ignore"):
        y = np.arctan(sz / sx)
        x = np.arcsin(-sy / np.sqrt(sx * sx + sy * sy + sz * sz))
    return x, y, visible


def _synthetic_fd_cfg():
    """projection_cfg for the canonical ABI 2 km full-disk fixed grid (5424²).
    Values mirrored from a real SatDump product.cbor (2026-07-05_19-30-21) —
    used for the CDN GeoColor jpg, which ships on this grid but carries no
    cbor. Locked in by the Cape ground-truth unit test."""
    return {"type": "geos", "altitude": 35786023.0, "lon0": -75.0,
            "width": 5424, "height": 5424,
            "offset_x": -5433892.697481886, "offset_y": 5433892.697481886,
            "scalar_x": 2004.017288, "scalar_y": -2004.017288}


_WMAP = {}          # cfg key -> (rows_i32, cols_i32, mask); ~21 MB per distinct grid


def _cfg_key(cfg):
    return (round(float(cfg["altitude"]), 3), round(float(cfg["offset_x"]), 3),
            round(float(cfg["offset_y"]), 3), round(float(cfg["scalar_x"]), 6),
            round(float(cfg["scalar_y"]), 6), round(float(cfg.get("lon0", -75.0)), 4),
            int(cfg["width"]), int(cfg["height"]), WXLAYER_W)


def _warp_mapping(cfg):
    """Output-window -> source-pixel index arrays + validity mask for one geos
    grid. Cached: the mapping is IDENTICAL for every frame of a product type
    (GOES is geostationary), so per-frame warps reduce to a fancy-index."""
    key = _cfg_key(cfg)
    m = _WMAP.get(key)
    if m is not None:
        return m
    lat, lon = _wxgrid()
    x, y, vis = latlon_to_scan_np(lat[:, None], lon[None, :],
                                  float(cfg.get("lon0", -75.0)))
    alt = float(cfg["altitude"])
    col = (x * alt - float(cfg["offset_x"])) / float(cfg["scalar_x"])
    row = (y * alt - float(cfg["offset_y"])) / float(cfg["scalar_y"])
    w, h = int(cfg["width"]), int(cfg["height"])
    with np.errstate(invalid="ignore"):
        mask = vis & (col >= 0) & (col <= w - 1) & (row >= 0) & (row <= h - 1)
    cols = np.clip(np.nan_to_num(col), 0, w - 1).round().astype(np.int32)
    rows = np.clip(np.nan_to_num(row), 0, h - 1).round().astype(np.int32)
    if len(_WMAP) >= 6:                 # bound memory; a recompute is <1 s
        _WMAP.pop(next(iter(_WMAP)))
    _WMAP[key] = (rows, cols, mask)
    return rows, cols, mask


_WXWARP_V = "v2"     # bump when warp output logic changes: stale caches rebuild


def _warp_rgba(px, mask, black_is_nodata):
    """Warp-sampled RGBA pixels -> final RGBA. Alpha = window/limb mask AND the
    SOURCE alpha (IR/FC/rain-rate PNGs ship alpha 0 off-disk). LUT-rendered L2
    products additionally paint 'no retrieval' as pure black — color-key it to
    transparent so land under SST / dry air under rain rate shows the map, not
    a black shroud. NEVER key black for imagery layers: IR black is a valid
    (warm) radiance."""
    alpha = np.where(mask, px[..., 3], 0).astype(np.uint8)
    if black_is_nodata:
        nodata = (px[..., 0] == 0) & (px[..., 1] == 0) & (px[..., 2] == 0)
        alpha[nodata] = 0
    rgb = px[..., :3].copy()
    rgb[alpha == 0] = 0
    return np.dstack([rgb, alpha])


def ensure_wxwarp(rel):
    """Warp one frame into the fixed mercator window; cache as RGBA WebP under
    derived/wxlayer/ (alpha=0 off-disk/window/no-data). rel is
    '<capture dir>/<file>.png' under ARCHIVE, or the token 'geocolor' (CDN
    full-res disk, synthetic grid). Returns the cached absolute path, or None
    (no numpy / cfg / source)."""
    if np is None:
        return None
    if rel == "geocolor":
        src = GEOCOLOR_FULLRES_PATH if os.path.isfile(GEOCOLOR_FULLRES_PATH) else None
        cfg = _synthetic_fd_cfg()
        out = os.path.join(DERIVED, "wxlayer", f"geocolor.{_WXWARP_V}.webp")
    else:
        src = _safe_path(rel)
        cfg = read_projection(os.path.dirname(src)) if src else None
        out = os.path.join(DERIVED, "wxlayer",
                           rel.replace(os.sep, "__") + f".{_WXWARP_V}.webp")
    if not src or not cfg:
        return None
    try:
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
            return out
        with _GEN_SEM:                       # bound concurrent 5424² decodes
            if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
                return out                   # built by another thread while we waited
            os.makedirs(os.path.dirname(out), exist_ok=True)
            rows, cols, mask = _warp_mapping(cfg)
            with Image.open(src) as im:
                src_arr = np.asarray(im.convert("RGBA"))
            ih, iw = src_arr.shape[0], src_arr.shape[1]
            if ih != int(cfg["height"]) or iw != int(cfg["width"]):
                # cfg grid vs actual render size mismatch: scale indices (the
                # fixed grid is linear, so this stays registered).
                rows = np.minimum((rows * (ih / float(cfg["height"]))).astype(np.int32), ih - 1)
                cols = np.minimum((cols * (iw / float(cfg["width"]))).astype(np.int32), iw - 1)
            px = src_arr[rows, cols]
            del src_arr
            rgba = _warp_rgba(px, mask, black_is_nodata=rel.startswith("L2/"))
            tmp = out + ".tmp"
            Image.fromarray(rgba, "RGBA").save(tmp, "WEBP", quality=80, method=4)
            os.replace(tmp, out)
        return out
    except (OSError, ValueError) as e:
        log(f"wxwarp failed {src}: {e}")
        try:
            os.remove(out + ".tmp")
        except OSError:
            pass
        return None


# The radar app's layer menu. Full Disk layers name an exact composite (skip
# captures missing it — same rule as _anim_sources); L2 layers take the
# capture's preferred render; geocolor is CDN latest-only. Layers with no
# frames on hand are simply omitted from the index.
WXLAYERS = [
    {"id": "ir", "label": "Clean IR", "group": "Full Disk",
     "comp": "abi_rgb_Clean_Longwave_IR_Window_Band.png"},
    {"id": "fc", "label": "False Color (day)", "group": "Full Disk",
     "comp": "abi_rgb_ABI_False_Color.png"},
    {"id": "geocolor", "label": "GeoColor 🌐"},
    {"id": "rrqpe", "label": "Rain rate (L2)", "group": "L2 · Rain Rate Per Quarter Hour"},
    {"id": "acht", "label": "Cloud-top temp (L2)", "group": "L2 · Cloud top Temperature (ACHT)"},
    {"id": "acha", "label": "Cloud-top height (L2)", "group": "L2 · AWG Cloud Height Algorithm (ACHA)"},
    {"id": "cape", "label": "CAPE (L2)", "group": "L2 · Derived Stability Indices - CAPE"},
    {"id": "lst", "label": "Land temp (L2)", "group": "L2 · Land Surface Temperature"},
    {"id": "sst", "label": "Sea temp (L2)", "group": "L2 · Sea Surface Temperature"},
    {"id": "tpw", "label": "Precip water (L2)", "group": "L2 · Total Precipitable Water"},
]


def _wxlayer_frames(spec):
    """Newest WXLAYER_FRAMES (rel, t) for a layer spec, oldest -> newest."""
    comp = spec.get("comp")
    out = []
    for c in get_index():                       # newest first
        if c["group"] != spec.get("group"):
            continue
        use = comp or c.get("preferred")
        if not use or (comp and comp not in c["composites"]):
            continue                            # keep the layer one product
        out.append((os.path.join(c["dir"], use), c["timestamp"]))
        if len(out) >= WXLAYER_FRAMES:
            break
    out.reverse()
    return out


def wxlayer_index():
    """Layer catalog for the radar client: constant window bounds + per-layer
    frame lists (unix time + warp URL). Archive warp URLs are content-immutable
    (timestamped dirs); the geocolor URL is cache-busted with ?t=."""
    layers = []
    if np is not None:
        for spec in WXLAYERS:
            if spec["id"] == "geocolor":
                try:
                    t = int(os.path.getmtime(GEOCOLOR_FULLRES_PATH))
                except OSError:
                    continue
                frames = [{"t": t, "url": f"/api/goes/wxlayer/warp/geocolor?t={t}"}]
            else:
                frames = [{"t": t, "url": "/api/goes/wxlayer/warp/"
                           + quote(rel.replace(os.sep, "/"))}
                          for rel, t in _wxlayer_frames(spec)]
            if frames:
                layers.append({"id": spec["id"], "label": spec["label"],
                               "latest": frames[-1]["t"], "frames": frames})
    return {"available": np is not None,
            "bounds": [[WXL_S, WXL_WEST], [WXL_N, WXL_EAST]],
            "layers": layers}


def _pregen_loop():
    """Background worker: pre-generate the grid thumbnail + viewer preview for each
    capture's preferred composite, so browsing never blocks on a ~1s PNG decode.
    Only missing/stale ones are (re)built; new captures are picked up each pass."""
    while True:
        try:
            for c in get_index():
                pref = c.get("preferred")
                if pref:
                    rel = os.path.join(c["dir"], pref)
                    ensure_thumb(rel)
                    ensure_preview(rel)
                    if c.get("sector") == "Full Disk":   # warm the dialog zoom views
                        for v in VIEW_BOXES:             # (also the loop frame source)
                            ensure_view(rel, v)
            for spec in WXLAYERS:                # warm the radar-app overlay warps
                if spec["id"] == "geocolor":
                    ensure_wxwarp("geocolor")
                    continue
                for rel, _t in _wxlayer_frames(spec):
                    ensure_wxwarp(rel)
        except Exception as e:  # noqa: BLE001
            log(f"pregen: {e}")
        time.sleep(PREGEN_INTERVAL)


# ---- path safety -----------------------------------------------------------
_ARCHIVE_REAL = os.path.realpath(ARCHIVE)


def _safe_path(relpath):
    """Resolve relpath under the archive root; None if it escapes (../, absolute)."""
    p = os.path.realpath(os.path.join(ARCHIVE, relpath))
    if p == _ARCHIVE_REAL or p.startswith(_ARCHIVE_REAL + os.sep):
        return p if os.path.isfile(p) else None
    return None


# ---- EMWIN (NWS text bulletins + weather graphics off the HRIT feed) --------
EMWIN_DIR = os.path.join(ARCHIVE, "EMWIN")
# A_<TTAAII(6)><CCCC(4)><DDHHMM(6)>_C_KWIN_<YYYYMMDDHHMMSS>_<seq>-<n>-<NAME>.<ext>
EMWIN_RE = re.compile(r"^A_(\w{2})\w{4}(\w{4})\d{6}_C_KWIN_\d{14}_.*-(.+)\.(\w+)$")
_TT_CAT = {  # WMO T1T2 -> broad category (for the filter chips)
    "FP": "Forecast", "FA": "Aviation", "FT": "Aviation", "FB": "Aviation",
    "FZ": "Marine", "FE": "Marine", "FQ": "Marine", "FW": "Fire Wx", "FO": "Forecast",
    "WW": "Watch/Warn", "WS": "Winter", "WF": "Warning", "WO": "Warning",
    "WU": "Warning", "WC": "Warning", "WH": "Hurricane", "WT": "Tropical", "WA": "Aviation",
    "SR": "Hydro", "SU": "Hydro", "SA": "Surface Obs", "SM": "Synoptic",
    "SP": "Special", "SX": "Obs", "SO": "Obs", "SS": "Marine Obs", "SI": "Obs",
    "NO": "Notice", "NP": "Notice", "NW": "Notice", "NT": "Test", "NX": "Notice",
    "AS": "Summary", "AC": "Convective", "AX": "Analysis", "AW": "Analysis", "AE": "Analysis",
    "TI": "Satellite", "TX": "Misc", "CD": "Climate", "CS": "Climate",
}
_CAT_FALLBACK = {"F": "Forecast", "W": "Warning", "S": "Obs", "N": "Notice",
                 "A": "Analysis", "U": "Upper Air", "T": "Misc", "C": "Climate"}
_EMWIN = {"items": [], "scanned": 0.0, "mtime": -1.0}
_ELOCK = threading.Lock()


def _emwin_cat(tt):
    return _TT_CAT.get(tt) or _CAT_FALLBACK.get(tt[:1], "Other")


def _emwin_scan():
    items = []
    try:
        ents = list(os.scandir(EMWIN_DIR))
    except OSError:
        return []
    for e in ents:
        if not e.is_file():
            continue
        try:
            mt = int(e.stat().st_mtime)
        except OSError:
            continue
        ext = e.name.rsplit(".", 1)[-1].lower()
        typ = "text" if ext == "txt" else "graphic"
        m = EMWIN_RE.match(e.name)
        if m:
            tt, cccc, name, _ = m.groups()
            items.append({"file": e.name, "office": cccc, "cat": _emwin_cat(tt),
                          "name": name, "type": typ, "ts": mt})
        else:
            items.append({"file": e.name, "office": "", "cat": "Other",
                          "name": e.name, "type": typ, "ts": mt})
    items.sort(key=lambda x: x["ts"], reverse=True)
    return items


def emwin_index():
    """Cached EMWIN product list (newest first); rescans on TTL or dir change."""
    now = time.time()
    try:
        mtime = os.stat(EMWIN_DIR).st_mtime
    except OSError:
        mtime = -1.0
    with _ELOCK:
        if (now - _EMWIN["scanned"] < INDEX_TTL) and _EMWIN["mtime"] == mtime:
            return _EMWIN["items"]
    items = _emwin_scan()
    with _ELOCK:
        _EMWIN["items"] = items
        _EMWIN["scanned"] = now
        _EMWIN["mtime"] = mtime
        return items


# ---- L2 product legends (colorbar from SatDump's LUT + nominal GOES-R range) -
LUT_DIR = os.environ.get("GOES_LUT_DIR",
                         os.path.join(os.path.dirname(os.path.abspath(__file__)), "luts"))
# Product name (the L2 composite) -> {lut, unit, lo, hi, label}. The gradient is
# exact (SatDump's LUT); the value range is the standard GOES-R L2 product range
# the 8-bit DPI maps over (shown as "nominal").
L2_SCALES = {
    "AWG Cloud Height Algorithm (ACHA)": {"lut": "acha.png", "unit": "km", "lo": 0, "hi": 18, "label": "Cloud-top height"},
    "Cloud top Temperature (ACHT)":      {"lut": "acht.png", "unit": "°C", "lo": -90, "hi": 30, "label": "Cloud-top temperature"},
    "Derived Stability Indices - CAPE":  {"lut": "dsi-cape.png", "unit": "J/kg", "lo": 0, "hi": 5000, "label": "CAPE (instability)"},
    "Land Surface Temperature":          {"lut": "lst.png", "unit": "°C", "lo": -25, "hi": 50, "label": "Land surface temperature"},
    "Sea Surface Temperature":           {"lut": "sst.png", "unit": "°C", "lo": -2, "hi": 35, "label": "Sea surface temperature"},
    "Total Precipitable Water":          {"lut": "tpw.png", "unit": "mm", "lo": 0, "hi": 60, "label": "Total precipitable water"},
    "Rain Rate Per Quarter Hour":        {"lut": "rrqpe.png", "unit": "mm/hr", "lo": 0, "hi": 50, "label": "Rain rate"},
}
_LUT_CACHE = {}


def _lut_colors(lut):
    """Sampled hex colors across a SatDump LUT PNG (a 256-wide ramp). Cached."""
    if lut in _LUT_CACHE:
        return _LUT_CACHE[lut]
    cols = []
    try:
        with Image.open(os.path.join(LUT_DIR, lut)) as im:
            im = im.convert("RGB")
            w = im.width
            px = im.load()
            for i in range(64):                       # 64 stops -> smooth CSS gradient
                x = min(w - 1, round(i * (w - 1) / 63))
                r, g, b = px[x, 0]
                cols.append("#%02x%02x%02x" % (r, g, b))
    except (OSError, ValueError) as e:
        log(f"lut load {lut}: {e}")
    _LUT_CACHE[lut] = cols
    return cols


def legend_for_group(group):
    """Legend descriptor for an 'L2 · <product>' browse group, or None."""
    if not group or not group.startswith("L2 · "):
        return None
    s = L2_SCALES.get(group[len("L2 · "):])
    if not s:
        return None
    cols = _lut_colors(s["lut"])
    if not cols:
        return None
    return {"label": s["label"], "unit": s["unit"], "lo": s["lo"], "hi": s["hi"],
            "mid": round((s["lo"] + s["hi"]) / 2, 1), "colors": cols}


# ---- animated loops (WebP + GIF) -------------------------------------------
ANIM_W = int(os.environ.get("GOES_ANIM_W", "1100"))      # loop frame max dimension
ANIM_MAXN = int(os.environ.get("GOES_ANIM_MAXN", "48"))
# The shareable GIF is downloaded cold/synchronously, so keep it small + fast to
# generate (full-size GIFs hit ~20s/31MB and clients time out → 0-byte download).
# The on-screen WebP loop keeps full ANIM_W/ANIM_MAXN.
GIF_W = int(os.environ.get("GOES_GIF_W", "720"))         # gif frame max dimension
GIF_MAXN = int(os.environ.get("GOES_GIF_MAXN", "24"))    # cap gif frame count

try:
    from zoneinfo import ZoneInfo
    _ANIM_TZ = ZoneInfo(os.environ.get("GOES_TZ", "America/Chicago"))
except Exception:                                # no tzdata -> fixed CDT offset
    from datetime import timedelta
    _ANIM_TZ = timezone(timedelta(hours=-5))
_FONT_CACHE = {}


def _anim_font(px):
    f = _FONT_CACHE.get(px)
    if f is None:
        for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
            try:
                f = ImageFont.truetype(path, px); break
            except OSError:
                continue
        if f is None:
            f = ImageFont.load_default()
        _FONT_CACHE[px] = f
    return f


def _stamp_frame(frame, ts):
    """Burn a CDT timestamp into the bottom-left of a loop frame (white text with a
    black outline — legible over any imagery)."""
    label = datetime.fromtimestamp(ts, _ANIM_TZ).strftime("%b %-d  %H:%M %Z")
    d = ImageDraw.Draw(frame)
    px = max(14, int(frame.height * 0.035))
    font = _anim_font(px)
    margin = int(px * 0.55)
    d.text((margin, frame.height - px - margin), label, font=font,
           fill=(255, 255, 255), stroke_width=max(2, px // 11), stroke_fill=(0, 0, 0))


def _anim_sources(group, comp, n):
    """Most-recent-N (group, composite) frames, oldest->newest, as (relpath, ts).

    With a specific composite requested, ONLY captures that actually contain it are
    used — captures missing it are SKIPPED, not substituted with their preferred
    composite. Otherwise a recent capture that hasn't acquired this composite yet
    would drop a different image category into the loop and disrupt it."""
    limit = max(2, min(ANIM_MAXN, n))
    out = []
    for c in get_index():                          # newest first
        if c["group"] != group:
            continue
        if comp:
            if comp not in c["composites"] and comp not in c["bands"]:
                continue                           # skip — keep the loop one category
            use = comp
        else:
            use = c.get("preferred")
        if not use:
            continue
        out.append((os.path.join(c["dir"], use), c["timestamp"]))
        if len(out) >= limit:
            break
    out.reverse()                                  # oldest -> newest = forward play
    return out


def ensure_anim(group, comp, n, ms, fmt, view=""):
    """Build (and cache) an animated WebP/GIF loop from the recent frames. Frames
    come from the cached previews (fast) downscaled to ANIM_W — or, with a view,
    from the cached VIEW_BOXES crops, so the loop follows the dialog's zoom."""
    fmt = "gif" if fmt == "gif" else "webp"
    if view not in VIEW_BOXES:
        view = ""
    srcs = _anim_sources(group, comp, n)
    # keep (frame, ts) pairs that resolved
    pv = [((ensure_view(r, view) if view else ensure_preview(r)), ts) for r, ts in srcs]
    pv = [(p, ts) for p, ts in pv if p]
    if fmt == "gif" and len(pv) > GIF_MAXN:        # cap gif length (most-recent N)
        pv = pv[-GIF_MAXN:]
    if len(pv) < 2:
        return None
    latest = max(os.path.getmtime(p) for p, _ in pv)
    safe = (group + "_" + (comp or "pref") + ("_" + view if view else "")) \
        .replace("/", "_").replace(" ", "_").replace("·", "-")
    out = os.path.join(DERIVED, "anim", f"{safe}_n{len(pv)}_ms{ms}_ts.{fmt}")
    try:
        # getsize > 0 so a stray 0-byte file (e.g. from an older interrupted gen)
        # is never served — it's regenerated instead.
        if os.path.exists(out) and os.path.getsize(out) > 0 and os.path.getmtime(out) >= latest:
            return out
        # Hold N frames in memory at once — bound concurrency (the ensure_preview
        # calls above already released the semaphore, so no reentrancy here).
        with _GEN_SEM:
            if os.path.exists(out) and os.path.getsize(out) > 0 and os.path.getmtime(out) >= latest:
                return out
            os.makedirs(os.path.dirname(out), exist_ok=True)
            box = GIF_W if fmt == "gif" else ANIM_W
            frames = []
            for p, ts in pv:
                with Image.open(p) as im:
                    f = im.convert("RGB")
                    f.thumbnail((box, box))
                    f = f.copy()
                    _stamp_frame(f, ts)
                    frames.append(f)
            # Write to a temp file then atomically rename, so a slow/failed/
            # interrupted gen never leaves a partial or 0-byte file in the cache.
            tmp = out + ".tmp"
            if fmt == "gif":
                # Quantize all frames to one shared palette, fully OPAQUE. With
                # optimize=True + disposal=2, Pillow assigns a transparency index
                # for inter-frame deltas that coincides with black — so black (the
                # static off-disk space) rendered transparent. optimize=False +
                # disposal=1 + stripping any transparency keeps black solid black.
                base = frames[0].convert("P", palette=Image.ADAPTIVE, colors=256)
                pal = [f.quantize(palette=base, dither=Image.FLOYDSTEINBERG) for f in frames]
                for fr in pal:
                    fr.info.pop("transparency", None)
                pal[0].save(tmp, format="GIF", save_all=True, append_images=pal[1:],
                            duration=ms, loop=0, optimize=False, disposal=1)
            else:
                frames[0].save(tmp, format="WEBP", save_all=True, append_images=frames[1:],
                               duration=ms, loop=0, quality=72, method=4)
            os.replace(tmp, out)
        return out
    except Exception as e:  # noqa: BLE001 — never crash the handler or leave a partial
        log(f"anim {group}/{comp} {fmt}: {e}")
        try:
            os.remove(out + ".tmp")
        except OSError:
            pass
        return None


# ---- image-type descriptions ("what it's good for") ------------------------
# Keyed by the composite display name (filename with abi_rgb_/.png stripped and
# underscores -> spaces). Single source of truth; the viewer resolves per-image.
COMPOSITE_DESC = {
    "Clean Longwave IR Window Band":
        "Workhorse infrared (10.3 µm): cloud-top temperature day & night. Cold (bright) "
        "tops mean deeper convection. Least affected by water vapor.",
    "Infrared Longwave Window Band":
        "Longwave IR window (11.2 µm): cloud and surface temperature; pairs with the "
        "'dirty' window for the split-window difference.",
    "Dirty Longwave Window":
        "12.3 µm 'dirty' window: with the clean window it flags dust, volcanic ash, and "
        "low-level moisture.",
    "Dirty Longwave Window - CIRA":
        "CIRA 'dirty' longwave enhancement (12.3 µm) — tuned for dust, ash, and low-level "
        "moisture via the split-window difference.",
    "Shortwave Window Band":
        "Shortwave IR (3.9 µm): fire and hot-spot detection, plus nighttime fog and low "
        "cloud.",
    "Mid-level Tropospheric Water Vapor":
        "Mid-level moisture (6.9 µm): mid-tropospheric flow, jet streaks, and dynamics; "
        "day & night.",
    "Upper-Level Tropospheric Water Vapor":
        "Upper-level moisture (6.2 µm): jet streams, dry slots, and upper-air circulation.",
    "ABI False Color":
        "Daytime false color: discriminates land, snow/ice, and cloud phase (daylight only).",
    # L2 derived products (these also carry a colorbar legend in the viewer)
    "AWG Cloud Height Algorithm (ACHA)":
        "Cloud-top height (0–18 km): convective intensity, overshooting tops, aviation hazards.",
    "Cloud top Temperature (ACHT)":
        "Cloud-top temperature: the coldest tops mark the strongest, deepest storms.",
    "Derived Stability Indices - CAPE":
        "Convective Available Potential Energy (0–5000 J/kg): atmospheric instability and "
        "severe-storm potential.",
    "Land Surface Temperature":
        "Land skin temperature: surface heating, frost/heat risk, and drought monitoring.",
    "Sea Surface Temperature":
        "Sea surface temperature: marine forecasting and tropical-cyclone potential.",
    "Total Precipitable Water":
        "Total column moisture (0–60 mm): atmospheric rivers and heavy-rain potential.",
    "Rain Rate Per Quarter Hour":
        "Satellite rain-rate estimate: instantaneous precipitation intensity.",
}
# Keyed by the ABI band number / L2 token parsed from a band filename (G19_13_…,
# G19_ACHA_…). L2 tokens reuse the composite text so band & product views match.
BAND_DESC = {
    "2": "ABI Band 2 — red visible (0.64 µm): highest-res daytime view of clouds, smoke, "
         "and fog (daylight only).",
    "7": COMPOSITE_DESC["Shortwave Window Band"],
    "8": COMPOSITE_DESC["Upper-Level Tropospheric Water Vapor"],
    "9": COMPOSITE_DESC["Mid-level Tropospheric Water Vapor"],
    "13": COMPOSITE_DESC["Clean Longwave IR Window Band"],
    "14": COMPOSITE_DESC["Infrared Longwave Window Band"],
    "15": COMPOSITE_DESC["Dirty Longwave Window"],
    "ACHA": COMPOSITE_DESC["AWG Cloud Height Algorithm (ACHA)"],
    "ACHT": COMPOSITE_DESC["Cloud top Temperature (ACHT)"],
    "DSI": COMPOSITE_DESC["Derived Stability Indices - CAPE"],
    "LST": COMPOSITE_DESC["Land Surface Temperature"],
    "SST": COMPOSITE_DESC["Sea Surface Temperature"],
    "TPW": COMPOSITE_DESC["Total Precipitable Water"],
    "RRQPE": COMPOSITE_DESC["Rain Rate Per Quarter Hour"],
}


def describe_image(name):
    """Resolve a composite/band filename to its 'what it's good for' blurb, or ''."""
    n = name.replace(".png", "")
    if n.startswith("abi_rgb_"):
        n = n[len("abi_rgb_"):]
    disp = re.sub(r"\s+", " ", n.replace("_", " ")).strip()
    if disp in COMPOSITE_DESC:
        return COMPOSITE_DESC[disp]
    m = re.match(r"^G\d+_([A-Za-z0-9]+)_", name)   # band file -> token
    if m:
        return BAND_DESC.get(m.group(1).upper(), "")
    return ""


# ---- HTTP ------------------------------------------------------------------
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GOES-19 — rg2.io</title><style>
:root{--bg:#0a0e16;--panel:#131b28;--line:#243245;--text:#e6edf5;--dim:#8a99b0;--accent:#4ea1ff}
*{box-sizing:border-box;margin:0;padding:0}
body{background:radial-gradient(circle at 50% -10%,#13233a 0%,var(--bg) 60%);color:var(--text);font:15px/1.5 system-ui,-apple-system,sans-serif;min-height:100vh}
header{padding:14px 20px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header h1{font-size:1.05rem;font-weight:650}.dim{color:var(--dim);font-size:.82rem}
.wrap{max-width:1200px;margin:0 auto;padding:1.2rem}
.heros{display:grid;grid-template-columns:3fr 2fr;gap:.9rem;margin-bottom:1.4rem}
@media(max-width:820px){.heros{grid-template-columns:1fr}}
.hero{background:var(--panel);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.hero img{display:block;width:100%;height:auto;background:#000}
.hero .cap{padding:.7rem 1rem;display:flex;justify-content:space-between;gap:1rem;flex-wrap:wrap;font-size:.85rem;color:var(--dim)}
.tabs{display:flex;gap:.5rem;margin:0 0 1rem;flex-wrap:wrap}
.tab{background:#1a2433;color:var(--text);border:1px solid var(--line);border-radius:999px;padding:.35rem .9rem;font:inherit;font-size:.85rem;cursor:pointer}
.tab.on{background:var(--accent);color:#08111d;border-color:var(--accent);font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:.8rem}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden;cursor:pointer;transition:border-color .15s}
.card:hover{border-color:var(--accent)}
.card img{display:block;width:100%;height:130px;object-fit:cover;background:#000}
.card .m{padding:.45rem .6rem;font-size:.74rem;color:var(--dim)}
.card .m b{color:var(--text);font-weight:600;display:block;font-size:.8rem}
.empty{color:var(--dim);padding:2rem;text-align:center}
dialog{border:1px solid var(--line);border-radius:12px;background:var(--panel);color:var(--text);max-width:96vw;max-height:96vh;padding:0}
dialog::backdrop{background:rgba(0,0,0,.7)}
dialog img{display:block;max-width:94vw;max-height:78vh;width:auto;height:auto}
#legend{padding:.6rem 1rem .8rem}#legend:empty{display:none}
#legend .lt{font-size:.8rem;font-weight:600;margin-bottom:.3rem}
#legend .lb{height:16px;border-radius:4px;border:1px solid var(--line)}
#legend .lx{display:flex;justify-content:space-between;font-size:.72rem;color:var(--dim);margin-top:.2rem;font-variant-numeric:tabular-nums}
#legend .ln{font-size:.66rem;color:var(--dim);opacity:.7;margin-top:.1rem}
dialog .dh{display:flex;justify-content:space-between;align-items:center;gap:1rem;padding:.6rem 1rem;border-bottom:1px solid var(--line)}
dialog .dh select,dialog .dh button{background:#1a2433;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:.35rem .6rem;font:inherit;font-size:.82rem;cursor:pointer}
</style></head><body>
<header><h1>🛰 GOES-19 HRIT</h1><span class="dim" id="sub">live archive · Cape Girardeau</span><a href="/emwin" style="margin-left:auto;color:var(--accent);text-decoration:none;font-size:.9rem">📰 EMWIN ▸</a><span class="dim" id="space" style="margin-left:1rem"></span></header>
<div class="wrap">
<div class="heros">
<div class="hero"><img id="hero" alt="latest local image"><div class="cap"><span id="herometa">loading…</span><span class="dim">headline · self-received</span></div></div>
<div class="hero" id="gcbox" style="display:none"><img id="gchero" alt="GeoColor (NOAA CDN)" style="cursor:pointer" title="open full resolution"><div class="cap"><span id="gcmeta">loading…</span><span id="gcviews" style="display:flex;gap:.35rem"></span><span class="dim">🌐 GeoColor · NOAA CDN (not HRIT)</span></div></div>
</div>
<div class="tabs" id="tabs"></div>
<div class="grid" id="grid"><div class="empty">loading…</div></div>
</div>
<dialog id="dlg"><div class="dh"><select id="comp"></select><span id="dviews" style="display:none;gap:.35rem"></span><label class="dim" style="display:flex;align-items:center;gap:.3rem"><input type="checkbox" id="ovl">overlay</label><button id="loopbtn" class="dim" style="background:#1a2433;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:.2rem .55rem;cursor:pointer">&#9654; Loop</button><span id="loopctl" style="display:none;align-items:center;gap:.4rem"><input type="range" id="lframes" min="6" max="48" value="18" style="width:88px"><span class="dim" id="lframesn">18f</span><select id="lspeed" style="background:#0d1420;color:var(--text);border:1px solid var(--line);border-radius:6px;padding:.15rem"><option value="400">slow</option><option value="250" selected>med</option><option value="120">fast</option></select><a class="dim" id="gifdl" download="goes-loop.gif" style="text-decoration:underline">&#8595; GIF</a></span><a class="dim" id="full" target="_blank" rel="noopener" style="text-decoration:underline">full res &#8595;</a><span class="dim" id="dlgmeta"></span><button id="dlgx">close</button></div><div id="desc" style="color:var(--dim);font-size:.84rem;padding:.1rem .2rem .5rem;max-width:70ch"></div><img id="dlgimg" alt=""><div id="legend"></div></dialog>
<script>
var $=function(i){return document.getElementById(i)};var IMG="/api/goes/image/";
var GROUPS=[];var cur=null;var CAPS=[];
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(m){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]})}
function safeRel(p){return String(p||'').split('/').map(encodeURIComponent).join('/')}
function fmt(t){return t?new Date(t*1000).toLocaleString():''}
function ago(s){if(s<90)return s+'s ago';if(s<5400)return Math.round(s/60)+'m ago';return Math.round(s/3600)+'h ago'}
function loadHero(){fetch('/api/goes/latest',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
  if(!d||!d.image_url){$('herometa').textContent='no captures yet';return;}
  $('hero').src=d.image_url+(d.image_url.indexOf('?')<0?'?t='+d.timestamp:'');
  $('herometa').innerHTML=esc((d.composite||'').replace('abi_rgb_','').replace(/_/g,' ').replace('.png',''))+' · '+esc(d.sector)+' · '+fmt(d.timestamp)+' ('+ago(d.age_sec||0)+')';
}).catch(function(){})}
var GC_LABELS={cape:'Local',conus:'CONUS',fd:'Full Disk'};
var gcView=localStorage.getItem('gcView')||'conus';
function loadGeo(){fetch('/api/goes/internet/geocolor',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
  if(!d||!d.available||!d.views){$('gcbox').style.display='none';return;}
  $('gcbox').style.display='';
  if(!d.views[gcView])gcView=Object.keys(d.views)[0];
  var v=d.views[gcView];
  $('gchero').src=v.image_url+'?t='+v.timestamp;
  $('gcmeta').textContent=GC_LABELS[gcView]+' · '+fmt(v.timestamp)+' ('+ago(v.age_sec||0)+')';
  $('gchero').onclick=function(){window.open(gcView==='cape'?(v.image_url+'?t='+v.timestamp):v.full_url,'_blank','noopener')};
  $('gcviews').innerHTML=['cape','conus','fd'].filter(function(k){return d.views[k]}).map(function(k){
    return '<button class="tab'+(k===gcView?' on':'')+'" style="padding:.15rem .55rem;font-size:.72rem" data-v="'+k+'">'+GC_LABELS[k]+'</button>'}).join('');
  Array.prototype.forEach.call($('gcviews').children,function(b){b.onclick=function(){
    gcView=b.getAttribute('data-v');localStorage.setItem('gcView',gcView);loadGeo();}});
}).catch(function(){})}
function tabs(){$('tabs').innerHTML=GROUPS.map(function(g){return '<button class="tab'+(g.group===cur?' on':'')+'" data-s="'+esc(g.group)+'">'+esc(g.group)+' <small style="opacity:.6">'+g.count+'</small></button>'}).join('');
  Array.prototype.forEach.call($('tabs').children,function(b){b.onclick=function(){cur=b.getAttribute('data-s');tabs();loadCaps();}});}
function render(){var cs=CAPS;
  $('grid').innerHTML=cs.length?cs.map(function(c){var t=c.preferred?esc(IMG+'thumb/'+safeRel(c.dir+'/'+c.preferred)):'';
    return '<div class="card" data-id="'+esc(c.id)+'"><img loading="lazy" src="'+t+'"><div class="m"><b>'+fmt(c.timestamp)+'</b>'+c.composites.length+' composite(s) · '+c.bands.length+' band(s)</div></div>'}).join(''):'<div class="empty">no captures in this group yet</div>';
  Array.prototype.forEach.call($('grid').children,function(el){el.addEventListener('click',function(){open(el.getAttribute('data-id'))})});}
var looping=false;
var DV_LABELS={full:'Full disk',conus:'CONUS',local:'Local'};
var dlgView=localStorage.getItem('dlgView')||'full';
function open(id){var c=CAPS.find(function(x){return x.id===id});if(!c)return;
  var opts=c.composites.concat(c.bands);
  var zoomable=c.sector==='Full Disk';  // ABI Full Disk + the L2 full-disk products
  $('comp').innerHTML=opts.map(function(o){return '<option value="'+esc(o)+'">'+esc(o.replace('abi_rgb_','').replace(/_/g,' ').replace('.png',''))+'</option>'}).join('');
  $('dlgmeta').textContent=c.sector+' · '+fmt(c.timestamp);
  function animQS(fmt){return '/api/goes/anim?group='+encodeURIComponent(c.group||'')+'&comp='+encodeURIComponent($('comp').value)+'&n='+$('lframes').value+'&ms='+$('lspeed').value+'&fmt='+fmt+(zoomable&&dlgView!=='full'?'&view='+dlgView:'');}
  function viewPills(){if(!zoomable){$('dviews').style.display='none';return;}
    $('dviews').style.display='inline-flex';
    $('dviews').innerHTML=['full','conus','local'].map(function(k){
      return '<button class="tab'+(k===dlgView?' on':'')+'" style="padding:.15rem .55rem;font-size:.72rem" data-v="'+k+'">'+DV_LABELS[k]+'</button>'}).join('');
    Array.prototype.forEach.call($('dviews').children,function(b){b.onclick=function(){
      dlgView=b.getAttribute('data-v');localStorage.setItem('dlgView',dlgView);viewPills();show();}});}
  function show(){
    if(looping){$('lframesn').textContent=$('lframes').value+'f';$('gifdl').href=animQS('gif');
      $('loopbtn').innerHTML='&#8987; building…';
      $('dlgimg').onload=function(){if(looping)$('loopbtn').innerHTML='&#10073;&#10073; Still';};
      $('dlgimg').onerror=function(){if(looping)$('loopbtn').innerHTML='&#9888; too few frames';};
      $('dlgimg').src=animQS('webp');return;}
    $('dlgimg').onload=null;$('dlgimg').onerror=null;
    var rel=encodeURI(c.dir+'/'+$('comp').value);
    if(zoomable&&dlgView!=='full'){  // server-side crop — local detail, no 23MB PNG
      $('dlgimg').onerror=function(){$('dlgimg').onerror=null;$('dlgimg').src=IMG+'preview/'+rel;};
      $('dlgimg').src=IMG+'view/'+dlgView+'/'+rel+($('ovl').checked?'?overlay=1':'');}
    else $('dlgimg').src=$('ovl').checked?(IMG+rel+'?overlay=1'):(IMG+'preview/'+rel);  // light preview, not the 23MB raw
    $('full').href=IMG+rel;}
  function setLoop(on){looping=on;$('loopctl').style.display=on?'inline-flex':'none';
    $('loopbtn').innerHTML=on?'&#10073;&#10073; Still':'&#9654; Loop';$('ovl').parentNode.style.opacity=on?'.4':'1';show();}
  $('loopbtn').onclick=function(){setLoop(!looping)};
  $('lframes').oninput=function(){if(looping)show()};$('lspeed').onchange=function(){if(looping)show()};
  function loadDesc(){fetch('/api/goes/describe?comp='+encodeURIComponent($('comp').value),{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){$('desc').textContent=d.desc||'';}).catch(function(){$('desc').textContent=''})}
  $('comp').value=c.preferred||opts[0];viewPills();setLoop(false);loadDesc();$('comp').onchange=function(){show();loadDesc()};$('ovl').onchange=show;
  $('legend').innerHTML='';
  fetch('/api/goes/legend?group='+encodeURIComponent(c.group||''),{cache:'no-store'}).then(function(r){return r.json()}).then(function(g){
    if(!g||!g.colors)return;
    var safeCols=(g.colors||[]).filter(function(col){return /^#[0-9a-fA-F]{3,8}$|^[a-zA-Z]+$/.test(String(col))});
    $('legend').innerHTML='<div class="lt">'+esc(g.label)+'</div><div class="lb" style="background:linear-gradient(to right,'+safeCols.join(',')+')"></div><div class="lx"><span>'+esc(g.lo)+'</span><span>'+esc(g.mid)+'</span><span>'+esc(g.hi)+' '+esc(g.unit)+'</span></div><div class="ln">nominal GOES-R product range</div>';
  }).catch(function(){});
  $('dlg').showModal();}
$('dlgx').onclick=function(){$('dlg').close()};
function loadGroups(){fetch('/api/goes/groups',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){GROUPS=d.groups||[];if(!cur&&GROUPS.length)cur=GROUPS[0].group;tabs();loadCaps();}).catch(function(){})}
function loadCaps(){if(!cur)return;fetch('/api/goes/captures?group='+encodeURIComponent(cur)+'&recent=180',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){CAPS=d.captures||[];render();}).catch(function(){})}
function loadSpace(){fetch('/api/goes/space',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){if(d.free_gb!=null)$('space').textContent=d.free_gb+' GB free · '+(d.captures||0)+' captures';}).catch(function(){})}
loadHero();loadGeo();loadGroups();loadSpace();setInterval(loadHero,60000);setInterval(loadGeo,120000);setInterval(function(){loadGroups();loadCaps();},60000);
</script></body></html>"""


PAGE_EMWIN = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GOES EMWIN</title><style>
:root{--bg:#0a0e16;--panel:#141b27;--line:#243245;--text:#e6edf5;--dim:#8a99b0;--accent:#4ea1ff}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,sans-serif;height:100vh;display:flex;flex-direction:column}
header{padding:10px 16px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header h1{font-size:1rem;font-weight:650}a{color:var(--accent);text-decoration:none}.dim{color:var(--dim);font-size:.82rem}
.bar{padding:8px 16px;border-bottom:1px solid var(--line);display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
.bar input,.bar select{background:#0d1420;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:.35rem .5rem;font:inherit;font-size:.85rem}
.chip{background:#1a2433;color:var(--text);border:1px solid var(--line);border-radius:999px;padding:.25rem .6rem;font-size:.76rem;cursor:pointer;display:inline-block;margin:.1rem}
.chip.on{background:var(--accent);color:#08111d;border-color:var(--accent);font-weight:600}
.main{flex:1;display:flex;min-height:0}
.list{width:42%;max-width:540px;overflow:auto;border-right:1px solid var(--line)}
.row{display:flex;gap:.5rem;padding:.5rem .8rem;border-bottom:1px solid var(--line);cursor:pointer;align-items:baseline}
.row:hover{background:#131b28}.row.on{background:#16223a}
.row time{color:var(--dim);font-size:.72rem;white-space:nowrap;width:3.2rem;flex:none}
.row .cat{font-size:.64rem;border:1px solid var(--line);border-radius:999px;padding:0 .4rem;color:var(--dim);white-space:nowrap;flex:none}
.row .nm{font-weight:600;font-size:.82rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.row .of{color:var(--dim);font-size:.72rem;flex:none}
.view{flex:1;overflow:auto;padding:1rem 1.2rem;min-width:0}
.view pre{white-space:pre-wrap;font:13px/1.5 ui-monospace,Menlo,monospace;color:#dce6f1}
.view img{max-width:100%;height:auto;background:#000;border-radius:8px}
.view .ph{color:var(--dim);margin-top:2rem;text-align:center}
@media(max-width:760px){.main{flex-direction:column}.list{width:100%;max-width:none;max-height:46vh;border-right:0;border-bottom:1px solid var(--line)}}
</style></head><body>
<header><h1>📰 GOES EMWIN</h1><span class="dim">NWS bulletins &amp; weather graphics off the HRIT feed</span><a href="/" style="margin-left:auto">🛰 Imagery &#9656;</a></header>
<div class="bar">
  <input id="q" placeholder="search…" style="flex:1;min-width:110px">
  <select id="type"><option value="">all types</option><option value="text">text</option><option value="graphic">graphics</option></select>
  <select id="office"><option value="">all offices</option></select>
</div>
<div class="bar" id="cats"></div>
<div class="main"><div class="list" id="list"></div><div class="view" id="view"><div class="ph">select a product to view</div></div></div>
<script>
var $=function(i){return document.getElementById(i)};
var DEFAULT_OFFICE='KPAH';  // NWS Paducah — our local CWA; the dropdown can switch
var ITEMS=[],cat='',office=DEFAULT_OFFICE,built=false;
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(m){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]})}
function safeRel(p){return String(p||'').split('/').map(encodeURIComponent).join('/')}
function clock(t){return new Date(t*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})}
function load(){
  var u='/api/goes/emwin?recent=400';
  if(cat)u+='&cat='+encodeURIComponent(cat);
  if(office)u+='&office='+encodeURIComponent(office);
  if($('q').value)u+='&q='+encodeURIComponent($('q').value);
  fetch(u,{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
    var tf=$('type').value;
    ITEMS=(d.items||[]).filter(function(i){return !tf||i.type===tf});
    if(!built){built=true;buildCats(d.cats);buildOffices(d.offices);}
    renderList();
  }).catch(function(){})
}
function buildCats(cats){$('cats').innerHTML='<span class="chip on" data-c="">all</span>'+(cats||[]).map(function(c){return '<span class="chip" data-c="'+esc(c[0])+'">'+esc(c[0])+' '+c[1]+'</span>'}).join('');
  Array.prototype.forEach.call($('cats').children,function(ch){ch.onclick=function(){cat=ch.getAttribute('data-c');Array.prototype.forEach.call($('cats').children,function(x){x.classList.remove('on')});ch.classList.add('on');load();}});}
function buildOffices(off){$('office').innerHTML='<option value="">all offices</option>'+(off||[]).map(function(o){return '<option value="'+esc(o[0])+'">'+esc(o[0])+' ('+o[1]+')</option>'}).join('');
  $('office').value=office;
  if($('office').value!==office){office='';$('office').value='';load();}}  // local office has no products yet -> fall back to all
function renderList(){$('list').innerHTML=ITEMS.map(function(i){return '<div class="row" data-f="'+esc(i.file)+'"><time>'+clock(i.ts)+'</time><span class="cat">'+esc(i.cat)+'</span><span class="nm">'+(i.type==='graphic'?'\\uD83D\\uDDBC ':'')+esc(i.name)+'</span><span class="of">'+esc(i.office)+'</span></div>'}).join('')||'<div class="ph" style="padding:1rem">no products</div>';
  Array.prototype.forEach.call($('list').children,function(el){el.addEventListener('click',function(){view(el.getAttribute('data-f'),el)})});}
function view(file,el){if(!file)return;
  Array.prototype.forEach.call($('list').children,function(x){x.classList.remove('on')});if(el)el.classList.add('on');
  var url='/api/goes/emwin/file/'+encodeURIComponent(file);
  if(/\\.(gif|jpe?g|png)$/i.test(file)){$('view').innerHTML='<img src="'+esc(url)+'" alt="">';}
  else{fetch(url,{cache:'no-store'}).then(function(r){return r.text()}).then(function(t){$('view').innerHTML='<pre>'+esc(t)+'</pre>';}).catch(function(){$('view').innerHTML='<div class="ph">failed to load</div>';});}}
$('q').addEventListener('input',function(){clearTimeout(window._t);window._t=setTimeout(load,300)});
$('type').onchange=load;$('office').onchange=function(){office=$('office').value;load();};
load();setInterval(load,60000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")

    def _json(self, code, obj):
        d = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(d)))
        self._cors()
        self.end_headers()
        self.wfile.write(d)

    def _file(self, path, max_age=86400):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return self._json(404, {"error": "not found"})
        ct = ("image/jpeg" if path.endswith(".jpg") else
              "image/webp" if path.endswith(".webp") else
              "image/gif" if path.endswith(".gif") else "image/png")
        self.send_response(200)
        self.send_header("Content-Type", ct)
        if path.endswith(".gif"):       # nudge a download for the shareable GIF
            self.send_header("Content-Disposition", 'attachment; filename="goes-loop.gif"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", f"public, max-age={max_age}")
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass    # client closed mid-transfer (common on big GIF downloads)

    def _html(self, body):
        b = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _text(self, path):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return self._json(404, {"error": "not found"})
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        raw, _, qs = self.path.partition("?")
        path = unquote(raw)               # decode %20 etc. before any path use
        params = {k: v[-1] for k, v in parse_qs(qs).items()}
        if path == "/" or path == "/index.html":
            self._html(PAGE)
        elif path == "/emwin":
            self._html(PAGE_EMWIN)
        elif path == "/api/goes/emwin":
            items = emwin_index()
            sel = items
            cat, office, q = params.get("cat"), params.get("office"), params.get("q", "").upper()
            if cat:
                sel = [i for i in sel if i["cat"] == cat]
            if office:
                sel = [i for i in sel if i["office"] == office]
            if q:
                sel = [i for i in sel if q in i["file"].upper() or q in i["name"].upper()]
            try:
                n = int(params.get("recent", "300"))
            except ValueError:
                n = 300
            cats, offices = {}, {}
            for i in items:
                cats[i["cat"]] = cats.get(i["cat"], 0) + 1
                if i["office"]:
                    offices[i["office"]] = offices.get(i["office"], 0) + 1
            self._json(200, {"items": sel[:n], "total": len(sel),
                             "cats": sorted(cats.items(), key=lambda x: -x[1]),
                             "offices": sorted(offices.items())})
        elif path.startswith("/api/goes/emwin/file/"):
            name = path[len("/api/goes/emwin/file/"):]
            p = _safe_path(os.path.join("EMWIN", name))
            if not p:
                self._json(404, {"error": "not found"})
            elif name.lower().endswith(".txt"):
                self._text(p)
            else:
                self._file(p)
        elif path == "/api/goes/latest":
            self._json(200, headline())
        elif path == "/api/goes/internet/geocolor":
            views = {}
            for name, p, full in (("fd", GEOCOLOR_PATH, GEOCOLOR_FULL_URL),
                                  ("cape", GEOCOLOR_CAPE_PATH, GEOCOLOR_FULL_URL),
                                  ("conus", GEOCOLOR_CONUS_PATH, GEOCOLOR_CONUS_URL)):
                try:
                    ts = int(os.path.getmtime(p))
                except OSError:
                    continue
                views[name] = {"timestamp": ts, "age_sec": int(time.time() - ts),
                               "image_url": _image_url(os.path.relpath(p, ARCHIVE)),
                               "full_url": full}
            if not views:
                self._json(200, {"available": False, "source": "noaa-cdn"})
            else:
                # Back-compat top-level fields mirror the disk view.
                fd = views.get("fd") or next(iter(views.values()))
                self._json(200, {"available": True, "source": "noaa-cdn",
                                 "views": views, **fd})
        elif path == "/api/goes/groups":
            # Distinct browse tabs (ordered) with counts + newest timestamp.
            order = {"Full Disk": 0, "Mesoscale 1": 1, "Mesoscale 2": 2}
            g = {}
            for c in get_index():
                e = g.setdefault(c["group"], {"group": c["group"], "count": 0, "latest": 0})
                e["count"] += 1
                e["latest"] = max(e["latest"], c["timestamp"])
            groups = sorted(g.values(), key=lambda e: (
                order.get(e["group"], 3 if not e["group"].startswith("L2") else 4),
                e["group"]))
            self._json(200, {"groups": groups})
        elif path == "/api/goes/captures":
            caps = get_index()
            grp = params.get("group")
            sector = params.get("sector")
            if grp:
                caps = [c for c in caps if c["group"] == grp]
            elif sector:
                caps = [c for c in caps if c["sector"] == sector]
            try:
                n = int(params.get("recent", "0"))
            except ValueError:
                n = 0
            self._json(200, {"captures": caps[:n] if n > 0 else caps,
                             "total": len(caps), "preferred": PREFERRED})
        elif path == "/api/goes/legend":
            self._json(200, legend_for_group(params.get("group", "")) or {})
        elif path == "/api/goes/describe":
            self._json(200, {"desc": describe_image(params.get("comp", ""))})
        elif path == "/api/goes/anim":
            try:
                n = int(params.get("n", "18")); ms = int(params.get("ms", "250"))
            except ValueError:
                n, ms = 18, 250
            ms = max(40, min(2000, ms))
            fmt = "gif" if params.get("fmt") == "gif" else "webp"
            p = ensure_anim(params.get("group", ""), params.get("comp", ""), n, ms, fmt,
                            view=params.get("view", ""))
            self._file(p, max_age=300) if p else self._json(404, {"error": "need >= 2 frames"})
        elif path == "/api/goes/wxlayer/index":
            self._json(200, wxlayer_index())
        elif path.startswith("/api/goes/wxlayer/warp/"):
            rel = path[len("/api/goes/wxlayer/warp/"):]
            p = ensure_wxwarp(rel)
            self._file(p, max_age=86400) if p else self._json(404, {"error": "not found"})
        elif path.startswith("/api/goes/image/thumb/"):
            rel = path[len("/api/goes/image/thumb/"):]
            t = ensure_thumb(rel)
            self._file(t) if t else self._json(404, {"error": "not found"})
        elif path.startswith("/api/goes/image/preview/"):
            rel = path[len("/api/goes/image/preview/"):]
            p = ensure_preview(rel)
            self._file(p) if p else self._json(404, {"error": "not found"})
        elif path.startswith("/api/goes/image/view/"):
            view, _, rel = path[len("/api/goes/image/view/"):].partition("/")
            p = ensure_view(rel, view, overlay=params.get("overlay") == "1")
            self._file(p) if p else self._json(404, {"error": "not found"})
        elif path.startswith("/api/goes/image/"):
            rel = path[len("/api/goes/image/"):]
            if params.get("overlay") == "1":      # gallery toggle: annotate on demand
                rel = _ensure_overlay(rel) or rel
            p = _safe_path(rel)
            self._file(p) if p else self._json(404, {"error": "not found"})
        elif path == "/api/goes/space":
            try:
                du = shutil.disk_usage(ARCHIVE)
                free_gb = round(du.free / 1e9, 1)
                used_gb = round(du.used / 1e9, 1)
            except OSError:
                free_gb = used_gb = None
            self._json(200, {"free_gb": free_gb, "used_gb": used_gb,
                             "captures": len(get_index()),
                             "cbor2": cbor2 is not None})
        else:
            self._json(404, {"error": "not found"})


def _geocolor_fetch(url, mtime_ref):
    """Conditional GET → (jpeg_bytes|None, last_modified_ts|None). None body on
    304 (still current) — the caller keeps its derived files."""
    import email.utils
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "goes-archive-gallery/1.0"})
    if mtime_ref is not None:
        req.add_header("If-Modified-Since",
                       email.utils.formatdate(mtime_ref, usegmt=True))
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            data = r.read()
            lm = r.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, None
        raise
    if data[:3] != b"\xff\xd8\xff":                        # JPEG magic — sane body
        return None, None
    ts = None
    if lm:
        try:
            import email.utils as eu
            ts = eu.parsedate_to_datetime(lm).timestamp()
        except (TypeError, ValueError):
            pass
    return data, ts


def _geocolor_save(im, path, ts):
    tmp = path + ".tmp"
    im.convert("RGB").save(tmp, "JPEG", quality=86, optimize=True)
    os.replace(tmp, path)
    if ts:
        os.utime(path, (ts, ts))


def _geocolor_loop():
    """Background worker: keep the NOAA-CDN GeoColor views fresh (10-min disk +
    5-min CONUS sector). One full-res disk download yields both the display disk
    AND the Cape crop (same ABI fixed-grid CROP_BOX as the self-received
    headline). File mtimes carry the CDN's Last-Modified (scan age, not fetch age)."""
    import io
    os.makedirs(GEOCOLOR_DIR, exist_ok=True)
    while True:
        try:
            mref = None
            try:
                mref = os.path.getmtime(GEOCOLOR_PATH)
            except OSError:
                pass
            data, ts = _geocolor_fetch(GEOCOLOR_FULL_URL, mref)
            if data:
                # Persist the raw full-res jpg (single overwritten file) — the
                # wxlayer warp reads it on the synthetic 5424 fixed grid.
                tmp = GEOCOLOR_FULLRES_PATH + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, GEOCOLOR_FULLRES_PATH)
                if ts:
                    os.utime(GEOCOLOR_FULLRES_PATH, (ts, ts))
                with _GEN_SEM:                 # 5424² decode — bounded like the rest
                    with Image.open(io.BytesIO(data)) as im:
                        im.load()
                        cape = im.crop(CROP_BOX)
                        disk = im.copy()
                        disk.thumbnail((1400, 1400))
                _geocolor_save(cape, GEOCOLOR_CAPE_PATH, ts)
                _geocolor_save(disk, GEOCOLOR_PATH, ts)
        except Exception as e:
            log(f"geocolor disk fetch failed: {e}")
        try:
            mref = None
            try:
                mref = os.path.getmtime(GEOCOLOR_CONUS_PATH)
            except OSError:
                pass
            data, ts = _geocolor_fetch(GEOCOLOR_CONUS_URL, mref)
            if data:
                with _GEN_SEM:
                    import io
                    with Image.open(io.BytesIO(data)) as im:
                        im.thumbnail((1600, 1600))
                        _geocolor_save(im, GEOCOLOR_CONUS_PATH, ts)
        except Exception as e:
            log(f"geocolor conus fetch failed: {e}")
        time.sleep(GEOCOLOR_REFRESH_S)


def main():
    os.makedirs(DERIVED, exist_ok=True)
    threading.Thread(target=_pregen_loop, daemon=True, name="pregen").start()
    threading.Thread(target=_geocolor_loop, daemon=True, name="geocolor").start()
    log(f"goes-gallery on :{PORT} archive={ARCHIVE} sat={SAT} "
        f"preferred={PREFERRED} crop={CROP_BOX} cbor2={cbor2 is not None} "
        f"home_scan={HOME_SCAN} thumb={THUMB_W} preview={PREVIEW_W}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
