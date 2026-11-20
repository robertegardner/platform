#!/usr/bin/env python3
"""p25-archive: transcribe, prune, and serve the P25 call archive (scanner-compute / .83).
platform-managed — terraform re-apply rewrites it; tune via env (p25-archive.env).

Data (P25ARCH_DIR, default /var/lib/p25-archive):
  archive.db                      calls + FTS5 + incidents (p25_db)
  clips/YYYY-MM-DD/*.mp3          per-call clips (p25-recorder), 7 days
  continuous/YYYY-MM-DD_HHMMSS.mp3  /ems.mp3 segments (p25-continuous), 48 h;
                                  named by START time so a mid-hour restart
                                  starts a new file instead of overwriting
  incidents/<id>/                 kept spans: clips/, continuous/, incident.json
                                  — copies, so the pruner never has to care

  live_filter.json                shared live talkgroup filter (live_filter.py)

Threads: a transcriber (newest-first, backfills the 7-day window when the
sometimes-on Whisper GPU host returns; gives up on a clip after MAX_ATTEMPTS
rejections), an hourly pruner (age + P25ARCH_MAX_BYTES cap), and the HTTP API +
timeline page on 127.0.0.1:8083 (reached only via scanner-api's /archive proxy,
which applies the off-LAN write guard).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_filter  # noqa: E402
import p25_db  # noqa: E402
import rr_import  # noqa: E402
import tg_activity  # noqa: E402
import tg_overrides  # noqa: E402
import tg_http  # noqa: E402
import tg_store  # noqa: E402

BASE = Path(os.environ.get("P25ARCH_DIR", "/var/lib/p25-archive"))
PORT = int(os.environ.get("P25ARCH_PORT", "8083"))
BIND = os.environ.get("P25ARCH_BIND", "127.0.0.1")
CLIP_DAYS = float(os.environ.get("P25ARCH_CLIP_DAYS", "7"))
CONT_HOURS = float(os.environ.get("P25ARCH_CONT_HOURS", "48"))
MAX_BYTES = int(float(os.environ.get("P25ARCH_MAX_BYTES", "4e9")))
WHISPER_URL = os.environ.get("WHISPER_URL", "").rstrip("/")
WHISPER_TOKEN = os.environ.get("WHISPER_TOKEN", "")
TRANSCRIPTS_DIR = Path(os.environ.get("TRANSCRIPTS_DIR", "/var/lib/scanner-compute/transcripts"))
R2_HISTORY = Path(os.environ.get("R2_HISTORY", "/var/lib/scanner-compute/r2-history.jsonl"))
TGID_TAGS = Path(os.environ.get("TGID_TAGS", "/opt/scanner-compute/moswin-tgid-tags.tsv"))
HTML_PATH = Path(os.environ.get("P25ARCH_HTML",
                                os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                             "p25_archive.html")))
TG_HTML_PATH = Path(os.environ.get("P25ARCH_TG_HTML", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "p25_talkgroups.html")))
TG_JS_PATH = Path(os.environ.get("P25ARCH_TG_JS", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "tg_edit.js")))
TG_OVERRIDES = os.environ.get("TG_OVERRIDES")            # default: <base>/talkgroup_overrides.csv
RID_OVERRIDES = os.environ.get("RID_OVERRIDES")          # default: <base>/rid_overrides.csv
INFER_ENABLED = os.environ.get("INFER_ENABLED", "true").lower() not in ("0", "false", "no")
RR_ENV = os.environ.get("RR_ENV", "/etc/scanner-compute/rr.env")
RR_SYNC_DAYS = float(os.environ.get("RR_SYNC_DAYS", "7"))
RR_RETRY_HOURS = float(os.environ.get("RR_RETRY_HOURS", "6"))
RR_ZIP = os.environ.get("RR_ZIP", "63701")
RR_SID = os.environ.get("RR_SID") or None
EVENTS_PATH = os.environ.get("EVENTS_PATH", "/var/lib/scanner-compute/call-events.jsonl")
TG_GIT = {"repo": os.environ.get("TG_GIT_REPO", "/var/lib/p25-archive/git"),
          "url": os.environ.get("TG_GIT_URL", "git@github.com:robertegardner/platform.git"),
          "key": os.environ.get("TG_GIT_KEY", "/etc/scanner-compute/p25-deploy_key"),
          "branch": os.environ.get("TG_GIT_BRANCH", "talkgroup-overrides")}
MIN_TRANSCRIBE_SEC = 1.0
MAX_ATTEMPTS = 3
WHISPER_COOLDOWN = 60
LIVE_JSONL_MAX_AGE = 900
CONT_BYTES_PER_SEC = 4000        # /ems.mp3 is 32 kbps CBR
CONT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})(\d{2})\.mp3$")
FILTER_PATH = os.environ.get("P25FILT_PATH")             # default: <base>/live_filter.json
LIVE_WINDOW_SEC = 300            # /api/archive/live never reaches further back
NAME_RE = re.compile(r"^[\w.-]+\.mp3$")
MAX_SPAN = 8 * 86400
MAX_INCIDENT_SPAN = 12 * 3600


def log(msg):
    print(f"p25-archive: {msg}", flush=True)


# ---- transcription ---------------------------------------------------------
def _multipart(field, filename, data):
    b = uuid.uuid4().hex
    head = (f"--{b}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n")
    return head.encode() + data + f"\r\n--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


def whisper_transcribe(pcm, url=None, token=None, timeout=60):
    """POST 16 kHz s16le mono PCM to the faster-whisper service (same contract as
    transcribe.py). -> ("ok", text) | ("bad", None) the service rejected this
    audio | ("down", None) unreachable (caller backs off)."""
    url = WHISPER_URL if url is None else url
    token = WHISPER_TOKEN if token is None else token
    if not url:
        return ("down", None)
    body, ctype = _multipart("audio", "call.pcm", pcm)
    req = urllib.request.Request(f"{url}/transcribe", data=body, method="POST",
                                 headers={"Content-Type": ctype,
                                          "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return ("ok", (json.load(r).get("text") or "").strip())
    except urllib.error.HTTPError as e:
        log(f"whisper HTTP {e.code}")
        if e.code >= 500 or e.code in (401, 403, 429):
            return ("down", None)
        return ("bad", None)
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"whisper unreachable: {e}")
        return ("down", None)


def decode_clip(path):
    try:
        p = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
                            "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
        return p.stdout or None
    except (subprocess.SubprocessError, OSError):
        return None


class Transcriber:
    def __init__(self, conn, whisper=whisper_transcribe, decode=decode_clip,
                 jsonl_dir=TRANSCRIPTS_DIR, now=time.time):
        self.conn, self.whisper, self.decode = conn, whisper, decode
        self.jsonl_dir, self.now = Path(jsonl_dir), now
        self.down_until = 0.0

    def run_once(self, batch=20):
        """Transcribe up to `batch` calls, newest first. -> number transcribed."""
        if self.now() < self.down_until:
            return 0
        p25_db.mark_short(self.conn, MIN_TRANSCRIBE_SEC)
        done = 0
        for c in p25_db.untranscribed(self.conn, batch, MAX_ATTEMPTS, MIN_TRANSCRIBE_SEC):
            pcm = self.decode(c["path"])
            if not pcm:
                p25_db.bump_attempt(self.conn, c["id"])
                continue
            status, text = self.whisper(pcm)
            if status == "down":
                self.down_until = self.now() + WHISPER_COOLDOWN
                break
            if status == "bad":
                p25_db.bump_attempt(self.conn, c["id"])
                continue
            p25_db.set_transcript(self.conn, c["id"], text)
            done += 1
            if text and self.now() - c["start_ts"] <= LIVE_JSONL_MAX_AGE:
                self._append_jsonl(c, text)
        return done

    def _append_jsonl(self, c, text):
        t = datetime.fromtimestamp(c["start_ts"], timezone.utc)
        entry = {"ts": t.strftime("%Y-%m-%dT%H:%M:%S"), "source": "call",
                 "context": c["talkgroup"] or "MOSWIN P25", "tgid": c["tgid"],
                 "talkgroup": c["talkgroup"], "call_id": c["id"], "text": text}
        try:
            self.jsonl_dir.mkdir(parents=True, exist_ok=True)
            with open(self.jsonl_dir / f"{t:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError as e:
            log(f"jsonl append failed: {e}")


# ---- files: continuous segments, sizes ------------------------------------
def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _dir_bytes(d):
    return sum(_size(p) for p in Path(d).rglob("*") if p.is_file())


def cont_files(base):
    """[(start_epoch, path)] for continuous segments, oldest first."""
    out = []
    for p in (Path(base) / "continuous").glob("*.mp3"):
        m = CONT_RE.match(p.name)
        if m:
            start = datetime.strptime(f"{m[1]} {m[2]}{m[3]}{m[4]}", "%Y-%m-%d %H%M%S")
            out.append((start.replace(tzinfo=timezone.utc).timestamp(), p))
    return sorted(out)


def cont_duration(path):
    return _size(path) / CONT_BYTES_PER_SEC


def continuous_at(base, ts):
    """The segment holding `ts` -> {url, offset_sec, start_ts}, or None (gap)."""
    best = None
    for start, p in cont_files(base):
        if start <= ts < start + cont_duration(p):
            best = (start, p)
    if not best:
        return None
    start, p = best
    return {"url": f"/api/archive/continuous/{p.name}", "offset_sec": ts - start,
            "start_ts": start}


# ---- pruning ---------------------------------------------------------------
def prune(conn, base, now, clip_days=CLIP_DAYS, cont_hours=CONT_HOURS, max_bytes=MAX_BYTES):
    """Age out clips + continuous, then enforce the size cap: oldest clips first,
    then oldest continuous (never the newest segment — it's being written).
    incidents/ is never touched. -> files removed."""
    base = Path(base)
    removed = 0
    for path in p25_db.delete_calls_before(conn, now - clip_days * 86400):
        _unlink(path)
        removed += 1
    for start, p in cont_files(base):
        if start + cont_duration(p) < now - cont_hours * 3600:
            _unlink(p)
            removed += 1
    total = _dir_bytes(base / "clips") + _dir_bytes(base / "continuous")
    while total > max_bytes:
        batch = p25_db.oldest_calls(conn, 200)
        if not batch:
            break
        for _cid, path in batch:
            total -= _size(path)
            _unlink(path)
            removed += 1
            if total <= max_bytes:
                batch = batch[:batch.index((_cid, path)) + 1]
                break
        p25_db.delete_call_ids(conn, [cid for cid, _ in batch])
    if total > max_bytes:
        for _start, p in cont_files(base)[:-1]:
            if total <= max_bytes:
                break
            total -= _size(p)
            _unlink(p)
            removed += 1
    for d in (base / "clips").glob("*"):
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    return removed


# ---- coverage --------------------------------------------------------------
def _merge(spans, join=60.0):
    out = []
    for s, e in sorted(spans):
        if out and s - out[-1][1] <= join:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def mode_bands(history_path, t0, t1, now):
    """Non-P25 discone periods from r2-history.jsonl -> [[start, end, mode]]."""
    ev = []
    try:
        with open(history_path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                    ev.append((float(d["ts"]), str(d["mode"])))
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        return []
    ev.sort()
    out = []
    for i, (ts, mode) in enumerate(ev):
        end = ev[i + 1][0] if i + 1 < len(ev) else now
        if mode != "p25" and end >= t0 and ts <= t1:
            out.append([max(ts, t0), min(end, t1), mode])
    return out


def coverage(conn, base, t0, t1, history_path, now):
    calls = [[c["start_ts"], c["end_ts"]] for c in p25_db.calls_between(conn, t0, t1)]
    cont = []
    for start, p in cont_files(base):
        end = start + cont_duration(p)
        if end >= t0 and start <= t1:
            cont.append([start, end])
    return {"calls": _merge(calls), "continuous": _merge(cont, join=5.0),
            "modes": mode_bands(history_path, t0, t1, now)}


# ---- incidents -------------------------------------------------------------
def create_incident(conn, base, name, note, t0, t1, now):
    """Keep a span forever: copy its clips + overlapping continuous segments and
    snapshot the calls (with transcripts) into incidents/<id>/incident.json."""
    iid = p25_db.create_incident(conn, name, note, t0, t1, now)
    d = Path(base) / "incidents" / str(iid)
    try:
        (d / "clips").mkdir(parents=True, exist_ok=True)
        (d / "continuous").mkdir(exist_ok=True)
        calls = []
        for c in p25_db.calls_between(conn, t0, t1):
            src = Path(c.pop("path"))
            if src.exists():
                shutil.copy2(src, d / "clips" / src.name)
            c["clip"] = src.name
            calls.append(c)
        conts = []
        for start, p in cont_files(base):
            if start <= t1 and start + cont_duration(p) >= t0:
                shutil.copy2(p, d / "continuous" / p.name)
                conts.append({"name": p.name, "start_ts": start, "duration": cont_duration(p)})
        snap = {"id": iid, "name": name, "note": note, "start_ts": t0, "end_ts": t1,
                "created_ts": now, "calls": calls, "continuous": conts}
        (d / "incident.json").write_text(json.dumps(snap), encoding="utf-8")
    except Exception:
        delete_incident(conn, base, iid)
        raise
    return iid


def read_incident(base, iid):
    try:
        return json.loads((Path(base) / "incidents" / str(int(iid)) / "incident.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def delete_incident(conn, base, iid):
    p25_db.delete_incident(conn, iid)
    shutil.rmtree(Path(base) / "incidents" / str(int(iid)), ignore_errors=True)


# ---- talkgroup names -------------------------------------------------------
def load_talkgroups(path=TGID_TAGS):
    """tgid -> {name, category}; category is the trailing '(Police)' etc."""
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2 or not parts[0].strip().isdigit():
                    continue
                name = parts[1].strip()
                m = re.search(r"\(([^)]+)\)\s*$", name)
                out[parts[0].strip()] = {"name": name,
                                         "category": m[1].lower() if m else "other"}
    except OSError:
        pass
    return out


# ---- HTTP ------------------------------------------------------------------
def filter_payload(conn, cfg, now):
    """The live filter + every talkgroup worth showing in the drawer: listed in
    the filter or heard in the last 7 days, newest-heard first."""
    filt = live_filter.load(cfg.filter_path)
    recent = p25_db.tg_recent(conn, now - 7 * 86400, now - 86400)
    res = cfg.store(conn).resolve_all()
    rows = []
    for t in set(filt.tg) | set(recent):
        r = res.get(t) or tg_store.resolve(t, infer=cfg.infer)
        a = recent.get(t, {})
        rows.append({"tgid": t, "label": r["label"], "group": r["group"],
                     "last_heard": a.get("last_heard"), "calls_24h": a.get("calls_24h", 0),
                     "state": filt.tg.get(t)})
    rows.sort(key=lambda x: (x["last_heard"] is None, -(x["last_heard"] or 0), x["tgid"]))
    d = filt.to_dict()
    d["talkgroups"] = rows
    return d


def live_payload(conn, cfg, after, now):
    """New finished calls for the call-by-call player. after=None (fresh player)
    or an id past the end (DB recreated / stale tab) -> just the resync point."""
    top = p25_db.max_call_id(conn)
    if after is None or after > top:
        return {"calls": [], "last_id": top}
    rows = p25_db.calls_after(conn, after, now - LIVE_WINDOW_SEC)
    filt = live_filter.load(cfg.filter_path)
    keep = [c for c in rows if filt.allows(c["tgid"])]
    res = cfg.store(conn).resolve_all() if keep else {}
    out = []
    for c in keep:
        lr = res.get(c["tgid"]) if c["tgid"] is not None else None
        out.append({"id": c["id"], "start_ts": c["start_ts"], "duration": c["duration"],
                    "tgid": c["tgid"],
                    "label": lr["label"] if lr else (c["talkgroup"] or "unknown talkgroup"),
                    "url": f"/api/archive/clip/{c['id']}"})
    return {"calls": out, "last_id": rows[-1]["id"] if rows else after}


class Cfg:
    def __init__(self, base, db_path, history, tags, html, tg_overrides_path=None,
                 rid_overrides_path=None, infer=True, events=None, rr_env=None, tg_html=None,
                 tg_js=None, git=None, rr_zip="63701", rr_sid=None, filter_path=None):
        self.base, self.db_path = Path(base), str(db_path)
        self.history, self.tags, self.html = Path(history), Path(tags), Path(html)
        self.tg_over = tg_overrides.OverrideFile(
            tg_overrides_path or self.base / "talkgroup_overrides.csv", tg_overrides.TG_FIELDS)
        self.rid_over = tg_overrides.OverrideFile(
            rid_overrides_path or self.base / "rid_overrides.csv", tg_overrides.RID_FIELDS)
        self.infer = infer
        self.events = Path(events) if events else None
        self.rr_env = rr_env or str(self.base / "rr.env")
        self.rr_zip, self.rr_sid = rr_zip, rr_sid
        self.tg_html = Path(tg_html) if tg_html else self.html.with_name("p25_talkgroups.html")
        self.tg_js = Path(tg_js) if tg_js else self.html.with_name("tg_edit.js")
        self.git = git or {"repo": str(self.base / "git"), "url": "", "key": None,
                           "branch": "talkgroup-overrides"}
        self.filter_path = Path(filter_path) if filter_path else self.base / "live_filter.json"

    def store(self, conn):
        return tg_store.TgStore(conn, self.tg_over, self.rid_over, self.infer, self.tags)


def tg_bootstrap(cfg):
    conn = p25_db.connect(cfg.db_path)
    try:
        tg_store.init(conn)
        n = tg_overrides.migrate_tags_tsv(cfg.tags, cfg.tg_over)
        if n is not None:
            log(f"tg: migrated {n} hand label(s) from {cfg.tags} -> {cfg.tg_over.path}")
        cfg.store(conn).after_change()
    finally:
        conn.close()


def tg_tick(cfg, conn, state, now):
    store = cfg.store(conn)
    changed = False
    while True:
        r = tg_activity.aggregate(conn)
        for t in r["new_tgids"]:
            log(f"tg: first heard {t} ({store.resolve(t)['label']})")
            changed = True
        if not r["calls"]:
            break
    if cfg.events:
        tg_activity.ingest_encrypted(conn, cfg.events)
    seen = state.setdefault("mismatch", {})
    for row in store.rows():
        m = row["mismatch"]
        key = (m["observed"] if m else None)
        if seen.get(row["tgid"]) != key:
            if m:
                log(f"tg: mismatch {row['tgid']} prefix={m['expected']} RIDs mostly"
                    f" {m['observed']} ({m['share']:.0%})")
            seen[row["tgid"]] = key
    last = float(tg_store.get_meta(conn, "rr_last_sync_ts", "0"))
    try:
        err_ts = float(json.loads(tg_store.get_meta(conn, "rr_last_error", "{}")).get("ts", 0))
    except (ValueError, TypeError, AttributeError):
        err_ts = 0.0
    if now - last >= RR_SYNC_DAYS * 86400 and now - err_ts >= RR_RETRY_HOURS * 3600:
        client = rr_import.client_from_env(cfg.rr_env)
        if client:
            try:
                rows = rr_import.fetch_moswin(client, conn, cfg.rr_zip, cfg.rr_sid)
                c = store.rr_apply(rows, now)
                tg_store.set_meta(conn, "rr_last_sync", json.dumps(dict(c, ts=now, via="api")))
                tg_store.set_meta(conn, "rr_last_sync_ts", now)
                tg_store.set_meta(conn, "rr_last_error", "null")
                log(f"tg: RR sync added={c['added']} updated={c['updated']}"
                    f" unchanged={c['unchanged']}")
                changed = False                  # rr_apply already published
            except Exception as e:  # noqa: BLE001
                tg_store.set_meta(conn, "rr_last_error", json.dumps({"ts": now, "error": str(e)}))
                log(f"tg: RR sync failed: {e}")
    # Hand-edited overrides CSVs (vim on .83, a git checkout) -> republish. The
    # first tick only records the mtimes (tg_bootstrap just published).
    mt = state.setdefault("over_mtime", {})
    for name, ov in (("tg", cfg.tg_over), ("rid", cfg.rid_over)):
        try:
            m = os.stat(ov.path).st_mtime_ns
        except OSError:
            m = None
        if name in mt and mt[name] != m:
            log(f"tg: {ov.path} changed on disk - republishing")
            changed = True
        mt[name] = m
    if changed:
        store.after_change()


def tg_loop(cfg, stop, period=30):
    conn, state = None, {}
    while not stop.is_set():
        try:
            if not state.get("bootstrapped"):
                tg_bootstrap(cfg)
                state["bootstrapped"] = True
            if conn is None:
                conn = p25_db.connect(cfg.db_path, init=False)
            tg_tick(cfg, conn, state, time.time())
        except Exception as e:  # noqa: BLE001
            log(f"tg loop: {e}")
        stop.wait(period)


def _float(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _range(q, now):
    t1 = _float(q.get("to", [""])[0], now)
    t0 = _float(q.get("from", [""])[0], t1 - 3600)
    if t0 > t1:
        t0, t1 = t1, t0
    return max(t0, t1 - MAX_SPAN), t1


def serve_file(h, path, ctype="audio/mpeg"):
    try:
        f = open(path, "rb")
    except OSError:
        return h._json(404, {"error": "not found"})
    try:
        size = os.fstat(f.fileno()).st_size
    except OSError:
        f.close()
        return h._json(404, {"error": "not found"})
    start, end, code = 0, size - 1, 200
    m = re.match(r"bytes=(\d*)-(\d*)$", (h.headers.get("Range") or "").strip())
    if m and (m[1] or m[2]):
        if m[1]:
            start = int(m[1])
            end = min(int(m[2]), size - 1) if m[2] else size - 1
        else:
            start = max(0, size - int(m[2]))
        if start > end or start >= size:
            f.close()
            h.send_response(416)
            h.send_header("Content-Range", f"bytes */{size}")
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        code = 206
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Accept-Ranges", "bytes")
    h.send_header("Content-Length", str(end - start + 1))
    h.send_header("Cache-Control", "no-cache")
    if code == 206:
        h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    h.end_headers()
    try:
        f.seek(start)
        left = end - start + 1
        while left > 0:
            try:
                chunk = f.read(min(65536, left))
            except OSError as e:
                log(f"serve_file read error: {e}")
                break
            if not chunk:
                break
            try:
                h.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                break
            left -= len(chunk)
    finally:
        f.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "p25-archive/1.0"

    def log_message(self, fmt, *args):
        pass

    def send_response(self, code, message=None):
        self._started = True
        super().send_response(code, message)

    def _json(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}") if n else {}
        except ValueError:
            return None

    def do_GET(self):
        self._started = False
        cfg = self.server.cfg
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        if p == "/archive/talkgroups":
            return tg_http.serve_page(self, cfg.tg_html, "text/html; charset=utf-8")
        if p == "/archive/tg_edit.js":
            return tg_http.serve_page(self, cfg.tg_js, "application/javascript; charset=utf-8")
        if p in ("/archive", "/archive/", "/archive/incidents") or \
                re.match(r"^/archive/incidents/\d+$", p):
            try:
                data = cfg.html.read_bytes()
            except OSError:
                return self._json(500, {"error": "page missing"})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if not p.startswith("/api/archive/"):
            return self._json(404, {"error": "not found"})
        r = p[len("/api/archive/"):]
        now = time.time()
        conn = p25_db.connect(cfg.db_path, init=False)
        try:
            try:
                if r == "filter":
                    return self._json(200, filter_payload(conn, cfg, now))
                if r == "live":
                    a = q.get("after", [""])[0]
                    after = int(a) if re.fullmatch(r"\d+", a, re.ASCII) else None
                    return self._json(200, live_payload(conn, cfg, after, now))
                if tg_http.handle_get(self, cfg, r, q, conn, now):
                    return
                if r == "calls":
                    t0, t1 = _range(q, now)
                    tg = [int(x) for x in q.get("tg", [""])[0].split(",")
                          if re.fullmatch(r"\d+", x.strip(), re.ASCII)]
                    calls = p25_db.calls_between(conn, t0, t1, tg or None)
                    res = cfg.store(conn).resolve_all()
                    for c in calls:
                        lr = res.get(c["tgid"]) if c["tgid"] is not None else None
                        c["label"] = lr["label"] if lr else c["talkgroup"]
                        c["label_source"] = lr["source"] if lr else None
                    return self._json(200, {"from": t0, "to": t1, "calls": calls})
                if r == "search":
                    limit = int(min(500, max(1, _float(q.get("limit", ["50"])[0], 50))))
                    text = q.get("q", [""])[0]
                    return self._json(200, {"q": text, "results": p25_db.search(conn, text, limit)})
                if r == "coverage":
                    t0, t1 = _range(q, now)
                    return self._json(200, coverage(conn, cfg.base, t0, t1, cfg.history, now))
                if r == "talkgroups":
                    res = cfg.store(conn).resolve_all()
                    return self._json(200, {str(t): {"name": v["label"], "label": v["label"],
                                                     "source": v["source"],
                                                     "confidence": v["confidence"],
                                                     "category": v["group"], "group": v["group"]}
                                            for t, v in res.items()})
                if r == "incidents":
                    return self._json(200, {"incidents": p25_db.list_incidents(conn)})
                if r == "continuous":
                    ts = _float(q.get("ts", [""])[0])
                    res = continuous_at(cfg.base, ts) if ts is not None else None
                    return self._json(200, res) if res else \
                        self._json(404, {"error": "no continuous audio at that time"})
                m = re.match(r"^clip/(\d+)$", r)
                if m:
                    c = p25_db.get_call(conn, int(m[1]))
                    return serve_file(self, c["path"]) if c else self._json(404, {"error": "not found"})
                m = re.match(r"^continuous/([^/]+)$", r)
                if m and CONT_RE.match(m[1]):
                    return serve_file(self, cfg.base / "continuous" / m[1])
                m = re.match(r"^incidents/(\d+)$", r)
                if m:
                    inc = read_incident(cfg.base, int(m[1]))
                    return self._json(200, inc) if inc else self._json(404, {"error": "not found"})
                m = re.match(r"^incidents/(\d+)/(clips|continuous)/([^/]+)$", r)
                if m and NAME_RE.match(m[3]):
                    return serve_file(self, cfg.base / "incidents" / m[1] / m[2] / m[3])
                return self._json(404, {"error": "not found"})
            except Exception as e:  # noqa: BLE001
                log(f"api error: {e}")
                if not self._started:
                    return self._json(500, {"error": "internal error"})
                else:
                    self.close_connection = True
        finally:
            conn.close()

    def do_POST(self):
        self._started = False
        cfg = self.server.cfg
        path = urlparse(self.path).path
        # CSRF hardening (same rule as tg_http): a cross-site <form> cannot send
        # application/json without a preflight this server never answers.
        if path in ("/api/archive/filter", "/api/archive/incidents"):
            ctype = (self.headers.get("Content-Type") or "").strip().lower()
            if not ctype.startswith("application/json"):
                return self._json(415, {"error": "Content-Type must be application/json"})
        if path == "/api/archive/filter":
            body = self._body()
            if isinstance(body, dict):
                if "default" not in body:
                    return self._json(400, {"error": "default required"})
                body.pop("updated", None)  # save() stamps it; never trust the client
            try:
                filt = live_filter.validate(body)
            except live_filter.FilterError as e:
                return self._json(400, {"error": str(e)})
            try:
                live_filter.save(cfg.filter_path, filt)
            except OSError as e:
                log(f"filter save failed: {e}")
                return self._json(500, {"error": "filter save failed"})
            return self._json(200, filt.to_dict())
        if tg_http.handle_post(self, cfg, path):
            return
        if path != "/api/archive/incidents":
            return self._json(404, {"error": "not found"})
        d = self._body()
        if not isinstance(d, dict):
            return self._json(400, {"error": "JSON body required"})
        name = str(d.get("name") or "").strip()[:200]
        note = str(d.get("note") or "").strip()[:2000]
        t0, t1 = _float(d.get("from")), _float(d.get("to"))
        if not name or t0 is None or t1 is None or t1 <= t0 or t1 - t0 > MAX_INCIDENT_SPAN:
            return self._json(400, {"error": "name, from < to, span <= 12 h required"})
        conn = p25_db.connect(cfg.db_path, init=False)
        try:
            try:
                iid = create_incident(conn, cfg.base, name, note, t0, t1, time.time())
            except Exception as e:  # noqa: BLE001
                log(f"incident create failed: {e}")
                if not self._started:
                    return self._json(500, {"error": "could not keep incident"})
                else:
                    self.close_connection = True
                    return
            log(f"incident {iid} kept: {name!r}")
            return self._json(201, {"id": iid})
        finally:
            conn.close()

    def do_DELETE(self):
        self._started = False
        cfg = self.server.cfg
        if tg_http.handle_delete(self, cfg, urlparse(self.path).path):
            return
        m = re.match(r"^/api/archive/incidents/(\d+)$", urlparse(self.path).path)
        if not m:
            return self._json(404, {"error": "not found"})
        conn = p25_db.connect(cfg.db_path, init=False)
        try:
            try:
                delete_incident(conn, cfg.base, int(m[1]))
            except Exception as e:  # noqa: BLE001
                log(f"incident delete failed: {e}")
                if not self._started:
                    return self._json(500, {"error": "could not delete incident"})
                else:
                    self.close_connection = True
                    return
            return self._json(200, {"ok": True})
        finally:
            conn.close()


def make_server(cfg, bind=BIND, port=PORT):
    p25_db.connect(cfg.db_path).close()          # ensure schema before serving
    try:
        tg_bootstrap(cfg)
    except Exception as e:  # noqa: BLE001
        log(f"tg: bootstrap failed: {e}")
    srv = ThreadingHTTPServer((bind, port), Handler)
    srv.daemon_threads = True
    srv.cfg = cfg
    return srv


# ---- main ------------------------------------------------------------------
def transcribe_loop(cfg, stop, make=None, retry_sec=30):
    """Build the Transcriber INSIDE the retry loop: a DB open failure at startup
    must not kill the thread for the process lifetime."""
    make = make or (lambda: Transcriber(p25_db.connect(cfg.db_path)))
    t = None
    while not stop.is_set():
        if t is None:
            try:
                t = make()
            except Exception as e:  # noqa: BLE001
                log(f"transcriber: DB unavailable ({e}); retry in {retry_sec}s")
                stop.wait(retry_sec)
                continue
        try:
            n = t.run_once()
        except Exception as e:  # noqa: BLE001
            log(f"transcriber: {e}")
            n = 0
        stop.wait(2 if n else 10)


def prune_loop(cfg, stop):
    conn = p25_db.connect(cfg.db_path, init=False)
    while not stop.is_set():
        try:
            n = prune(conn, cfg.base, time.time())
            if n:
                log(f"pruned {n} file(s)")
        except Exception as e:  # noqa: BLE001
            log(f"pruner: {e}")
        stop.wait(3600)


def main():
    for sub in ("clips", "continuous", "incidents"):
        (BASE / sub).mkdir(parents=True, exist_ok=True)
    cfg = Cfg(BASE, p25_db.DB_PATH, R2_HISTORY, TGID_TAGS, HTML_PATH,
              tg_overrides_path=TG_OVERRIDES, rid_overrides_path=RID_OVERRIDES,
              infer=INFER_ENABLED, events=EVENTS_PATH, rr_env=RR_ENV, tg_html=TG_HTML_PATH,
              tg_js=TG_JS_PATH, git=TG_GIT, rr_zip=RR_ZIP, rr_sid=RR_SID,
              filter_path=FILTER_PATH)
    srv = make_server(cfg)
    stop = threading.Event()
    threading.Thread(target=transcribe_loop, args=(cfg, stop), daemon=True,
                     name="transcribe").start()
    threading.Thread(target=prune_loop, args=(cfg, stop), daemon=True, name="prune").start()
    threading.Thread(target=tg_loop, args=(cfg, stop), daemon=True, name="talkgroups").start()
    log(f"serving {BIND}:{PORT}, archive {BASE}, whisper {WHISPER_URL or '(none)'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    stop.set()


if __name__ == "__main__":
    main()
