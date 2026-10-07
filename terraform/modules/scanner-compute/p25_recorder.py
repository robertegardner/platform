#!/usr/bin/env python3
"""p25-recorder: tap op25's UDP audio, forward it untouched to liquidsoap, and
cut per-call clips into the P25 archive (scanner-compute / .83).
platform-managed — terraform re-apply rewrites it; tune via env.

op25 (-w) sends each TDMA slot's audio to its own UDP port: slot A -> 23456,
slot B -> 23457. A datagram is a 320-byte frame (160 x s16le mono @ 8 kHz =
20 ms) or a 2-byte int16 flag (0 = drain = end of transmission, 1 = drop).
audio.py binds port P and P+1, so liquidsoap listens on 23460/23461 and this
process owns 23456/23457.

Forwarding comes first and never waits on anything: the socket loop does
sendto() and then offers the datagram to a bounded queue (full = the
recording copy is dropped, never the live audio). A recorder thread segments
calls per slot (flag 0, or GAP_SEC without frames, closes one), tags them from
scanner-api's /api/status `call` field — only a tag observed at/after the
call's first frame counts, so the previous call's talkgroup can't leak in —
splits a clip when the talkgroup changes mid-transmission, and encodes each
call to MP3 via ffmpeg. Clips are written as .part and renamed on close; a
restart salvages leftover .part files as partial calls.

Forwarding never depends on the archive either: the UDP sockets are bound and
forwarding starts BEFORE the archive dir / DB are touched. The recorder thread
opens the DB (+ salvage) itself and retries every P25REC_DB_RETRY_SEC; until it
succeeds the recording copies are drained and dropped while audio flows.
A talkgroup change in the first RELABEL_SEC of a call relabels it (scanner-api
can still report the previous call briefly) instead of splitting it.

A second, independent sink feeds /ems-filtered.mp3 (spec 2026-10-07): its own
queue + Segmenter + DelayTap, so it works with the archive down. Every frame
waits P25FILT_DELAY_SEC, then goes to :23462/3 only if its call passes the
shared live filter (live_filter.py) AT EMIT TIME — the ~1 s tag lag is absorbed,
so muted calls don't leak their first frames and allowed ones aren't clipped.
"""
import collections
import json
import os
import queue
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import p25_db  # noqa: E402
import live_filter  # noqa: E402

IN_PORT = int(os.environ.get("P25REC_IN_PORT", "23456"))
OUT_PORT = int(os.environ.get("P25REC_OUT_PORT", "23460"))
GAP_SEC = float(os.environ.get("P25REC_GAP_SEC", "1.5"))
MIN_SEC = float(os.environ.get("P25REC_MIN_SEC", "0.5"))
RELABEL_SEC = float(os.environ.get("P25REC_RELABEL_SEC", "2.5"))
DB_RETRY_SEC = float(os.environ.get("P25REC_DB_RETRY_SEC", "30"))
STATUS_URL = os.environ.get("P25REC_STATUS_URL", "http://127.0.0.1:8081/api/status")
ARCHIVE_DIR = Path(os.environ.get("P25ARCH_DIR", "/var/lib/p25-archive"))
BYTES_PER_SEC = 16000            # s16le mono @ 8 kHz
CLIP_BITRATE = "16k"
CLIP_BYTES_PER_SEC = 2000        # 16 kbps, for salvage duration estimates
FRAME_SEC = 0.02
FILT_ENABLE = os.environ.get("P25FILT_ENABLE", "true").lower() not in ("0", "false", "no")
FILT_OUT_PORT = int(os.environ.get("P25FILT_OUT_PORT", "23462"))
FILT_DELAY_SEC = float(os.environ.get("P25FILT_DELAY_SEC", "3.0"))
FILT_PATH = os.environ.get("P25FILT_PATH", str(ARCHIVE_DIR / "live_filter.json"))
DRAIN = (0).to_bytes(2, "little", signed=True)
_END = object()                  # delay-line marker: the call closed


def log(msg):
    print(f"p25-recorder: {msg}", flush=True)


class Call:
    __slots__ = ("port", "start", "last", "nbytes", "tag", "path", "enc", "fwd")

    def __init__(self, port, start):
        self.port, self.start, self.last = port, start, start
        self.nbytes = 0
        self.tag = None
        self.path = None
        self.enc = None
        self.fwd = False

    @property
    def duration(self):
        return self.nbytes / BYTES_PER_SEC


class Segmenter:
    """Pure call-boundary + tagging logic (single-threaded). Drives a sink with
    opened(call) / frame(call, data) / closed(call)."""

    def __init__(self, sink, gap_sec=GAP_SEC, relabel_sec=RELABEL_SEC):
        self.sink, self.gap, self.relabel = sink, gap_sec, relabel_sec
        self.open = {}
        self.tag, self.tag_at = None, 0.0

    def set_tag(self, tag, observed_at):
        self.tag, self.tag_at = tag, observed_at
        for c in list(self.open.values()):
            self._apply_tag(c, observed_at)

    def _apply_tag(self, c, now):
        if self.tag is None or self.tag_at < c.start:
            return                      # nothing current, or sampled before this call
        if c.tag is None:
            c.tag = self.tag
        elif self.tag.get("tgid") != c.tag.get("tgid"):
            if self.tag_at - c.start < self.relabel:
                c.tag = self.tag        # early: the first tag was the previous call's
                return
            self._close(c.port)         # talkgroup changed mid-transmission
            self._open(c.port, now).tag = self.tag

    def feed(self, port, data, now):
        if len(data) == 2:
            if int.from_bytes(data, "little", signed=True) == 0 and port in self.open:
                self._close(port)
            return
        if not data:
            return
        c = self.open.get(port)
        if c is None:
            c = self._open(port, now)
        c.last = now
        c.nbytes += len(data)
        self.sink.frame(c, data)

    def tick(self, now):
        for port, c in list(self.open.items()):
            if now - c.last >= self.gap:
                self._close(port)

    def close_all(self):
        for port in list(self.open):
            self._close(port)

    def _open(self, port, now):
        c = Call(port, now)
        self.open[port] = c
        self.sink.opened(c)
        return c

    def _close(self, port):
        self.sink.closed(self.open.pop(port))


class FfmpegEncoder:
    def __init__(self, path):
        self.p = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", "8000",
             "-ac", "1", "-i", "-", "-c:a", "libmp3lame", "-b:a", CLIP_BITRATE, "-f", "mp3",
             "-y", path],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def write(self, data):
        self.p.stdin.write(data)

    def close(self):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            return self.p.wait(timeout=15) == 0
        except subprocess.TimeoutExpired:
            self.p.kill()
            return False


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


class Recorder:
    """Segmenter sink: one encoder per call, one DB row per kept clip."""

    def __init__(self, base_dir, conn, encoder=FfmpegEncoder, min_sec=MIN_SEC):
        self.base = Path(base_dir)
        self.conn = conn
        self.encoder = encoder
        self.min_sec = min_sec
        self.seq = 0

    def opened(self, c):
        t = datetime.fromtimestamp(c.start, timezone.utc)
        d = self.base / "clips" / t.strftime("%Y-%m-%d")
        self.seq += 1
        c.path = d / f"{t.strftime('%H%M%S')}-s{c.port}-{self.seq % 10000:04d}.mp3"
        try:
            d.mkdir(parents=True, exist_ok=True)
            c.enc = self.encoder(str(c.path) + ".part")
        except Exception as e:  # noqa: BLE001
            log(f"encoder start failed: {e}")
            c.enc = None

    def frame(self, c, data):
        if not c.enc:
            return
        try:
            c.enc.write(data)
        except Exception as e:  # noqa: BLE001
            log(f"encoder write failed ({c.path.name}): {e}")
            try:
                c.enc.close()
            except Exception:  # noqa: BLE001
                pass
            c.enc = False               # failed: drop this clip on close

    def closed(self, c):
        part = Path(str(c.path) + ".part")
        ok = bool(c.enc) and c.enc.close()
        if not ok or c.duration < self.min_sec:
            part.unlink(missing_ok=True)
            return
        try:
            part.rename(c.path)
            tag = c.tag or {}
            p25_db.insert_call(self.conn, c.start, c.last + FRAME_SEC, c.duration,
                               _int(tag.get("tgid")), tag.get("talkgroup"), tag.get("radio"),
                               str(c.path))
        except Exception as e:  # noqa: BLE001
            log(f"clip finalize failed ({c.path.name}): {e}")


def salvage(base_dir, conn, min_sec=MIN_SEC):
    """Rename leftover .part clips (a crash mid-call) and index them as partial."""
    n = 0
    for part in sorted(Path(base_dir).glob("clips/*/*.mp3.part")):
        try:
            st = part.stat()
            dur = st.st_size / CLIP_BYTES_PER_SEC
            if dur < min_sec:
                part.unlink()
                continue
            final = part.with_suffix("")          # strip .part
            part.rename(final)
            p25_db.insert_call(conn, st.st_mtime - dur, st.st_mtime, dur, None, None, None,
                               str(final), partial=True)
            n += 1
        except Exception as e:  # noqa: BLE001
            log(f"salvage {part.name}: {e}")
    return n


class DelayTap:
    """Segmenter sink for /ems-filtered.mp3: a fixed delay line. Each frame is
    due at recv + delay and is sent (to its slot's port) only if its call's
    talkgroup passes allows() when it comes due; a closed call gets a drain
    flag iff any of its frames went out."""

    def __init__(self, send, allows, delay=FILT_DELAY_SEC):
        self.send, self.allows, self.delay = send, allows, delay
        self.line = collections.deque()

    def opened(self, c):
        c.fwd = False

    def frame(self, c, data):
        self.line.append((c.last + self.delay, c, data))

    def closed(self, c):
        self.line.append((c.last + FRAME_SEC + self.delay, c, _END))

    def pump(self, now):
        while self.line and self.line[0][0] <= now:
            _, c, data = self.line.popleft()
            if data is _END:
                if c.fwd:
                    self.send(c.port, DRAIN)
            elif self.allows(_int((c.tag or {}).get("tgid"))):
                c.fwd = True
                self.send(c.port, data)


def fetch_tag(url=STATUS_URL, timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            d = json.load(r)
    except Exception:  # noqa: BLE001
        return None
    call = d.get("call") if isinstance(d, dict) else None
    if not call or not call.get("tgid"):
        return None
    return {"tgid": call.get("tgid"), "talkgroup": call.get("talkgroup"),
            "radio": call.get("radio")}


def forward_loop(socks, out_sock, out_addrs, q, stop, fq=None):
    """Forward every datagram FIRST, then offer it to the recorder queue.
    Never blocks on the recorder: a full queue drops only the recording copy."""
    while not stop.is_set():
        readable, _, _ = select.select(socks, [], [], 0.5)
        for s in readable:
            try:
                data = s.recv(65535)
            except OSError:
                continue
            i = socks.index(s)
            try:
                out_sock.sendto(data, out_addrs[i])
            except OSError:
                pass
            ts = time.time()
            try:
                q.put_nowait(("pcm", i, data, ts))
            except queue.Full:
                pass
            if fq is not None:
                try:
                    fq.put_nowait(("pcm", i, data, ts))
                except queue.Full:
                    pass


def open_archive(base_dir=None, connect=None):
    """mkdir + DB open + salvage -> a ready Segmenter. Raises on any failure;
    runs on the recorder thread so forwarding never waits on it."""
    base = Path(base_dir) if base_dir is not None else ARCHIVE_DIR
    base.mkdir(parents=True, exist_ok=True)
    conn = (connect or p25_db.connect)()
    n = salvage(base, conn)
    if n:
        log(f"salvaged {n} partial clip(s)")
    return Segmenter(Recorder(base, conn))


def record_loop(q, seg, stop, make_seg=None, retry_sec=DB_RETRY_SEC):
    """Drain the queue into the segmenter. With seg=None, make_seg() is retried
    every retry_sec; until it succeeds items are drained and dropped. Gaps are
    timed off each item's own receive timestamp (a backlog after a stall must
    not look gapped frame-by-frame); wall time only when the queue is idle."""
    next_try = 0.0
    while not stop.is_set() or not q.empty():
        if seg is None and make_seg is not None and time.monotonic() >= next_try:
            try:
                seg = make_seg()
                log("archive ready — recording")
            except Exception as e:  # noqa: BLE001
                log(f"archive unavailable ({e}); forwarding only, retry in {retry_sec:g}s")
                next_try = time.monotonic() + retry_sec
        try:
            item = q.get(timeout=0.25)
        except queue.Empty:
            item = None
        if seg is None:
            continue                    # no archive: drop the recording copy
        if item is None:
            seg.tick(time.time())
        elif item[0] == "pcm":
            seg.feed(item[1], item[2], item[3])
            seg.tick(item[3])
        else:
            seg.set_tag(item[1], item[2])
    if seg is not None:
        seg.close_all()


def tag_loop(q, stop, period=1.0, fq=None):
    while not stop.is_set():
        observed = time.time()          # stamp BEFORE the request: conservative
        tag = fetch_tag()
        try:
            q.put_nowait(("tag", tag, observed))
        except queue.Full:
            pass
        if fq is not None:
            try:
                fq.put_nowait(("tag", tag, observed))
            except queue.Full:
                pass
        stop.wait(period)


def filter_loop(q, stop, seg, tap):
    """Drive the /ems-filtered.mp3 delay line: feed the segmenter from the
    filtered-copy queue and pump due frames at least every 10 ms. Errors are
    logged per item — this path must never take the recorder down."""
    while not stop.is_set():
        try:
            item = q.get(timeout=0.01)
        except queue.Empty:
            item = None
        try:
            if item is None:
                seg.tick(time.time())
            elif item[0] == "pcm":
                seg.feed(item[1], item[2], item[3])
                seg.tick(item[3])
            else:
                seg.set_tag(item[1], item[2])
            tap.pump(time.time())
        except Exception as e:  # noqa: BLE001
            log(f"filtered stream: {e}")


def bind_udp(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    s.bind(("127.0.0.1", port))
    return s


def serve(socks, out_sock, out_addrs, stop, make_seg=open_archive,
          retry_sec=DB_RETRY_SEC, tags=True, filt_addrs=None, filt_path=FILT_PATH,
          filt_delay=FILT_DELAY_SEC):
    """Start the recorder (which opens the archive itself, with retry), the
    optional filtered-stream sink, and run the forwarder in this thread until
    stop. Forwarding starts immediately."""
    q = queue.Queue(maxsize=50000)
    fq = None
    if filt_addrs:
        fq = queue.Queue(maxsize=50000)
        fsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        watcher = live_filter.Watcher(filt_path)

        def send(slot, data):
            try:
                fsock.sendto(data, filt_addrs[slot])
            except OSError:
                pass

        tap = DelayTap(send, lambda tgid: watcher.current().allows(tgid), filt_delay)
        threading.Thread(target=filter_loop, args=(fq, stop, Segmenter(tap), tap),
                         name="filter", daemon=True).start()
    recorder = threading.Thread(target=record_loop, args=(q, None, stop, make_seg, retry_sec),
                                name="record", daemon=True)
    recorder.start()
    if tags:
        threading.Thread(target=tag_loop, args=(q, stop), kwargs={"fq": fq},
                         name="tag", daemon=True).start()
    try:
        forward_loop(socks, out_sock, out_addrs, q, stop, fq=fq)
    except KeyboardInterrupt:
        stop.set()
    recorder.join(10)


def main():
    # Bind + forward FIRST: nothing archive-related may gate the live audio.
    socks = [bind_udp(IN_PORT), bind_udp(IN_PORT + 1)]
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out_addrs = [("127.0.0.1", OUT_PORT), ("127.0.0.1", OUT_PORT + 1)]
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    log(f"tapping :{IN_PORT}/{IN_PORT + 1} -> :{OUT_PORT}/{OUT_PORT + 1}, archive {ARCHIVE_DIR}")
    filt_addrs = ([("127.0.0.1", FILT_OUT_PORT), ("127.0.0.1", FILT_OUT_PORT + 1)]
                  if FILT_ENABLE else None)
    if filt_addrs:
        log(f"filtered stream -> :{FILT_OUT_PORT}/{FILT_OUT_PORT + 1}, "
            f"delay {FILT_DELAY_SEC:g}s, filter {FILT_PATH}")
    serve(socks, out, out_addrs, stop, filt_addrs=filt_addrs)


if __name__ == "__main__":
    main()
