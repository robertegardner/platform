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
import p25_db  # noqa: E402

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
MIN_TRANSCRIBE_SEC = 1.0
MAX_ATTEMPTS = 3
WHISPER_COOLDOWN = 60
LIVE_JSONL_MAX_AGE = 900
CONT_BYTES_PER_SEC = 4000        # /ems.mp3 is 32 kbps CBR
CONT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})(\d{2})\.mp3$")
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
