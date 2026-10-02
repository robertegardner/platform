# P25 Archive + Timeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make P25 the discone default (30-min auto-return, with a latch to override it) and keep a 7-day per-call / 48-hour continuous archive of it. The archive is browsable on a talkgroup timeline at `ems.rg2.io/archive`, linked to per-call transcripts, and spans can be kept permanently as incidents.

**Architecture:** A UDP tap (`p25-recorder`) sits between op25 and liquidsoap. It forwards every audio datagram first, then cuts per-call MP3 clips tagged with the talkgroup from scanner-api. Separately, an ffmpeg segmenter (`p25-continuous`) records `/ems.mp3` from Icecast. `p25-archive` is one stdlib-Python process that transcribes clips via the existing Whisper host, prunes old data, and serves a JSON API plus a canvas timeline page on 127.0.0.1:8083. scanner-api reverse-proxies it under `ems.rg2.io` and applies its existing write guard. `r2-return.timer` returns the discone to P25.

**Tech Stack:** Python 3.12 stdlib (`sqlite3` with FTS5, `http.server`, `socket`, `urllib`), ffmpeg/libmp3lame, bash and systemd, vanilla JS with `<canvas>`. Tests use `unittest` and bash shim harnesses.

**Spec:** `docs/superpowers/specs/2026-10-02-p25-archive-timeline-design.md` (Task 1 amends it with facts found during planning)

## Global Constraints

- Target host: scanner-compute LXC 901, `192.168.6.83`, Ubuntu noble, Python 3.12.3, SQLite 3.45 (FTS5 present), ffmpeg 6.1, `TZ=Etc/UTC`. Codeserver runs the tests (Python 3.13, ffmpeg and node present).
- Reach .83 only through the jump host: `ssh deploy@192.168.6.163 'ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 "<cmd>"'`. Never `pct exec`.
- The new platform code lives in `terraform/modules/scanner-compute/` and is **always rewritten** by the provisioner, like `rtltcp_bridge.py`. The service user is `scanner`.
- Retention: clips and transcripts **7 days**, continuous **48 h**, incidents **forever**, size cap **`P25ARCH_MAX_BYTES` = 4 GB** (clips + continuous only).
- Auto-return: **1800 s** (`R2_RETURN_AFTER_SEC`), checked every minute, with a **120 s** cooldown after any switch.
- op25 audio wire format: UDP per TDMA slot (slot A on **23456**, slot B on **23457**). Each datagram is a **320-byte** frame of s16le mono 8 kHz (20 ms) or a **2-byte** int16 flag (0 = drain, meaning end of transmission; 1 = drop). `audio.py -u P` binds **P and P+1**, so liquidsoap moves to **23460/23461**.
- All timestamps in the DB and API are epoch seconds (UTC). The browser shows local time (the user is in CDT).
- HCL: no semicolons. Never run `terraform fmt -recursive`. In `*.sh.tpl`, shell `${VAR}` must be written `$${VAR}`, and a literal `%` in unit files is `%%`.
- Commits end with: `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`
- Platform work is on branch `feat/p25-archive-timeline` (already created; the spec is committed). The scanner and radio repos each get a branch with the same name.

## Review Focus

1. **Stale talkgroup at call start.** scanner-api's tag lags by about 1–2 s. A tag observed *before* a call's first frame (the previous call's talkgroup) must not name the new call. Pinned in Task 2 (`test_tag_observed_before_open_is_ignored`).
2. **Search text with punctuation** (`10-4`, `"`, `Main St.`, `code:3`). Search must return results or an empty list, never a 500 from FTS5 syntax. Pinned in Task 1 (`test_search_punctuation_is_literal`).
3. **A clip Whisper rejects.** It must not be retried forever or block newer calls. Pinned in Task 3 (`test_bad_clip_gives_up_after_max_attempts`).
4. **r2-return during an in-progress switch.** All R2 units are briefly inactive during `r2-mode.sh`'s roughly 7 s stop and bounce. That must not trigger a second switch. Pinned in Task 6 (idle-within-cooldown case) plus the `flock` in `r2_mode.sh`.
5. **Continuous recorder restarting mid-hour.** It must not overwrite the earlier part of that hour, and seeking must find the right file. Pinned in Task 3 (`test_continuous_at_picks_segment_containing_ts`), with segment names that include start seconds.

---

### Task 1: Spec amendments + shared DB module `p25_db.py`

**Files:**
- Modify: `docs/superpowers/specs/2026-10-02-p25-archive-timeline-design.md`
- Create: `terraform/modules/scanner-compute/p25_db.py`
- Test: `terraform/modules/scanner-compute/tests/test_p25_db.py`

**Interfaces:**
- Produces (used by Tasks 2–4):
  - `p25_db.connect(path=None, init=True) -> sqlite3.Connection` (autocommit, WAL, `row_factory=sqlite3.Row`, `check_same_thread=False`)
  - `insert_call(conn, start_ts, end_ts, duration, tgid, talkgroup, radio, path, partial=False) -> int`
  - `get_call(conn, call_id) -> dict | None`
  - `calls_between(conn, t0, t1, tgids=None, limit=50000) -> list[dict]` (ordered by `start_ts`)
  - `fts_query(text) -> str | None`
  - `search(conn, text, limit=50) -> list[dict]` (newest first)
  - `mark_short(conn, min_dur) -> None`
  - `untranscribed(conn, limit, max_attempts, min_dur) -> list[dict]` (newest first)
  - `set_transcript(conn, call_id, text)`, `bump_attempt(conn, call_id)`
  - `delete_calls_before(conn, ts) -> list[str]` (the deleted rows' paths)
  - `oldest_calls(conn, n) -> list[tuple[int, str]]`, `delete_call_ids(conn, ids)`
  - `create_incident(conn, name, note, t0, t1, created_ts) -> int`, `list_incidents(conn) -> list[dict]`, `delete_incident(conn, iid)`
  - Each call dict has the keys `id, start_ts, end_ts, duration, tgid, talkgroup, radio, path, transcript, partial`.

- [ ] **Step 1: Amend the spec with facts found during planning**

Edit `docs/superpowers/specs/2026-10-02-p25-archive-timeline-design.md`:

1. In the architecture diagram and in §1, replace `UDP:23457` / `-u 23457` with `UDP:23460` / `-u 23460`.
2. In §1, replace the first bullet's format text with this paragraph: "op25 `-w` sends each TDMA slot's audio to its own UDP port: slot A → 23456, slot B → 23457. Datagrams are 320-byte frames (160 × s16le mono 8 kHz = 20 ms) or 2-byte int16 flags (0 = drain = end of transmission, 1 = drop). `audio.py -u P` binds P **and** P+1, so the recorder owns 23456/23457 and forwards to 23460/23461."
3. Replace the call-boundaries bullet with: "A flag 0 closes the call on that slot. Otherwise a gap ≥ 1.5 s closes it. Each slot is segmented independently."
4. Replace "downmix to mono" with "frames are already mono".
5. Change the clip naming to `clips/YYYY-MM-DD/HHMMSS-s<slot>-<seq>.mp3`.
6. In §2, change the segment pattern to `continuous/%Y-%m-%d_%H%M%S.mp3`. A restart mid-hour starts a new file instead of overwriting, and duration is estimated from size at 32 kbps.
7. In the tagging bullet, add: "scanner-api's `/api/status` gains a `call` field `{tgid, talkgroup, radio}` (null between calls). Only a tag observed at or after the call's first frame can name it."
8. In §5, replace the `r2-mode.sh … [--latch] [--hold-until]` design with: "scanner-api writes `r2-latch.json` (`{mode, latched, hold_until}`) before invoking `r2-mode.sh <mode>`, which keeps the sudoers entry unchanged. `r2-mode.sh` writes `r2-state.json` and history, removes `r2-latch.json` when the mode is p25, and serializes switches with `flock`. A latch only counts while its `mode` matches the running mode."
9. In §3, add: "Transcripts are appended to the daily JSONL only for calls under 15 min old (live panel). Backfilled calls go to the DB only, so the JSONL stays in time order."

- [ ] **Step 2: Write the failing tests**

Create `terraform/modules/scanner-compute/tests/test_p25_db.py`:

```python
"""p25_db schema + queries. Run: python3 -m unittest discover -s tests (module dir)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_db  # noqa: E402


class DbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = p25_db.connect(os.path.join(self.tmp.name, "a.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def add(self, start, tgid=4237, tg="Sheriff / Law Disp (Police)", dur=3.0, path=None):
        return p25_db.insert_call(self.conn, start, start + dur, dur, tgid, tg, "88039",
                                  path or f"/x/{start}.mp3")

    def test_insert_and_range_query_ordered(self):
        self.add(200); self.add(100); self.add(900)
        got = p25_db.calls_between(self.conn, 50, 500)
        self.assertEqual([c["start_ts"] for c in got], [100, 200])
        self.assertEqual(set(got[0]), {"id", "start_ts", "end_ts", "duration", "tgid",
                                       "talkgroup", "radio", "path", "transcript", "partial"})

    def test_range_includes_call_overlapping_window_start(self):
        self.add(95, dur=10)
        self.assertEqual(len(p25_db.calls_between(self.conn, 100, 200)), 1)

    def test_tgid_filter(self):
        self.add(100, tgid=4237); self.add(110, tgid=4229, tg="Jackson PD (Police)")
        got = p25_db.calls_between(self.conn, 0, 1000, [4229])
        self.assertEqual([c["tgid"] for c in got], [4229])

    def test_search_finds_transcript_newest_first(self):
        a = self.add(100); b = self.add(200); self.add(300)
        p25_db.set_transcript(self.conn, a, "structure fire on Main")
        p25_db.set_transcript(self.conn, b, "second structure fire reported")
        got = p25_db.search(self.conn, "structure fire")
        self.assertEqual([c["id"] for c in got], [b, a])

    def test_search_prefix_on_last_word(self):
        a = self.add(100)
        p25_db.set_transcript(self.conn, a, "Kingshighway and William")
        self.assertEqual(len(p25_db.search(self.conn, "kingsh")), 1)

    def test_search_matches_talkgroup_name(self):
        a = self.add(100, tg="Fire Paging (Fire)")
        p25_db.set_transcript(self.conn, a, "tones")
        self.assertEqual([c["id"] for c in p25_db.search(self.conn, "paging")], [a])

    def test_search_punctuation_is_literal(self):
        a = self.add(100)
        p25_db.set_transcript(self.conn, a, "10-4 Main St. code: 3")
        for q in ['10-4', '"', 'Main St.', 'code:3', 'AND OR NOT', '*', '(', '']:
            p25_db.search(self.conn, q)          # must not raise
        self.assertEqual(len(p25_db.search(self.conn, "10-4")), 1)
        self.assertEqual(p25_db.search(self.conn, '"'), [])

    def test_transcript_update_reindexes(self):
        a = self.add(100)
        p25_db.set_transcript(self.conn, a, "alpha")
        p25_db.set_transcript(self.conn, a, "bravo")
        self.assertEqual(p25_db.search(self.conn, "alpha"), [])
        self.assertEqual(len(p25_db.search(self.conn, "bravo")), 1)

    def test_untranscribed_newest_first_skips_short_and_exhausted(self):
        old = self.add(100); new = self.add(200); self.add(300, dur=0.6)
        gone = self.add(400)
        for _ in range(3):
            p25_db.bump_attempt(self.conn, gone)
        got = p25_db.untranscribed(self.conn, 10, 3, 1.0)
        self.assertEqual([c["id"] for c in got], [new, old])

    def test_mark_short_sets_empty_transcript(self):
        s = self.add(100, dur=0.6)
        p25_db.mark_short(self.conn, 1.0)
        self.assertEqual(p25_db.get_call(self.conn, s)["transcript"], "")

    def test_delete_calls_before_returns_paths_and_unindexes(self):
        a = self.add(100, path="/c/a.mp3"); self.add(500, path="/c/b.mp3")
        p25_db.set_transcript(self.conn, a, "zulu")
        self.assertEqual(p25_db.delete_calls_before(self.conn, 300), ["/c/a.mp3"])
        self.assertEqual(p25_db.search(self.conn, "zulu"), [])
        self.assertEqual(len(p25_db.calls_between(self.conn, 0, 1000)), 1)

    def test_oldest_and_delete_ids(self):
        a = self.add(100, path="/c/a.mp3"); self.add(200, path="/c/b.mp3")
        self.assertEqual(p25_db.oldest_calls(self.conn, 1), [(a, "/c/a.mp3")])
        p25_db.delete_call_ids(self.conn, [a])
        self.assertIsNone(p25_db.get_call(self.conn, a))

    def test_incidents_crud(self):
        i = p25_db.create_incident(self.conn, "Fire", "note", 100, 200, 300)
        self.assertEqual(p25_db.list_incidents(self.conn)[0]["name"], "Fire")
        p25_db.delete_incident(self.conn, i)
        self.assertEqual(p25_db.list_incidents(self.conn), [])

    def test_connect_without_init_reads_existing(self):
        self.add(100)
        c2 = p25_db.connect(os.path.join(self.tmp.name, "a.db"), init=False)
        self.assertEqual(len(p25_db.calls_between(c2, 0, 1000)), 1)
        c2.close()


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_db -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'p25_db'`

- [ ] **Step 4: Implement `p25_db.py`**

Create `terraform/modules/scanner-compute/p25_db.py`:

```python
"""SQLite schema + queries shared by p25-recorder and p25-archive (scanner-compute / .83).
platform-managed — terraform re-apply rewrites it.

One DB in WAL mode: the recorder inserts calls; the archive service fills in
transcripts, prunes, and serves reads. Timestamps are epoch seconds (UTC).
calls_fts is an external-content FTS5 index over (transcript, talkgroup), kept
in sync by triggers — every row is indexed on insert so the 'delete' commands
in the update/delete triggers always match what was indexed.
"""
import os
import re
import sqlite3

DB_PATH = os.environ.get("P25ARCH_DB", "/var/lib/p25-archive/archive.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls(
  id INTEGER PRIMARY KEY, start_ts REAL NOT NULL, end_ts REAL NOT NULL,
  duration REAL NOT NULL, tgid INTEGER, talkgroup TEXT, radio TEXT,
  path TEXT NOT NULL, transcript TEXT, attempts INTEGER NOT NULL DEFAULT 0,
  partial INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS calls_start ON calls(start_ts);
CREATE VIRTUAL TABLE IF NOT EXISTS calls_fts USING fts5(
  transcript, talkgroup, content='calls', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS calls_ai AFTER INSERT ON calls BEGIN
  INSERT INTO calls_fts(rowid, transcript, talkgroup)
  VALUES(new.id, new.transcript, new.talkgroup); END;
CREATE TRIGGER IF NOT EXISTS calls_ad AFTER DELETE ON calls BEGIN
  INSERT INTO calls_fts(calls_fts, rowid, transcript, talkgroup)
  VALUES('delete', old.id, old.transcript, old.talkgroup); END;
CREATE TRIGGER IF NOT EXISTS calls_au AFTER UPDATE OF transcript ON calls BEGIN
  INSERT INTO calls_fts(calls_fts, rowid, transcript, talkgroup)
  VALUES('delete', old.id, old.transcript, old.talkgroup);
  INSERT INTO calls_fts(rowid, transcript, talkgroup)
  VALUES(new.id, new.transcript, new.talkgroup); END;
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  start_ts REAL NOT NULL, end_ts REAL NOT NULL, created_ts REAL NOT NULL);
"""

COLS = ["id", "start_ts", "end_ts", "duration", "tgid", "talkgroup", "radio",
        "path", "transcript", "partial"]


def _cols(prefix=""):
    return ", ".join(prefix + c for c in COLS)


def connect(path=None, init=True):
    conn = sqlite3.connect(path or DB_PATH, timeout=10, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    if init:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
    return conn


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


def insert_call(conn, start_ts, end_ts, duration, tgid, talkgroup, radio, path,
                partial=False):
    cur = conn.execute(
        "INSERT INTO calls(start_ts, end_ts, duration, tgid, talkgroup, radio, path, partial)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (start_ts, end_ts, duration, tgid, talkgroup, radio, path, int(partial)))
    return cur.lastrowid


def get_call(conn, call_id):
    r = conn.execute(f"SELECT {_cols()} FROM calls WHERE id=?", (call_id,)).fetchone()
    return dict(r) if r else None


def calls_between(conn, t0, t1, tgids=None, limit=50000):
    q = f"SELECT {_cols()} FROM calls WHERE end_ts >= ? AND start_ts <= ?"
    args = [t0, t1]
    if tgids:
        q += f" AND tgid IN ({','.join('?' * len(tgids))})"
        args += list(tgids)
    q += " ORDER BY start_ts LIMIT ?"
    return _rows(conn.execute(q, args + [limit]))


def fts_query(text):
    """User text -> a safe FTS5 MATCH string: every word must appear, prefix on
    the last. Only \\w+ runs survive, so punctuation never becomes FTS syntax."""
    words = re.findall(r"\w+", text or "")
    if not words:
        return None
    terms = ['"%s"' % w for w in words]
    terms[-1] += "*"
    return " ".join(terms)


def search(conn, text, limit=50):
    m = fts_query(text)
    if not m:
        return []
    return _rows(conn.execute(
        f"SELECT {_cols('c.')} FROM calls_fts JOIN calls c ON c.id = calls_fts.rowid"
        " WHERE calls_fts MATCH ? ORDER BY c.start_ts DESC LIMIT ?", (m, limit)))


def mark_short(conn, min_dur):
    conn.execute("UPDATE calls SET transcript='' WHERE transcript IS NULL AND duration < ?",
                 (min_dur,))


def untranscribed(conn, limit, max_attempts, min_dur):
    return _rows(conn.execute(
        f"SELECT {_cols()} FROM calls WHERE transcript IS NULL AND attempts < ?"
        " AND duration >= ? ORDER BY start_ts DESC LIMIT ?",
        (max_attempts, min_dur, limit)))


def set_transcript(conn, call_id, text):
    conn.execute("UPDATE calls SET transcript=? WHERE id=?", (text, call_id))


def bump_attempt(conn, call_id):
    conn.execute("UPDATE calls SET attempts = attempts + 1 WHERE id=?", (call_id,))


def delete_calls_before(conn, ts):
    paths = [r[0] for r in conn.execute("SELECT path FROM calls WHERE start_ts < ?", (ts,))]
    conn.execute("DELETE FROM calls WHERE start_ts < ?", (ts,))
    return paths


def oldest_calls(conn, n):
    return [(r[0], r[1]) for r in
            conn.execute("SELECT id, path FROM calls ORDER BY start_ts LIMIT ?", (n,))]


def delete_call_ids(conn, ids):
    ids = list(ids)
    if ids:
        conn.execute(f"DELETE FROM calls WHERE id IN ({','.join('?' * len(ids))})", ids)


def create_incident(conn, name, note, t0, t1, created_ts):
    cur = conn.execute(
        "INSERT INTO incidents(name, note, start_ts, end_ts, created_ts) VALUES(?,?,?,?,?)",
        (name, note, t0, t1, created_ts))
    return cur.lastrowid


def list_incidents(conn):
    return _rows(conn.execute(
        "SELECT id, name, note, start_ts, end_ts, created_ts FROM incidents"
        " ORDER BY created_ts DESC"))


def delete_incident(conn, iid):
    conn.execute("DELETE FROM incidents WHERE id=?", (iid,))
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_db -v`
Expected: 14 tests, OK

- [ ] **Step 6: Commit**

```bash
git add docs/superpowers/specs/2026-10-02-p25-archive-timeline-design.md \
  terraform/modules/scanner-compute/p25_db.py terraform/modules/scanner-compute/tests/test_p25_db.py
git commit -m "scanner-compute: p25_db — archive schema + FTS5 search; spec port/latch amendments

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: `p25_recorder.py` — UDP tap, call segmentation, clips

**Files:**
- Create: `terraform/modules/scanner-compute/p25_recorder.py`
- Test: `terraform/modules/scanner-compute/tests/test_p25_recorder.py`

**Interfaces:**
- Consumes: `p25_db.connect`, `p25_db.insert_call`, `p25_db.calls_between` (Task 1).
- Consumes (runtime): scanner-api `GET /api/status` → `{"call": {"tgid": "4229", "talkgroup": "...", "radio": "87198"} | null, ...}` (added in Task 8; absent means untagged).
- Produces:
  - `Segmenter(sink, gap_sec)` with `.feed(port, data, now)`, `.set_tag(tag|None, observed_at)`, `.tick(now)`, `.close_all()`.
  - The sink protocol is `opened(call)`, `frame(call, data)`, `closed(call)`.
  - `Recorder(base_dir, conn, encoder=FfmpegEncoder, min_sec=MIN_SEC)` is the sink.
  - `salvage(base_dir, conn) -> int`.
  - `forward_loop(socks, out_sock, out_addrs, q, stop)`.
  - `main()`.

- [ ] **Step 1: Write the failing tests**

Create `terraform/modules/scanner-compute/tests/test_p25_recorder.py`:

```python
"""p25_recorder: segmentation, tagging, clip lifecycle, forwarding. No ffmpeg needed
(a fake encoder), real UDP sockets on loopback for the forwarding test.
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_db  # noqa: E402
import p25_recorder as rec  # noqa: E402

FRAME = b"\x01\x00" * 160          # 320 bytes = 20 ms
DRAIN = (0).to_bytes(2, "little", signed=True)
DROP = (1).to_bytes(2, "little", signed=True)
TAG_A = {"tgid": "4237", "talkgroup": "Sheriff / Law Disp (Police)", "radio": "88039"}
TAG_B = {"tgid": "4229", "talkgroup": "Jackson PD (Police)", "radio": "87198"}


class Sink:
    def __init__(self):
        self.events = []

    def opened(self, c):
        self.events.append(("open", c.port, c.start))

    def frame(self, c, data):
        pass

    def closed(self, c):
        self.events.append(("close", c.port, c.start, c.nbytes, c.tag))


def feed_frames(seg, port, t0, n):
    for i in range(n):
        seg.feed(port, FRAME, t0 + i * 0.02)
    return t0 + (n - 1) * 0.02


class SegmenterTest(unittest.TestCase):
    def setUp(self):
        self.sink = Sink()
        self.seg = rec.Segmenter(self.sink, gap_sec=1.5)

    def closes(self):
        return [e for e in self.sink.events if e[0] == "close"]

    def test_drain_flag_closes_call(self):
        last = feed_frames(self.seg, 0, 100.0, 50)
        self.seg.feed(0, DRAIN, last + 0.01)
        self.assertEqual(len(self.closes()), 1)
        self.assertEqual(self.closes()[0][3], 50 * 320)

    def test_drop_flag_does_not_close(self):
        last = feed_frames(self.seg, 0, 100.0, 5)
        self.seg.feed(0, DROP, last + 0.01)
        self.assertEqual(self.closes(), [])

    def test_gap_closes_on_tick(self):
        last = feed_frames(self.seg, 0, 100.0, 10)
        self.seg.tick(last + 1.0)
        self.assertEqual(self.closes(), [])
        self.seg.tick(last + 1.6)
        self.assertEqual(len(self.closes()), 1)

    def test_slots_are_independent(self):
        feed_frames(self.seg, 0, 100.0, 5)
        last = feed_frames(self.seg, 1, 100.0, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertEqual([e[1] for e in self.closes()], [0])
        self.assertIn(1, self.seg.open)

    def test_tag_observed_after_open_names_call(self):
        feed_frames(self.seg, 0, 100.0, 5)
        self.seg.set_tag(TAG_A, 100.5)
        last = feed_frames(self.seg, 0, 100.1, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertEqual(self.closes()[0][4], TAG_A)

    def test_tag_observed_before_open_is_ignored(self):
        self.seg.set_tag(TAG_A, 99.0)                 # previous call's talkgroup
        last = feed_frames(self.seg, 0, 100.0, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertIsNone(self.closes()[0][4])

    def test_talkgroup_change_mid_call_splits(self):
        feed_frames(self.seg, 0, 100.0, 5)
        self.seg.set_tag(TAG_A, 100.2)
        feed_frames(self.seg, 0, 100.2, 5)
        self.seg.set_tag(TAG_B, 101.0)
        last = feed_frames(self.seg, 0, 101.0, 5)
        self.seg.feed(0, DRAIN, last)
        tags = [e[4] for e in self.closes()]
        self.assertEqual(tags, [TAG_A, TAG_B])

    def test_null_tag_between_calls_keeps_first_tag(self):
        feed_frames(self.seg, 0, 100.0, 5)
        self.seg.set_tag(TAG_A, 100.2)
        self.seg.set_tag(None, 100.4)
        last = feed_frames(self.seg, 0, 100.4, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertEqual(self.closes()[0][4], TAG_A)


class FakeEncoder:
    fail_write = False

    def __init__(self, path):
        self.path = path
        self.f = open(path, "wb")

    def write(self, data):
        if FakeEncoder.fail_write:
            raise BrokenPipeError("encoder died")
        self.f.write(data)

    def close(self):
        self.f.close()
        return True


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.conn = p25_db.connect(str(self.base / "a.db"))
        self.r = rec.Recorder(self.base, self.conn, encoder=FakeEncoder, min_sec=0.5)
        self.seg = rec.Segmenter(self.r, gap_sec=1.5)
        FakeEncoder.fail_write = False

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_kept_clip_is_renamed_and_indexed(self):
        feed_frames(self.seg, 0, 1_759_000_000.0, 50)          # 1.0 s
        self.seg.set_tag(TAG_A, 1_759_000_000.5)
        self.seg.feed(0, DRAIN, 1_759_000_001.1)
        calls = p25_db.calls_between(self.conn, 0, 2e9)
        self.assertEqual(len(calls), 1)
        c = calls[0]
        self.assertEqual((c["tgid"], c["talkgroup"], c["radio"]), (4237, TAG_A["talkgroup"], "88039"))
        self.assertAlmostEqual(c["duration"], 1.0)
        self.assertTrue(c["path"].endswith(".mp3") and os.path.exists(c["path"]))
        self.assertIn("/clips/2025-09-27/", c["path"])      # UTC date dir of 1_759_000_000
        self.assertEqual(list(self.base.rglob("*.part")), [])

    def test_short_call_discarded(self):
        feed_frames(self.seg, 0, 100.0, 10)                     # 0.2 s
        self.seg.feed(0, DRAIN, 100.3)
        self.assertEqual(p25_db.calls_between(self.conn, 0, 2e9), [])
        self.assertEqual(list(self.base.rglob("*.mp3*")), [])

    def test_encoder_failure_drops_clip_only(self):
        FakeEncoder.fail_write = True
        feed_frames(self.seg, 0, 100.0, 50)
        self.seg.feed(0, DRAIN, 101.1)
        self.assertEqual(p25_db.calls_between(self.conn, 0, 2e9), [])
        self.assertEqual(list(self.base.rglob("*.part")), [])

    def test_untagged_call_kept_with_null_tgid(self):
        feed_frames(self.seg, 0, 100.0, 50)
        self.seg.feed(0, DRAIN, 101.1)
        self.assertIsNone(p25_db.calls_between(self.conn, 0, 2e9)[0]["tgid"])

    def test_salvage_part_files(self):
        d = self.base / "clips" / "2026-10-02"
        d.mkdir(parents=True)
        (d / "120000-s0-0001.mp3.part").write_bytes(b"\xff" * 4000)   # 2 s at 16 kbps
        (d / "120001-s0-0002.mp3.part").write_bytes(b"\xff" * 100)    # 0.05 s -> drop
        self.assertEqual(rec.salvage(self.base, self.conn), 1)
        calls = p25_db.calls_between(self.conn, 0, 2e9)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["partial"], 1)
        self.assertAlmostEqual(calls[0]["duration"], 2.0)
        self.assertTrue((d / "120000-s0-0001.mp3").exists())
        self.assertEqual(list(self.base.rglob("*.part")), [])


class ForwardTest(unittest.TestCase):
    def test_every_datagram_forwarded_in_order_even_with_full_queue(self):
        ins = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        outs = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        for s in ins + outs:
            s.bind(("127.0.0.1", 0))
            s.settimeout(2)
        q = queue.Queue(maxsize=1)                  # recorder "stalled": queue full fast
        stop = threading.Event()
        fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        t = threading.Thread(target=rec.forward_loop,
                             args=(ins, fwd, [o.getsockname() for o in outs], q, stop),
                             daemon=True)
        t.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent = [bytes([i % 256]) * 320 for i in range(200)] + [DRAIN]
        for p in sent:
            tx.sendto(p, ins[0].getsockname())
        tx.sendto(b"B" * 320, ins[1].getsockname())
        got = [outs[0].recv(4096) for _ in sent]
        self.assertEqual(got, sent)
        self.assertEqual(outs[1].recv(4096), b"B" * 320)
        stop.set()
        t.join(2)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_recorder -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'p25_recorder'`

- [ ] **Step 3: Implement `p25_recorder.py`**

Create `terraform/modules/scanner-compute/p25_recorder.py`:

```python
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
"""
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

IN_PORT = int(os.environ.get("P25REC_IN_PORT", "23456"))
OUT_PORT = int(os.environ.get("P25REC_OUT_PORT", "23460"))
GAP_SEC = float(os.environ.get("P25REC_GAP_SEC", "1.5"))
MIN_SEC = float(os.environ.get("P25REC_MIN_SEC", "0.5"))
STATUS_URL = os.environ.get("P25REC_STATUS_URL", "http://127.0.0.1:8081/api/status")
ARCHIVE_DIR = Path(os.environ.get("P25ARCH_DIR", "/var/lib/p25-archive"))
BYTES_PER_SEC = 16000            # s16le mono @ 8 kHz
CLIP_BITRATE = "16k"
CLIP_BYTES_PER_SEC = 2000        # 16 kbps, for salvage duration estimates
FRAME_SEC = 0.02


def log(msg):
    print(f"p25-recorder: {msg}", flush=True)


class Call:
    __slots__ = ("port", "start", "last", "nbytes", "tag", "path", "enc")

    def __init__(self, port, start):
        self.port, self.start, self.last = port, start, start
        self.nbytes = 0
        self.tag = None
        self.path = None
        self.enc = None

    @property
    def duration(self):
        return self.nbytes / BYTES_PER_SEC


class Segmenter:
    """Pure call-boundary + tagging logic (single-threaded). Drives a sink with
    opened(call) / frame(call, data) / closed(call)."""

    def __init__(self, sink, gap_sec=GAP_SEC):
        self.sink, self.gap = sink, gap_sec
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
        if c.enc is None:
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


def forward_loop(socks, out_sock, out_addrs, q, stop):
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
            try:
                q.put_nowait(("pcm", i, data, time.time()))
            except queue.Full:
                pass


def record_loop(q, seg, stop):
    while not stop.is_set() or not q.empty():
        try:
            item = q.get(timeout=0.25)
        except queue.Empty:
            item = None
        if item is not None:
            if item[0] == "pcm":
                seg.feed(item[1], item[2], item[3])
            else:
                seg.set_tag(item[1], item[2])
        seg.tick(time.time())
    seg.close_all()


def tag_loop(q, stop, period=1.0):
    while not stop.is_set():
        observed = time.time()          # stamp BEFORE the request: conservative
        tag = fetch_tag()
        try:
            q.put_nowait(("tag", tag, observed))
        except queue.Full:
            pass
        stop.wait(period)


def bind_udp(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    s.bind(("127.0.0.1", port))
    return s


def main():
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    conn = p25_db.connect()
    n = salvage(ARCHIVE_DIR, conn)
    if n:
        log(f"salvaged {n} partial clip(s)")
    socks = [bind_udp(IN_PORT), bind_udp(IN_PORT + 1)]
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out_addrs = [("127.0.0.1", OUT_PORT), ("127.0.0.1", OUT_PORT + 1)]
    q = queue.Queue(maxsize=50000)
    stop = threading.Event()
    seg = Segmenter(Recorder(ARCHIVE_DIR, conn))
    recorder = threading.Thread(target=record_loop, args=(q, seg, stop), name="record")
    recorder.start()
    threading.Thread(target=tag_loop, args=(q, stop), name="tag", daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    log(f"tapping :{IN_PORT}/{IN_PORT + 1} -> :{OUT_PORT}/{OUT_PORT + 1}, archive {ARCHIVE_DIR}")
    try:
        forward_loop(socks, out, out_addrs, q, stop)
    except KeyboardInterrupt:
        stop.set()
    recorder.join(10)


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_recorder -v`
Expected: 14 tests, OK

- [ ] **Step 5: Smoke-test the real ffmpeg encoder**

Run:
```bash
cd terraform/modules/scanner-compute && python3 -c "
import p25_recorder as r, os, tempfile
d=tempfile.mkdtemp(); p=os.path.join(d,'t.mp3')
e=r.FfmpegEncoder(p); e.write(b'\x00\x10'*16000); print('ok', e.close(), os.path.getsize(p)>0)"
```
Expected: `ok True True`

- [ ] **Step 6: Commit**

```bash
git add terraform/modules/scanner-compute/p25_recorder.py terraform/modules/scanner-compute/tests/test_p25_recorder.py
git commit -m "scanner-compute: p25-recorder — op25 UDP tap + per-call clips

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: `p25_archive.py` core — transcriber, pruner, coverage, continuous lookup, incidents

**Files:**
- Create: `terraform/modules/scanner-compute/p25_archive.py`
- Test: `terraform/modules/scanner-compute/tests/test_p25_archive_core.py`

**Interfaces:**
- Consumes: all of `p25_db` (Task 1).
- Produces (used by Task 4's HTTP layer in the same file):
  - `whisper_transcribe(pcm, url=None, token=None, timeout=60) -> tuple[str, str|None]`, where the status is `"ok"`, `"bad"` or `"down"`.
  - `decode_clip(path) -> bytes | None`
  - `Transcriber(conn, whisper=..., decode=..., jsonl_dir=..., now=time.time)` with `.run_once(batch=20) -> int`
  - `cont_files(base) -> list[tuple[float, Path]]` (oldest first) and `cont_duration(path) -> float`
  - `continuous_at(base, ts) -> dict | None` returning `{"url", "offset_sec", "start_ts"}`
  - `prune(conn, base, now, clip_days, cont_hours, max_bytes) -> int`
  - `mode_bands(history_path, t0, t1, now) -> list[[start, end, mode]]`
  - `coverage(conn, base, t0, t1, history_path, now) -> {"calls", "continuous", "modes"}`
  - `create_incident(conn, base, name, note, t0, t1, now) -> int`, `read_incident(base, iid) -> dict | None`, `delete_incident(conn, base, iid)`
  - `load_talkgroups(path) -> {tgid_str: {"name", "category"}}`
  - Constants: `CONT_RE` and `CONT_BYTES_PER_SEC = 4000`.

- [ ] **Step 1: Write the failing tests**

Create `terraform/modules/scanner-compute/tests/test_p25_archive_core.py`:

```python
"""p25_archive core: transcriber, prune, coverage, continuous lookup, incidents.
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402

NOW = 1_759_400_000.0          # fixed "now" (epoch, UTC)


def utc(ts, fmt):
    return datetime.fromtimestamp(ts, timezone.utc).strftime(fmt)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "clips").mkdir()
        (self.base / "continuous").mkdir()
        self.conn = p25_db.connect(str(self.base / "a.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def clip(self, start, dur=3.0, size=6000, tgid=4237, tg="Sheriff / Law Disp (Police)"):
        d = self.base / "clips" / utc(start, "%Y-%m-%d")
        d.mkdir(exist_ok=True)
        p = d / f"{utc(start, '%H%M%S')}-s0-{int(start) % 10000:04d}.mp3"
        p.write_bytes(b"\xff" * size)
        return p25_db.insert_call(self.conn, start, start + dur, dur, tgid, tg, "88039", str(p))

    def cont(self, start, seconds=3600):
        p = self.base / "continuous" / utc(start, "%Y-%m-%d_%H%M%S.mp3")
        p.write_bytes(b"\xff" * int(seconds * pa.CONT_BYTES_PER_SEC))
        return p


class TranscriberTest(Base):
    def make(self, results, now=NOW):
        self.sent = []
        it = iter(results)

        def whisper(pcm):
            self.sent.append(pcm)
            return next(it)
        self.jsonl = self.base / "xs"
        return pa.Transcriber(self.conn, whisper=whisper, decode=lambda p: b"pcm",
                              jsonl_dir=self.jsonl, now=lambda: now)

    def test_newest_first_and_stores_text(self):
        a = self.clip(NOW - 100); b = self.clip(NOW - 50)
        t = self.make([("ok", "newer"), ("ok", "older")])
        self.assertEqual(t.run_once(), 2)
        self.assertEqual(p25_db.get_call(self.conn, b)["transcript"], "newer")
        self.assertEqual(p25_db.get_call(self.conn, a)["transcript"], "older")

    def test_down_trips_breaker_and_stops_batch(self):
        self.clip(NOW - 100); self.clip(NOW - 50)
        t = self.make([("down", None)])
        self.assertEqual(t.run_once(), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(t.run_once(), 0)          # still inside cooldown: no call
        self.assertEqual(len(self.sent), 1)

    def test_bad_clip_gives_up_after_max_attempts(self):
        bad = self.clip(NOW - 50)
        good = self.clip(NOW - 100)
        t = self.make([("bad", None), ("ok", "fine")] + [("bad", None), ("bad", None)])
        t.run_once()                                # bad attempt 1, good transcribed
        self.assertEqual(p25_db.get_call(self.conn, good)["transcript"], "fine")
        t.run_once(); t.run_once()                  # attempts 2, 3
        self.assertEqual(p25_db.untranscribed(self.conn, 10, pa.MAX_ATTEMPTS, 1.0), [])
        self.assertIsNone(p25_db.get_call(self.conn, bad)["transcript"])

    def test_empty_text_is_stored_not_retried(self):
        a = self.clip(NOW - 50)
        t = self.make([("ok", "")])
        t.run_once()
        self.assertEqual(p25_db.get_call(self.conn, a)["transcript"], "")
        self.assertEqual(t.run_once(), 0)

    def test_short_calls_marked_without_whisper(self):
        s = self.clip(NOW - 50, dur=0.6)
        t = self.make([])
        t.run_once()
        self.assertEqual(p25_db.get_call(self.conn, s)["transcript"], "")
        self.assertEqual(self.sent, [])

    def test_fresh_call_appends_jsonl_backfill_does_not(self):
        fresh = self.clip(NOW - 60)
        old = self.clip(NOW - 7200)
        t = self.make([("ok", "fresh words"), ("ok", "old words")])
        t.run_once()
        lines = [json.loads(x) for x in
                 (self.jsonl / f"{utc(NOW - 60, '%Y-%m-%d')}.jsonl").read_text().splitlines()]
        self.assertEqual([x["text"] for x in lines], ["fresh words"])
        self.assertEqual(lines[0]["call_id"], fresh)
        self.assertEqual(lines[0]["source"], "call")
        self.assertEqual(lines[0]["ts"], utc(NOW - 60, "%Y-%m-%dT%H:%M:%S"))
        self.assertEqual(p25_db.get_call(self.conn, old)["transcript"], "old words")


class PruneTest(Base):
    def test_age_out_clips_and_continuous(self):
        old = self.clip(NOW - 8 * 86400); new = self.clip(NOW - 3600)
        oc = self.cont(NOW - 50 * 3600); nc = self.cont(NOW - 2 * 3600)
        pa.prune(self.conn, self.base, NOW, 7, 48, 10 ** 12)
        self.assertIsNone(p25_db.get_call(self.conn, old))
        self.assertIsNotNone(p25_db.get_call(self.conn, new))
        self.assertFalse(oc.exists())
        self.assertTrue(nc.exists())

    def test_size_cap_drops_oldest_clips_first(self):
        a = self.clip(NOW - 3000, size=1000); b = self.clip(NOW - 2000, size=1000)
        c = self.clip(NOW - 1000, size=1000)
        pa.prune(self.conn, self.base, NOW, 7, 48, 2500)
        self.assertIsNone(p25_db.get_call(self.conn, a))
        self.assertIsNotNone(p25_db.get_call(self.conn, b))
        self.assertIsNotNone(p25_db.get_call(self.conn, c))

    def test_size_cap_never_deletes_newest_continuous(self):
        old = self.cont(NOW - 7200, 3600); cur = self.cont(NOW - 600, 600)
        pa.prune(self.conn, self.base, NOW, 7, 48, 1000)
        self.assertFalse(old.exists())
        self.assertTrue(cur.exists())

    def test_incidents_untouched(self):
        a = self.clip(NOW - 8 * 86400 + 60)
        iid = pa.create_incident(self.conn, self.base, "x", "", NOW - 8 * 86400, NOW - 8 * 86400 + 600, NOW - 8 * 86400 + 700)
        pa.prune(self.conn, self.base, NOW, 7, 48, 1)
        self.assertIsNone(p25_db.get_call(self.conn, a))
        inc = pa.read_incident(self.base, iid)
        self.assertEqual(len(inc["calls"]), 1)
        self.assertTrue((self.base / "incidents" / str(iid) / "clips" / inc["calls"][0]["clip"]).exists())


class ContinuousTest(Base):
    def test_continuous_at_picks_segment_containing_ts(self):
        h = NOW - (NOW % 3600) - 3600                 # top of the previous hour
        self.cont(h, 1200)                            # restarted 20 min in ->
        second = self.cont(h + 1300, 2300)            # new file, earlier part kept
        r = pa.continuous_at(self.base, h + 2000)
        self.assertEqual(r["url"], f"/api/archive/continuous/{second.name}")
        self.assertAlmostEqual(r["offset_sec"], 700)
        r = pa.continuous_at(self.base, h + 600)
        self.assertAlmostEqual(r["offset_sec"], 600)
        self.assertIsNone(pa.continuous_at(self.base, h + 1250))   # the gap

    def test_coverage_merges_and_bands(self):
        self.clip(NOW - 1000, dur=5); self.clip(NOW - 980, dur=5); self.clip(NOW - 100, dur=5)
        self.cont(NOW - 3600, 3600)
        hist = self.base / "hist.jsonl"
        hist.write_text("\n".join(json.dumps(x) for x in [
            {"ts": NOW - 5000, "mode": "p25"}, {"ts": NOW - 800, "mode": "atc"},
            {"ts": NOW - 300, "mode": "p25"}]) + "\nnot json\n")
        cov = pa.coverage(self.conn, self.base, NOW - 1200, NOW, hist, NOW)
        self.assertEqual(cov["calls"], [[NOW - 1000, NOW - 975], [NOW - 100, NOW - 95]])
        self.assertEqual(cov["modes"], [[NOW - 800, NOW - 300, "atc"]])
        self.assertEqual(len(cov["continuous"]), 1)

    def test_mode_band_open_ended_runs_to_now(self):
        hist = self.base / "hist.jsonl"
        hist.write_text(json.dumps({"ts": NOW - 100, "mode": "vdl2"}) + "\n")
        self.assertEqual(pa.mode_bands(hist, NOW - 1000, NOW, NOW), [[NOW - 100, NOW, "vdl2"]])


class IncidentTest(Base):
    def test_create_snapshot_and_delete(self):
        a = self.clip(NOW - 500)
        p25_db.set_transcript(self.conn, a, "engine 3")
        self.cont(NOW - 3600, 3600)
        iid = pa.create_incident(self.conn, self.base, "Fire", "note", NOW - 600, NOW - 400, NOW)
        inc = pa.read_incident(self.base, iid)
        self.assertEqual((inc["name"], inc["note"]), ("Fire", "note"))
        self.assertEqual(inc["calls"][0]["transcript"], "engine 3")
        self.assertNotIn("path", inc["calls"][0])
        self.assertEqual(len(inc["continuous"]), 1)
        pa.delete_incident(self.conn, self.base, iid)
        self.assertIsNone(pa.read_incident(self.base, iid))
        self.assertFalse((self.base / "incidents" / str(iid)).exists())


class TalkgroupTest(unittest.TestCase):
    def test_categories_from_trailing_parens(self):
        with tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False) as f:
            f.write("4229\tJackson PD (Police)\n4242\tFire Paging (Fire)\n9999\tNo Category\nbad line\n")
        try:
            tg = pa.load_talkgroups(Path(f.name))
        finally:
            os.unlink(f.name)
        self.assertEqual(tg["4229"], {"name": "Jackson PD (Police)", "category": "police"})
        self.assertEqual(tg["4242"]["category"], "fire")
        self.assertEqual(tg["9999"]["category"], "other")
        self.assertEqual(len(tg), 3)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_archive_core -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'p25_archive'`

- [ ] **Step 3: Implement the core of `p25_archive.py`**

Create `terraform/modules/scanner-compute/p25_archive.py`. Task 4 adds the HTTP section and `main()` below this code:

```python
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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_archive_core -v`
Expected: 15 tests, OK

- [ ] **Step 5: Commit**

```bash
git add terraform/modules/scanner-compute/p25_archive.py terraform/modules/scanner-compute/tests/test_p25_archive_core.py
git commit -m "scanner-compute: p25-archive core — transcriber, pruner, coverage, incidents

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: `p25_archive.py` HTTP API + `main()`

**Files:**
- Modify: `terraform/modules/scanner-compute/p25_archive.py` (append below the talkgroup section)
- Test: `terraform/modules/scanner-compute/tests/test_p25_archive_http.py`

**Interfaces:**
- Consumes: everything Task 3 produced, plus `p25_db`.
- Produces:
  - `make_server(cfg: Cfg, bind="127.0.0.1", port=0) -> ThreadingHTTPServer`
  - `Cfg(base, db_path, history, tags, html)`
  - The routes below. Task 5 (the page) and Task 8 (the proxy) rely on them.
    - `GET /archive`, `/archive/incidents`, `/archive/incidents/<id>` → the HTML page
    - `GET /api/archive/calls?from=&to=&tg=a,b` → `{"from","to","calls":[call…]}`
    - `GET /api/archive/search?q=&limit=` → `{"q","results":[call…]}`
    - `GET /api/archive/coverage?from=&to=` → `{"calls":[[s,e]],"continuous":[[s,e]],"modes":[[s,e,mode]]}`
    - `GET /api/archive/talkgroups` → `{tgid:{name,category}}`
    - `GET /api/archive/clip/<id>` → `audio/mpeg` (Range)
    - `GET /api/archive/continuous?ts=` → `{"url","offset_sec","start_ts"}` or 404
    - `GET /api/archive/continuous/<name>.mp3` → `audio/mpeg` (Range)
    - `GET /api/archive/incidents` → `{"incidents":[…]}`
    - `GET /api/archive/incidents/<id>` → `incident.json`
    - `GET /api/archive/incidents/<id>/(clips|continuous)/<name>.mp3` → `audio/mpeg`
    - `POST /api/archive/incidents` `{name,note,from,to}` → 201 `{"id"}`
    - `DELETE /api/archive/incidents/<id>` → `{"ok":true}`

- [ ] **Step 1: Write the failing tests**

Create `terraform/modules/scanner-compute/tests/test_p25_archive_http.py`:

```python
"""p25_archive HTTP API. Run: python3 -m unittest discover -s tests (module dir)."""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402

NOW = 1_759_400_000.0


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        (base / "continuous").mkdir()
        (base / "clips" / "d").mkdir(parents=True)
        html = base / "page.html"
        html.write_text('<!doctype html><canvas id="tl"></canvas>')
        tags = base / "tags.tsv"
        tags.write_text("4237\tSheriff / Law Disp (Police)\n")
        cls.cfg = pa.Cfg(base, str(base / "a.db"), base / "hist.jsonl", tags, html)
        conn = p25_db.connect(cls.cfg.db_path)
        clip = base / "clips" / "d" / "a.mp3"
        clip.write_bytes(bytes(range(256)) * 4)          # 1024 bytes
        cls.cid = p25_db.insert_call(conn, NOW - 100, NOW - 97, 3.0, 4237,
                                     "Sheriff / Law Disp (Police)", "88039", str(clip))
        p25_db.set_transcript(conn, cls.cid, "10-4 en route")
        p25_db.insert_call(conn, NOW - 50, NOW - 47, 3.0, 4229, "Jackson PD (Police)", "1",
                           str(clip))
        conn.close()
        start = NOW - 1800
        name = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%d_%H%M%S.mp3")
        (base / "continuous" / name).write_bytes(b"\xff" * 3600 * pa.CONT_BYTES_PER_SEC)
        cls.srv = pa.make_server(cls.cfg, "127.0.0.1", 0)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def get(self, path, headers=None):
        req = urllib.request.Request(self.url + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def send(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_page(self):
        for p in ("/archive", "/archive/incidents", "/archive/incidents/3"):
            code, h, body = self.get(p)
            self.assertEqual(code, 200, p)
            self.assertIn("text/html", h["Content-Type"])
            self.assertIn(b'id="tl"', body)

    def test_calls_range_and_filter(self):
        code, _, body = self.get(f"/api/archive/calls?from={NOW - 200}&to={NOW}")
        d = json.loads(body)
        self.assertEqual(len(d["calls"]), 2)
        code, _, body = self.get(f"/api/archive/calls?from={NOW - 200}&to={NOW}&tg=4229")
        self.assertEqual([c["tgid"] for c in json.loads(body)["calls"]], [4229])

    def test_calls_bad_params_default(self):
        code, _, body = self.get("/api/archive/calls?from=abc&to=")
        self.assertEqual(code, 200)
        d = json.loads(body)
        self.assertLessEqual(d["to"] - d["from"], pa.MAX_SPAN)

    def test_search(self):
        code, _, body = self.get("/api/archive/search?q=10-4")
        self.assertEqual([c["id"] for c in json.loads(body)["results"]], [self.cid])
        code, _, body = self.get("/api/archive/search?q=%22")
        self.assertEqual((code, json.loads(body)["results"]), (200, []))

    def test_coverage_and_talkgroups(self):
        code, _, body = self.get(f"/api/archive/coverage?from={NOW - 3600}&to={NOW}")
        cov = json.loads(body)
        self.assertEqual(set(cov), {"calls", "continuous", "modes"})
        code, _, body = self.get("/api/archive/talkgroups")
        self.assertEqual(json.loads(body)["4237"]["category"], "police")

    def test_clip_full_and_ranges(self):
        code, h, body = self.get(f"/api/archive/clip/{self.cid}")
        self.assertEqual((code, len(body), h["Accept-Ranges"]), (200, 1024, "bytes"))
        code, h, body = self.get(f"/api/archive/clip/{self.cid}", {"Range": "bytes=0-"})
        self.assertEqual((code, h["Content-Range"], len(body)), (206, "bytes 0-1023/1024", 1024))
        code, h, body = self.get(f"/api/archive/clip/{self.cid}", {"Range": "bytes=10-19"})
        self.assertEqual((code, body), (206, bytes(range(10, 20))))
        code, h, body = self.get(f"/api/archive/clip/{self.cid}", {"Range": "bytes=-4"})
        self.assertEqual(body, bytes(range(252, 256)))
        code, _, _ = self.get(f"/api/archive/clip/{self.cid}", {"Range": "bytes=5000-"})
        self.assertEqual(code, 416)

    def test_clip_missing(self):
        self.assertEqual(self.get("/api/archive/clip/99999")[0], 404)

    def test_continuous_lookup_and_file(self):
        code, _, body = self.get(f"/api/archive/continuous?ts={NOW - 900}")
        d = json.loads(body)
        self.assertAlmostEqual(d["offset_sec"], 900)
        code, h, _ = self.get(d["url"], {"Range": "bytes=0-99"})
        self.assertEqual(code, 206)
        self.assertEqual(self.get(f"/api/archive/continuous?ts={NOW - 99999}")[0], 404)

    def test_path_traversal_rejected(self):
        self.assertEqual(self.get("/api/archive/continuous/..%2F..%2Fa.db")[0], 404)
        self.assertEqual(self.get("/api/archive/incidents/1/clips/..%2F..%2Fa.db")[0], 404)

    def test_incident_lifecycle(self):
        code, d = self.send("POST", "/api/archive/incidents",
                            {"name": "Crash", "note": "I-55", "from": NOW - 200, "to": NOW})
        self.assertEqual(code, 201)
        iid = d["id"]
        code, _, body = self.get(f"/api/archive/incidents/{iid}")
        inc = json.loads(body)
        self.assertEqual(len(inc["calls"]), 2)
        clip = inc["calls"][0]["clip"]
        self.assertEqual(self.get(f"/api/archive/incidents/{iid}/clips/{clip}")[0], 200)
        _, _, body = self.get("/api/archive/incidents")
        self.assertIn(iid, [i["id"] for i in json.loads(body)["incidents"]])
        self.assertEqual(self.send("DELETE", f"/api/archive/incidents/{iid}")[0], 200)
        self.assertEqual(self.get(f"/api/archive/incidents/{iid}")[0], 404)

    def test_incident_validation(self):
        for body in ({"name": "", "from": NOW - 10, "to": NOW},
                     {"name": "x", "from": NOW, "to": NOW - 10},
                     {"name": "x", "from": NOW - 13 * 3600, "to": NOW},
                     {"name": "x"}):
            self.assertEqual(self.send("POST", "/api/archive/incidents", body)[0], 400, body)

    def test_unknown_route(self):
        self.assertEqual(self.get("/api/archive/nope")[0], 404)
        self.assertEqual(self.get("/etc/passwd")[0], 404)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_archive_http -v`
Expected: FAIL with `AttributeError: module 'p25_archive' has no attribute 'Cfg'`

- [ ] **Step 3: Append the HTTP layer and `main()` to `p25_archive.py`**

```python
# ---- HTTP ------------------------------------------------------------------
class Cfg:
    def __init__(self, base, db_path, history, tags, html):
        self.base, self.db_path = Path(base), str(db_path)
        self.history, self.tags, self.html = Path(history), Path(tags), Path(html)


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
        size = os.path.getsize(path)
    except OSError:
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
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                h.wfile.write(chunk)
                left -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "p25-archive/1.0"

    def log_message(self, fmt, *args):
        pass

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
        cfg = self.server.cfg
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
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
            if r == "calls":
                t0, t1 = _range(q, now)
                tg = [int(x) for x in q.get("tg", [""])[0].split(",") if x.strip().isdigit()]
                return self._json(200, {"from": t0, "to": t1,
                                        "calls": p25_db.calls_between(conn, t0, t1, tg or None)})
            if r == "search":
                limit = int(min(500, max(1, _float(q.get("limit", ["50"])[0], 50))))
                text = q.get("q", [""])[0]
                return self._json(200, {"q": text, "results": p25_db.search(conn, text, limit)})
            if r == "coverage":
                t0, t1 = _range(q, now)
                return self._json(200, coverage(conn, cfg.base, t0, t1, cfg.history, now))
            if r == "talkgroups":
                return self._json(200, load_talkgroups(cfg.tags))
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
        finally:
            conn.close()

    def do_POST(self):
        cfg = self.server.cfg
        if urlparse(self.path).path != "/api/archive/incidents":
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
            iid = create_incident(conn, cfg.base, name, note, t0, t1, time.time())
        finally:
            conn.close()
        log(f"incident {iid} kept: {name!r}")
        return self._json(201, {"id": iid})

    def do_DELETE(self):
        cfg = self.server.cfg
        m = re.match(r"^/api/archive/incidents/(\d+)$", urlparse(self.path).path)
        if not m:
            return self._json(404, {"error": "not found"})
        conn = p25_db.connect(cfg.db_path, init=False)
        try:
            delete_incident(conn, cfg.base, int(m[1]))
        finally:
            conn.close()
        return self._json(200, {"ok": True})


def make_server(cfg, bind=BIND, port=PORT):
    p25_db.connect(cfg.db_path).close()          # ensure schema before serving
    srv = ThreadingHTTPServer((bind, port), Handler)
    srv.daemon_threads = True
    srv.cfg = cfg
    return srv


# ---- main ------------------------------------------------------------------
def transcribe_loop(cfg, stop):
    t = Transcriber(p25_db.connect(cfg.db_path))
    while not stop.is_set():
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
    cfg = Cfg(BASE, p25_db.DB_PATH, R2_HISTORY, TGID_TAGS, HTML_PATH)
    srv = make_server(cfg)
    stop = threading.Event()
    threading.Thread(target=transcribe_loop, args=(cfg, stop), daemon=True,
                     name="transcribe").start()
    threading.Thread(target=prune_loop, args=(cfg, stop), daemon=True, name="prune").start()
    log(f"serving {BIND}:{PORT}, archive {BASE}, whisper {WHISPER_URL or '(none)'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    stop.set()


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run all module tests**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest discover -s tests -v`
Expected: all Python tests pass (p25_db 14, recorder 14, archive core 15, archive http 12, rtltcp_bridge 10)

- [ ] **Step 5: Commit**

```bash
git add terraform/modules/scanner-compute/p25_archive.py terraform/modules/scanner-compute/tests/test_p25_archive_http.py
git commit -m "scanner-compute: p25-archive HTTP API (calls/search/coverage/clips/incidents)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: Timeline page `p25_archive.html` + fixture seeder

**Files:**
- Create: `terraform/modules/scanner-compute/p25_archive.html`
- Create: `terraform/modules/scanner-compute/tests/seed_archive.py` (dev fixture; not deployed)
- Test: `terraform/modules/scanner-compute/tests/test_p25_archive_page.py`

**Interfaces:**
- Consumes: Task 4's routes. It uses relative URLs only (`/api/archive/...`), so it works both directly and behind the scanner-api proxy.
- Produces: element ids that the tests and the live acceptance check look for: `tl` (canvas), `q` (search), `jump`, `au` (audio), `xs` (transcript pane), `keep`, `results`, `incidents`.

- [ ] **Step 1: Write the failing test**

Create `terraform/modules/scanner-compute/tests/test_p25_archive_page.py`:

```python
"""Static checks on the timeline page: required ids exist, the script parses
(node --check), and it only calls relative /api/archive URLs."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "p25_archive.html"


class PageTest(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_required_ids(self):
        for i in ("tl", "q", "jump", "au", "xs", "keep", "results", "incidents", "keepdlg"):
            self.assertRegex(self.html, rf'id="{i}"', i)

    def test_title_and_dark_tokens(self):
        self.assertIn("<title>P25 Archive</title>", self.html)
        self.assertIn(":root{", self.html)

    def test_only_relative_api_urls(self):
        self.assertNotRegex(self.html, r"https?://[^\"' ]*/api/")
        self.assertIn("'/api/archive/", self.html)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_script_parses(self):
        js = "\n".join(re.findall(r"<script>(.*?)</script>", self.html, re.S))
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_archive_page -v`
Expected: FAIL with `FileNotFoundError` for `p25_archive.html`

- [ ] **Step 3: Write the page**

Create `terraform/modules/scanner-compute/p25_archive.html`:

```html
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>P25 Archive</title>
<style>
:root{--bg:#0b0c0e;--panel:#141518;--line:#26282d;--text:#e6e7ea;--dim:#9a9ea6;--faint:#62666e;
--accent:#5aa9ff;--amber:#ffae3a;--red:#ff5a4f;--police:#4f8cff;--fire:#ff5a4f;--ems:#3fcf8e;
--other:#a0a4ab;--unknown:#6b6f76;--cov:#2a4a35;--gap:#3a1f1f;--sel:rgba(90,169,255,.18)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
header{display:flex;align-items:center;gap:1rem;padding:.6rem 1rem;border-bottom:1px solid var(--line)}
header h1{font-size:1.05rem;margin:0}
header nav{margin-left:auto;display:flex;gap:1rem}
a{color:var(--accent);text-decoration:none}
.bar{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem;padding:.6rem 1rem;border-bottom:1px solid var(--line)}
button,input,textarea{font:inherit;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:.3rem .6rem}
button{cursor:pointer}button.sel{border-color:var(--accent);color:var(--accent)}
button:disabled{opacity:.4;cursor:default}
#q{min-width:16rem}
.spacer{flex:1}
#tlwrap{position:relative;padding:0 1rem}
#tl{display:block;width:100%;cursor:crosshair}
.hint{color:var(--faint);font-size:.75rem;padding:.2rem 1rem}
.lower{display:grid;grid-template-columns:minmax(260px,340px) 1fr;gap:1rem;padding:.6rem 1rem 1rem}
@media(max-width:800px){.lower{grid-template-columns:1fr}}
.player{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:.8rem;display:flex;flex-direction:column;gap:.6rem}
.player .row{display:flex;gap:.4rem;flex-wrap:wrap;align-items:center}
#au{width:100%}
#np{color:var(--dim);min-height:2.6em}
#xs{background:var(--panel);border:1px solid var(--line);border-radius:10px;height:46vh;overflow-y:auto;padding:.4rem}
.xl{display:grid;grid-template-columns:5.2rem 10rem 1fr;gap:.5rem;padding:.25rem .4rem;border-radius:6px;cursor:pointer}
.xl:hover{background:#1c1e22}.xl.on{background:#1f2a3a}
.xl time{color:var(--faint);font-family:ui-monospace,monospace;font-size:.8rem}
.xl .tg{color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.xl .tx.pending{color:var(--faint);font-style:italic}
#results{position:absolute;right:1rem;top:.3rem;z-index:5;width:min(560px,90vw);max-height:50vh;overflow-y:auto;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:.4rem;box-shadow:0 8px 30px rgba(0,0,0,.5)}
#results[hidden]{display:none}
#incidents{padding:1rem}#incidents[hidden]{display:none}
.inc{display:flex;gap:1rem;align-items:center;padding:.6rem;border:1px solid var(--line);border-radius:8px;margin-bottom:.5rem;background:var(--panel)}
.inc .meta{color:var(--dim);font-size:.85rem}
#banner{padding:.5rem 1rem;background:#1f2a3a;border-bottom:1px solid var(--line)}#banner[hidden]{display:none}
dialog{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:10px;width:min(420px,92vw)}
dialog form{display:flex;flex-direction:column;gap:.6rem}
#toast{position:fixed;bottom:1rem;left:50%;transform:translateX(-50%);background:#22252b;padding:.5rem 1rem;border-radius:8px;opacity:0;transition:opacity .3s}
#toast.show{opacity:1}
</style></head><body>
<header><h1>P25 Archive</h1><span style="color:var(--dim)">MOSWIN · Cape County</span>
<nav><a href="/">live scanner</a><a href="/archive">timeline</a><a href="/archive/incidents">incidents</a></nav></header>
<div id="banner" hidden></div>
<div id="main">
<div class="bar">
<span id="spans"></span>
<button id="back" title="earlier">&#9664;</button><button id="fwd" title="later">&#9654;</button>
<button id="now">now</button>
<input id="jump" type="datetime-local" step="60"><button id="go">go</button>
<span class="spacer"></span>
<input id="q" type="search" placeholder="search transcripts (Enter)">
</div>
<div id="tlwrap"><canvas id="tl" height="200"></canvas><div id="results" hidden></div></div>
<div class="hint">scroll = zoom · drag = pan · click = play from here · shift-drag = select span · click a talkgroup name = filter</div>
<div class="lower">
<div class="player">
<div class="row"><button id="pp">&#9654; play</button>
<button data-speed="1" class="sel">1x</button><button data-speed="1.5">1.5x</button><button data-speed="2">2x</button></div>
<div class="row"><button id="m-calls" class="sel">calls</button><button id="m-cont">continuous</button></div>
<audio id="au" controls preload="none"></audio>
<div id="np">nothing playing</div>
<button id="keep" disabled>Keep selection as incident&hellip;</button>
</div>
<div id="xs"></div>
</div>
</div>
<div id="incidents" hidden></div>
<dialog id="keepdlg"><form method="dialog">
<strong>Keep as incident</strong><span id="keepspan" style="color:var(--dim)"></span>
<input id="kname" placeholder="name (e.g. I-55 crash)" required maxlength="200">
<textarea id="knote" rows="3" placeholder="note (optional)"></textarea>
<div style="display:flex;gap:.5rem;justify-content:flex-end"><button value="cancel" formnovalidate>cancel</button><button id="ksave" value="save">keep</button></div>
</form></dialog>
<div id="toast"></div>
<script>
'use strict';
var $=function(i){return document.getElementById(i)};
var API='/api/archive/';
var LABEL_W=170,LANE_H=22,AXIS_H=24,COV_H=16,MAX_LANES=12;
var SPANS=[['1h',3600],['6h',21600],['24h',86400],['48h',172800],['7d',604800]];
var S={t1:Date.now()/1000,span:3600,tg:new Set(),mode:'calls',speed:1,calls:[],cov:{calls:[],continuous:[],modes:[]},
 tgs:{},lanes:[],playhead:null,playing:-1,contStart:null,sel:null,incident:null};
var cv=$('tl'),ctx=cv.getContext('2d'),au=$('au');
function css(v){return getComputedStyle(document.documentElement).getPropertyValue(v).trim()}
function toast(m){var t=$('toast');t.textContent=m;t.classList.add('show');clearTimeout(t._t);t._t=setTimeout(function(){t.classList.remove('show')},2600)}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function t0(){return S.t1-S.span}
function W(){return cv.clientWidth-LABEL_W}
function xOf(t){return LABEL_W+(t-t0())/S.span*W()}
function tOf(x){return t0()+(x-LABEL_W)/W()*S.span}
function fmtT(ts,secs){var d=new Date(ts*1000);var o={hour:'2-digit',minute:'2-digit',hour12:false};if(secs)o.second='2-digit';return d.toLocaleTimeString([],o)}
function fmtDT(ts){var d=new Date(ts*1000);return d.toLocaleDateString([],{weekday:'short',month:'short',day:'numeric'})+' '+fmtT(ts)}
function cat(c){if(c.tgid==null)return 'unknown';var t=S.tgs[String(c.tgid)];if(t)return t.category;var m=/\(([^)]+)\)\s*$/.exec(c.talkgroup||'');return m?m[1].toLowerCase():'other'}
function color(k){return css('--'+({police:'police',fire:'fire',ems:'ems',unknown:'unknown'}[k]||'other'))}
function laneKey(c){return c.tgid==null?'?':String(c.tgid)}
function passes(c){return !S.tg.size||S.tg.has(laneKey(c))}
function clipUrl(c){return S.incident?API+'incidents/'+S.incident.id+'/clips/'+encodeURIComponent(c.clip):API+'clip/'+c.id}
// ---- data ----
var loadTimer=null;
function scheduleLoad(){clearTimeout(loadTimer);loadTimer=setTimeout(load,250);draw();saveURL()}
function load(){
 if(S.incident){layout();draw();renderXS();return}
 var a=t0(),b=S.t1;
 Promise.all([fetch(API+'calls?from='+a+'&to='+b).then(function(r){return r.json()}),
  fetch(API+'coverage?from='+a+'&to='+b).then(function(r){return r.json()})]).then(function(res){
  var keepId=S.playing>=0&&S.calls[S.playing]?S.calls[S.playing].id:null;
  S.calls=res[0].calls||[];S.cov=res[1];
  S.playing=keepId==null?-1:S.calls.findIndex(function(c){return c.id===keepId});
  layout();draw();renderXS()}).catch(function(e){toast('load failed: '+e)})}
function layout(){
 var n={},name={};S.calls.forEach(function(c){var k=laneKey(c);n[k]=(n[k]||0)+1;name[k]=c.talkgroup||(c.tgid==null?'unknown':'TG '+c.tgid)});
 var keys=Object.keys(n).sort(function(a,b){return n[b]-n[a]});
 var lanes=keys.slice(0,MAX_LANES).map(function(k){return{key:k,name:name[k],n:n[k]}});
 if(keys.length>MAX_LANES)lanes.push({key:'*other',name:'other ('+(keys.length-MAX_LANES)+')',n:0,rest:keys.slice(MAX_LANES)});
 S.lanes=lanes;
 cv.style.height=(lanes.length*LANE_H+COV_H+AXIS_H+8)+'px'}
function laneIndex(c){var k=laneKey(c);for(var i=0;i<S.lanes.length;i++){var l=S.lanes[i];if(l.key===k||(l.rest&&l.rest.indexOf(k)>=0))return i}return -1}
// ---- drawing ----
function draw(){
 var dpr=window.devicePixelRatio||1,w=cv.clientWidth,h=cv.clientHeight;
 cv.width=w*dpr;cv.height=h*dpr;ctx.setTransform(dpr,0,0,dpr,0,0);
 ctx.clearRect(0,0,w,h);ctx.font='12px system-ui';ctx.textBaseline='middle';
 S.lanes.forEach(function(l,i){var y=i*LANE_H;
  ctx.fillStyle=i%2?'#101114':'#0d0e10';ctx.fillRect(LABEL_W,y,w-LABEL_W,LANE_H);
  var on=!S.tg.size||S.tg.has(l.key)||(l.rest&&l.rest.some(function(k){return S.tg.has(k)}));
  ctx.fillStyle=on?css('--text'):css('--faint');ctx.fillText(l.name.slice(0,24),4,y+LANE_H/2)});
 S.calls.forEach(function(c,idx){var i=laneIndex(c);if(i<0)return;
  var x=xOf(c.start_ts),x2=xOf(c.end_ts);if(x2<LABEL_W||x>w)return;
  ctx.globalAlpha=passes(c)?1:.25;ctx.fillStyle=idx===S.playing?css('--amber'):color(cat(c));
  ctx.fillRect(Math.max(LABEL_W,x),i*LANE_H+4,Math.max(2,x2-x),LANE_H-8)});
 ctx.globalAlpha=1;
 var cy=S.lanes.length*LANE_H+4;
 ctx.fillStyle=css('--gap');ctx.fillRect(LABEL_W,cy,w-LABEL_W,COV_H);
 (S.incident?[[S.incident.start_ts,S.incident.end_ts]]:S.cov.continuous).forEach(function(s){span(s[0],s[1],cy,css('--cov'))});
 (S.cov.modes||[]).forEach(function(m){span(m[0],m[1],cy,css('--amber'));var x=Math.max(LABEL_W,xOf(m[0]));
  ctx.fillStyle='#000';ctx.fillText(m[2].toUpperCase(),x+3,cy+COV_H/2)});
 ctx.fillStyle=css('--dim');ctx.fillText('coverage',4,cy+COV_H/2);
 var ay=cy+COV_H+4,step=tickStep();ctx.fillStyle=css('--faint');ctx.strokeStyle=css('--line');
 for(var t=Math.ceil(t0()/step)*step;t<=S.t1;t+=step){var x=xOf(t);
  ctx.beginPath();ctx.moveTo(x,0);ctx.lineTo(x,ay);ctx.stroke();
  ctx.fillText(step>=21600||S.span>86400?fmtDT(t):fmtT(t),x+3,ay+AXIS_H/2)}
 if(S.sel){var a=xOf(Math.min(S.sel[0],S.sel[1])),b=xOf(Math.max(S.sel[0],S.sel[1]));
  ctx.fillStyle=css('--sel');ctx.fillRect(a,0,b-a,ay)}
 if(S.playhead!=null){var px=xOf(S.playhead);if(px>=LABEL_W&&px<=w){ctx.strokeStyle=css('--red');ctx.lineWidth=2;
  ctx.beginPath();ctx.moveTo(px,0);ctx.lineTo(px,ay);ctx.stroke();ctx.lineWidth=1}}}
function span(a,b,y,c){var x=Math.max(LABEL_W,xOf(a)),x2=Math.min(cv.clientWidth,xOf(b));if(x2>x){ctx.fillStyle=c;ctx.fillRect(x,y,Math.max(1,x2-x),COV_H)}}
function tickStep(){var target=S.span/8,steps=[60,300,900,1800,3600,7200,10800,21600,43200,86400];
 for(var i=0;i<steps.length;i++)if(steps[i]>=target)return steps[i];return 86400}
// ---- transcript pane ----
function renderXS(){
 var rows=[],list=S.calls.map(function(c,i){return[c,i]}).filter(function(p){return passes(p[0])});
 var trimmed=list.length>1500;if(trimmed)list=list.slice(-1500);
 if(trimmed)rows.push('<div class="xl"><time></time><span class="tg"></span><span class="tx pending">showing the latest 1500 calls in view; zoom in for more</span></div>');
 list.forEach(function(p){var c=p[0],tx,cls='tx';
  if(c.transcript==null){tx='(pending transcription)';cls+=' pending'}
  else if(c.transcript===''){tx=c.duration<1?'(too short)':'(no speech)';cls+=' pending'}else tx=c.transcript;
  rows.push('<div class="xl'+(p[1]===S.playing?' on':'')+'" data-i="'+p[1]+'"><time>'+fmtT(c.start_ts,true)+'</time><span class="tg">'+
   esc(c.talkgroup||(c.tgid==null?'unknown':'TG '+c.tgid))+'</span><span class="'+cls+'">'+esc(tx)+'</span></div>')});
 $('xs').innerHTML=rows.join('')||'<div class="xl"><span></span><span></span><span class="tx pending">no calls in this window</span></div>';
 scrollXS()}
function scrollXS(){var el=$('xs').querySelector('.xl.on');if(el)el.scrollIntoView({block:'nearest'})}
$('xs').addEventListener('click',function(e){var r=e.target.closest('.xl');if(r&&r.dataset.i!=null)playCall(+r.dataset.i)});
// ---- playback ----
function setMode(m){S.mode=m;$('m-calls').classList.toggle('sel',m==='calls');$('m-cont').classList.toggle('sel',m==='continuous');
 if(S.playhead!=null)playFrom(S.playhead)}
function playCall(i){var c=S.calls[i];if(!c)return;S.mode='calls';$('m-calls').classList.add('sel');$('m-cont').classList.remove('sel');
 S.playing=i;S.contStart=null;au.src=clipUrl(c);au.playbackRate=S.speed;au.play().catch(function(){});
 S.playhead=c.start_ts;follow();$('np').textContent=(c.talkgroup||'unknown')+' · radio '+(c.radio||'?')+' · '+fmtDT(c.start_ts)+' · '+c.duration.toFixed(1)+'s';
 renderXS();draw()}
function nextCall(after){for(var i=0;i<S.calls.length;i++){var c=S.calls[i];if(c.start_ts>=after&&passes(c))return i}return -1}
function playFrom(t){S.playhead=t;
 if(S.mode==='calls'){var i=nextCall(t-0.5);if(i>=0)playCall(i);else toast('no calls after that point in view');return}
 if(S.incident){var cs=S.incident.continuous.filter(function(s){return s.start_ts<=t&&t<s.start_ts+s.duration});
  if(!cs.length){toast('no continuous audio at that time');return}
  startCont(API+'incidents/'+S.incident.id+'/continuous/'+encodeURIComponent(cs[0].name),cs[0].start_ts,t-cs[0].start_ts);return}
 fetch(API+'continuous?ts='+t).then(function(r){if(!r.ok)throw new Error('no continuous audio at that time');return r.json()})
  .then(function(d){startCont(d.url,d.start_ts,d.offset_sec)}).catch(function(e){toast(e.message)})}
function startCont(url,start,offset){S.playing=-1;S.contStart=start;au.src=url;au.playbackRate=S.speed;
 au.addEventListener('loadedmetadata',function f(){au.removeEventListener('loadedmetadata',f);au.currentTime=offset;au.play().catch(function(){})});
 au.load();$('np').textContent='continuous · '+fmtDT(start+offset);renderXS();draw()}
au.addEventListener('timeupdate',function(){
 if(S.contStart!=null)S.playhead=S.contStart+au.currentTime;
 else if(S.playing>=0&&S.calls[S.playing])S.playhead=S.calls[S.playing].start_ts+au.currentTime;
 follow();draw()});
au.addEventListener('ended',function(){
 if(S.contStart!=null){var nxt=S.contStart+au.duration+0.5;S.contStart=null;playFrom(nxt);return}
 if(S.playing>=0){var c=S.calls[S.playing],i=-1;
  for(var j=S.playing+1;j<S.calls.length;j++)if(passes(S.calls[j])){i=j;break}
  if(i>=0)playCall(i);else{$('np').textContent='end of calls in view';S.playing=-1;renderXS();draw()}}});
au.addEventListener('play',function(){$('pp').innerHTML='&#10073;&#10073; pause'});
au.addEventListener('pause',function(){$('pp').innerHTML='&#9654; play'});
$('pp').onclick=function(){if(au.src&&!au.ended){au.paused?au.play():au.pause()}else playFrom(S.playhead!=null?S.playhead:t0())};
document.querySelectorAll('[data-speed]').forEach(function(b){b.onclick=function(){S.speed=+b.dataset.speed;au.playbackRate=S.speed;
 document.querySelectorAll('[data-speed]').forEach(function(x){x.classList.toggle('sel',x===b)})}});
$('m-calls').onclick=function(){setMode('calls')};$('m-cont').onclick=function(){setMode('continuous')};
function follow(){if(S.incident||S.playhead==null)return;
 if(S.playhead>S.t1||S.playhead<t0()){S.t1=S.playhead+S.span*0.75;scheduleLoad()}}
// ---- interaction ----
var drag=null;
cv.addEventListener('mousedown',function(e){var x=e.offsetX;drag={x:x,t1:S.t1,shift:e.shiftKey,moved:false};
 if(e.shiftKey&&x>LABEL_W){S.sel=[tOf(x),tOf(x)];$('keep').disabled=true}});
window.addEventListener('mousemove',function(e){if(!drag)return;var x=e.clientX-cv.getBoundingClientRect().left,dx=x-drag.x;
 if(Math.abs(dx)>3)drag.moved=true;
 if(drag.shift&&S.sel){S.sel[1]=tOf(Math.max(LABEL_W,x));draw()}
 else if(drag.moved&&!S.incident){S.t1=Math.min(Date.now()/1000+60,drag.t1-dx/W()*S.span);scheduleLoad()}});
window.addEventListener('mouseup',function(e){if(!drag)return;var d=drag;drag=null;
 if(d.shift&&S.sel){$('keep').disabled=Math.abs(S.sel[1]-S.sel[0])<5;draw();return}
 if(d.moved)return;
 if(d.x<LABEL_W){var y=e.clientY-cv.getBoundingClientRect().top,li=Math.floor(y/LANE_H),l=S.lanes[li];
  if(l){var ks=l.rest||[l.key],all=ks.every(function(k){return S.tg.has(k)});ks.forEach(function(k){all?S.tg.delete(k):S.tg.add(k)});
   draw();renderXS();saveURL()}return}
 var t=tOf(d.x),y2=e.clientY-cv.getBoundingClientRect().top,li2=Math.floor(y2/LANE_H);
 for(var i=0;i<S.calls.length;i++){var c=S.calls[i];if(laneIndex(c)===li2&&xOf(c.start_ts)-2<=d.x&&d.x<=Math.max(xOf(c.end_ts),xOf(c.start_ts)+2)+2){playCall(i);return}}
 playFrom(t)});
cv.addEventListener('wheel',function(e){if(S.incident)return;e.preventDefault();var x=Math.max(LABEL_W,e.offsetX),tc=tOf(x);
 var ns=Math.min(604800,Math.max(300,S.span*(e.deltaY>0?1.25:0.8)));
 S.span=ns;S.t1=Math.min(Date.now()/1000+60,tc+(1-(x-LABEL_W)/W())*ns);markSpan();scheduleLoad()},{passive:false});
window.addEventListener('resize',draw);
function markSpan(){document.querySelectorAll('#spans button').forEach(function(b){b.classList.toggle('sel',+b.dataset.s===S.span)})}
$('spans').innerHTML=SPANS.map(function(s){return '<button data-s="'+s[1]+'">'+s[0]+'</button>'}).join(' ');
document.querySelectorAll('#spans button').forEach(function(b){b.onclick=function(){var mid=S.playhead||S.t1;S.span=+b.dataset.s;
 S.t1=Math.min(Date.now()/1000+60,S.playhead?mid+S.span/2:Date.now()/1000);markSpan();scheduleLoad()}});
$('back').onclick=function(){S.t1-=S.span/2;scheduleLoad()};
$('fwd').onclick=function(){S.t1=Math.min(Date.now()/1000+60,S.t1+S.span/2);scheduleLoad()};
$('now').onclick=function(){S.t1=Date.now()/1000;scheduleLoad()};
$('go').onclick=function(){var v=$('jump').value;if(!v)return;var t=new Date(v).getTime()/1000;
 S.t1=Math.min(Date.now()/1000+60,t+S.span/2);S.playhead=t;scheduleLoad()};
// ---- search ----
$('q').addEventListener('keydown',function(e){if(e.key==='Escape'){$('results').hidden=true;return}
 if(e.key!=='Enter')return;var q=$('q').value.trim();if(!q){$('results').hidden=true;return}
 fetch(API+'search?q='+encodeURIComponent(q)+'&limit=100').then(function(r){return r.json()}).then(function(d){
  var rs=d.results||[],box=$('results');
  box.innerHTML='<div style="display:flex;justify-content:space-between;padding:.2rem .4rem;color:var(--dim)"><span>'+rs.length+' result(s) for &ldquo;'+esc(q)+'&rdquo;</span><a href="#" id="rclose">close</a></div>'+
   rs.map(function(c){return '<div class="xl" data-ts="'+c.start_ts+'" data-id="'+c.id+'"><time>'+fmtDT(c.start_ts)+'</time><span class="tg">'+esc(c.talkgroup||'unknown')+'</span><span class="tx">'+esc(c.transcript)+'</span></div>'}).join('');
  box.hidden=false;$('rclose').onclick=function(ev){ev.preventDefault();box.hidden=true}})});
$('results').addEventListener('click',function(e){var r=e.target.closest('.xl[data-ts]');if(!r)return;
 var ts=+r.dataset.ts,id=+r.dataset.id;S.span=Math.min(S.span,3600);markSpan();S.t1=ts+S.span/2;S.playhead=ts;$('results').hidden=true;
 clearTimeout(loadTimer);saveURL();
 Promise.all([fetch(API+'calls?from='+t0()+'&to='+S.t1).then(function(x){return x.json()}),
  fetch(API+'coverage?from='+t0()+'&to='+S.t1).then(function(x){return x.json()})]).then(function(res){
  S.calls=res[0].calls||[];S.cov=res[1];layout();var i=S.calls.findIndex(function(c){return c.id===id});
  if(i>=0)playCall(i);else{draw();renderXS()}})});
// ---- keep ----
$('keep').onclick=function(){if(!S.sel)return;var a=Math.min(S.sel[0],S.sel[1]),b=Math.max(S.sel[0],S.sel[1]);
 $('keepspan').textContent=fmtDT(a)+' → '+fmtT(b)+' ('+Math.round((b-a)/60)+' min)';$('keepdlg').showModal()};
$('keepdlg').addEventListener('close',function(){if($('keepdlg').returnValue!=='save'||!S.sel)return;
 var a=Math.min(S.sel[0],S.sel[1]),b=Math.max(S.sel[0],S.sel[1]);
 fetch(API+'incidents',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({name:$('kname').value,note:$('knote').value,from:a,to:b})}).then(function(r){
  if(r.status===403)throw new Error('admin required to keep incidents off-LAN');
  return r.json().then(function(j){if(!r.ok)throw new Error(j.error||'keep failed');return j})})
  .then(function(j){toast('kept as incident #'+j.id);S.sel=null;$('keep').disabled=true;$('kname').value='';$('knote').value='';draw()})
  .catch(function(e){toast(e.message)})});
// ---- incidents views ----
function incidentsList(){$('main').hidden=true;var box=$('incidents');box.hidden=false;
 fetch(API+'incidents').then(function(r){return r.json()}).then(function(d){var l=d.incidents||[];
  box.innerHTML='<h2 style="margin-top:0">Kept incidents</h2>'+(l.length?l.map(function(i){
   return '<div class="inc"><div style="flex:1"><a href="/archive/incidents/'+i.id+'"><strong>'+esc(i.name)+'</strong></a><div class="meta">'+
    fmtDT(i.start_ts)+' → '+fmtT(i.end_ts)+' · kept '+fmtDT(i.created_ts)+(i.note?' · '+esc(i.note):'')+'</div></div>'+
    '<button data-del="'+i.id+'">delete</button></div>'}).join(''):'<p style="color:var(--dim)">None yet. Shift-drag a span on the timeline, then &ldquo;Keep selection&rdquo;.</p>');
  box.querySelectorAll('[data-del]').forEach(function(b){b.onclick=function(){if(!confirm('Delete this incident and its saved audio?'))return;
   fetch(API+'incidents/'+b.dataset.del,{method:'DELETE'}).then(function(r){if(r.status===403)throw new Error('admin required');incidentsList()}).catch(function(e){toast(e.message)})}})})}
function incidentView(id){fetch(API+'incidents/'+id).then(function(r){if(!r.ok)throw new Error('incident not found');return r.json()}).then(function(inc){
 S.incident=inc;S.calls=inc.calls||[];S.cov={calls:[],continuous:[],modes:[]};
 var pad=Math.max(60,(inc.end_ts-inc.start_ts)*0.05);S.span=inc.end_ts-inc.start_ts+2*pad;S.t1=inc.end_ts+pad;
 var b=$('banner');b.hidden=false;b.innerHTML='Incident: <strong>'+esc(inc.name)+'</strong> · '+fmtDT(inc.start_ts)+' → '+fmtT(inc.end_ts)+(inc.note?' · '+esc(inc.note):'')+' · <a href="/archive/incidents">all incidents</a>';
 ['back','fwd','now','go','jump','q','keep'].forEach(function(i){$(i).disabled=true});$('spans').hidden=true;
 layout();draw();renderXS()}).catch(function(e){toast(e.message)})}
// ---- URL state ----
function saveURL(){if(S.incident||location.pathname!=='/archive')return;
 var p=new URLSearchParams();p.set('t',Math.round(S.t1));p.set('span',Math.round(S.span));if(S.tg.size)p.set('tg',Array.from(S.tg).join(','));
 history.replaceState(null,'','/archive?'+p.toString())}
function init(){
 fetch(API+'talkgroups').then(function(r){return r.json()}).then(function(t){S.tgs=t;draw()}).catch(function(){});
 var m=/^\/archive\/incidents(?:\/(\d+))?\/?$/.exec(location.pathname);
 if(m&&!m[1]){incidentsList();return}
 if(m&&m[1]){incidentView(m[1]);return}
 var p=new URLSearchParams(location.search);
 if(p.get('span'))S.span=Math.min(604800,Math.max(300,+p.get('span')||3600));
 if(p.get('t'))S.t1=+p.get('t')||S.t1;
 if(p.get('tg'))p.get('tg').split(',').forEach(function(k){if(k)S.tg.add(k)});
 markSpan();layout();load()}
init();
setInterval(function(){if(!S.incident&&Date.now()/1000-S.t1<120&&!drag){S.t1=Date.now()/1000;load()}},15000);
</script>
</body></html>
```

- [ ] **Step 4: Run the page tests**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_p25_archive_page -v`
Expected: 4 tests, OK

- [ ] **Step 5: Write the fixture seeder**

Create `terraform/modules/scanner-compute/tests/seed_archive.py`:

```python
#!/usr/bin/env python3
"""Dev fixture: build a fake archive (real tiny MP3 clips + one continuous hour)
and serve it with p25_archive on 127.0.0.1:8099 for browser checks.
Run: python3 tests/seed_archive.py /tmp/p25fixture   (Ctrl-C to stop)"""
import random
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402

TGS = [(4237, "Sheriff / Law Disp (Police)"), (4229, "Jackson PD (Police)"),
       (4242, "Fire Paging (Fire)"), (4250, "EMS Ops (EMS)"), (None, None)]
WORDS = "10-4 en route structure fire Kingshighway William medic on scene copy that".split()


def tone(path, secs):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={secs}", "-ac", "1", "-ar", "8000",
                    "-b:a", "16k", str(path)], check=True)


def main(root):
    base = Path(root)
    for sub in ("clips/x", "continuous", "incidents"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    sample = base / "clips" / "x" / "sample.mp3"
    tone(sample, 3)
    conn = p25_db.connect(str(base / "archive.db"))
    now = time.time()
    rnd = random.Random(1)
    for i in range(300):
        tgid, name = rnd.choice(TGS)
        start = now - rnd.uniform(0, 6 * 3600)
        cid = p25_db.insert_call(conn, start, start + 3, 3.0, tgid, name, "88039", str(sample))
        if i % 4:
            p25_db.set_transcript(conn, cid, " ".join(rnd.sample(WORDS, 5)))
    hour = now - 1800
    name = datetime.fromtimestamp(hour, timezone.utc).strftime("%Y-%m-%d_%H%M%S.mp3")
    tone(base / "continuous" / name, 1800)
    hist = base / "hist.jsonl"
    hist.write_text(f'{{"ts": {now - 7200}, "mode": "atc"}}\n{{"ts": {now - 5400}, "mode": "p25"}}\n')
    tags = base / "tags.tsv"
    tags.write_text("".join(f"{t}\t{n}\n" for t, n in TGS if t))
    html = Path(__file__).resolve().parent.parent / "p25_archive.html"
    cfg = pa.Cfg(base, str(base / "archive.db"), hist, tags, html)
    srv = pa.make_server(cfg, "127.0.0.1", 8099)
    print("serving http://127.0.0.1:8099/archive")
    srv.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/p25fixture")
```

- [ ] **Step 6: Browser smoke check against the fixture**

Run `python3 terraform/modules/scanner-compute/tests/seed_archive.py "$SCRATCH/p25fixture"` in the background, where `$SCRATCH` is the session scratchpad. Then use the Playwright MCP tools (`browser_navigate` to `http://127.0.0.1:8099/archive?span=21600`, `browser_console_messages`, `browser_take_screenshot`) to confirm each of the following:

1. There are no console errors.
2. Lanes and blocks for 4 talkgroups plus "unknown" render, and the coverage strip shows an amber ATC band.
3. Clicking a block plays it, and the playhead and the highlighted transcript row move.
4. Searching `structure` lists results, and clicking one centers the timeline and plays the call.
5. Shift-dragging a span enables Keep. Saving creates an incident that shows at `/archive/incidents` and opens at `/archive/incidents/1`.
6. The "continuous" mode plays from a clicked time inside the last 30 minutes.

Fix any defects in the page before committing. Stop the seeder afterwards.

- [ ] **Step 7: Commit**

```bash
git add terraform/modules/scanner-compute/p25_archive.html terraform/modules/scanner-compute/tests/seed_archive.py \
  terraform/modules/scanner-compute/tests/test_p25_archive_page.py
git commit -m "scanner-compute: P25 archive timeline page (lanes, coverage, playback, search, keep)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: `r2_mode.sh` (platform-owned) + `r2_return.sh`

**Files:**
- Create: `terraform/modules/scanner-compute/r2_mode.sh`
- Create: `terraform/modules/scanner-compute/r2_return.sh`
- Test: `terraform/modules/scanner-compute/tests/test_r2_mode.sh`
- Test: `terraform/modules/scanner-compute/tests/test_r2_return.sh`

**Interfaces:**
- Produces files in `$STATE_DIR` (default `/var/lib/scanner-compute`):
  - `r2-state.json` = `{"mode":"atc","since":1759400000}`, written by r2_mode.sh, or adopted by r2_return.sh.
  - `r2-history.jsonl` lines `{"ts":1759400000,"mode":"atc"}`, read by p25-archive `mode_bands`.
  - `r2-latch.json` = `{"mode":"atc","latched":true,"hold_until":0}`. scanner-api writes it (Task 8). r2_mode.sh deletes it when the mode is p25.
- The CLI is unchanged: `r2-mode.sh {noaa|p25|ais|atc|acars|vdl2}`, so the sudoers entry stays as it is.

- [ ] **Step 1: Write the failing r2_mode harness**

Create `terraform/modules/scanner-compute/tests/test_r2_mode.sh`:

```bash
#!/usr/bin/env bash
# Harness for r2_mode.sh: shims systemctl/ssh, zero settle sleeps, temp state dir.
# Run: bash tests/test_r2_mode.sh   (from the scanner-compute module dir)
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../r2_mode.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"; mkdir -p "$T/bin" "$T/state"
  export R2_MODE_STATE_DIR="$T/state" R2_MODE_LOCK="$T/lock" R2_MODE_SETTLE_STOP=0 R2_MODE_SETTLE_BOUNCE=0
  export FAKE_DIR="$T"
  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_DIR/systemctl.log"
SHIM
  cat > "$T/bin/ssh" <<'SHIM'
#!/usr/bin/env bash
echo bounce >> "$FAKE_DIR/ssh.log"
SHIM
  chmod +x "$T/bin/"*
}
run() { PATH="$T/bin:$PATH" bash "$SCRIPT" "$@" >> "$T/out.log" 2>&1; }
check() { local d="$1"; shift; if eval "$@"; then PASS=$((PASS+1)); echo "ok   - $d"; else FAIL=$((FAIL+1)); echo "FAIL - $d  [$*]"; cat "$T/out.log"; fi; }
jq_() { python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$1" "$2"; }

echo "# switch to atc writes state + history, starts monitor"
setup; run atc
check "state mode atc" '[ "$(jq_ "$T/state/r2-state.json" mode)" = atc ]'
check "since is recent" '[ $(( $(date +%s) - $(jq_ "$T/state/r2-state.json" since) )) -lt 5 ]'
check "history line" 'grep -q "\"mode\": *\"atc\"" "$T/state/r2-history.jsonl"'
check "monitor started" 'grep -q "start monitor.service" "$T/systemctl.log"'
check "source bounced" '[ -s "$T/ssh.log" ]'
rm -rf "$T"

echo "# p25 clears the latch; other modes keep it"
setup; echo '{"mode":"atc","latched":true,"hold_until":0}' > "$T/state/r2-latch.json"
run atc
check "latch kept on atc recovery" '[ -f "$T/state/r2-latch.json" ]'
run p25
check "latch cleared on p25" '[ ! -f "$T/state/r2-latch.json" ]'
check "op25 started" 'grep -q "start rtltcp-bridge.service op25-ems.service op25-watch.timer" "$T/systemctl.log"'
rm -rf "$T"

echo "# invalid mode stops nothing"
setup; run bogus; rc=$?
check "nonzero exit" '[ "$rc" -ne 0 ] || grep -q usage "$T/out.log"'
check "no systemctl calls" '[ ! -f "$T/systemctl.log" ]'
check "no state written" '[ ! -f "$T/state/r2-state.json" ]'
rm -rf "$T"

echo "# history trimmed past 3000 lines"
setup
for i in $(seq 1 3005); do echo "{\"ts\":$i,\"mode\":\"p25\"}"; done > "$T/state/r2-history.jsonl"
run vdl2
check "trimmed to <= 2001 lines" '[ "$(wc -l < "$T/state/r2-history.jsonl")" -le 2001 ]'
check "newest kept" 'tail -1 "$T/state/r2-history.jsonl" | grep -q vdl2'
rm -rf "$T"

echo "# $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd terraform/modules/scanner-compute && bash tests/test_r2_mode.sh`
Expected: FAIL lines (the script does not exist yet)

- [ ] **Step 3: Implement `r2_mode.sh`**

Create `terraform/modules/scanner-compute/r2_mode.sh`. It is the live `.83` script (including the `ais` case) plus validation, a lock, state, history and the latch clear:

```bash
#!/usr/bin/env bash
# Single authority for the R2/discone source (scanner-compute / .83).
# platform-managed — terraform re-apply rewrites it (was keep-if-absent until
# 2026-10-02; the live copy then matched this minus the state/lock additions).
#
# Stops all R2 users, bounces the Pi source fresh (forced-command key; it
# degrades on client switches), then starts the mode. Also records
#   r2-state.json     {mode, since}  — r2-return's 30-min clock + cooldown
#   r2-history.jsonl  {ts, mode}     — the P25 archive's coverage bands
# and clears r2-latch.json (written by scanner-api) when P25 is chosen.
# Switches are serialized with flock so r2-return / the watchdogs / the UI
# can never interleave a stop-bounce-start.
set -uo pipefail
MODE="${1:-}"
STATE_DIR="${R2_MODE_STATE_DIR:-/var/lib/scanner-compute}"
LOCK="${R2_MODE_LOCK:-/run/r2-mode.lock}"
SETTLE_STOP="${R2_MODE_SETTLE_STOP:-2}"
SETTLE_BOUNCE="${R2_MODE_SETTLE_BOUNCE:-5}"
ALL="wx-on-r2.service vdl2-on-r2.service acars-on-r2.service monitor.service op25-watch.timer op25-ems.service rtltcp-bridge.service"

case "$MODE" in
  noaa|p25|ais|atc|acars|vdl2) ;;
  *) echo "usage: r2-mode.sh {noaa|p25|atc|acars|vdl2}" >&2; exit 2 ;;
esac

exec 9>"$LOCK"
flock -w 90 9 || { echo "r2-mode: another switch is still running" >&2; exit 1; }

now="$(date +%s)"
mkdir -p "$STATE_DIR"
printf '{"mode": "%s", "since": %s}\n' "$MODE" "$now" > "$STATE_DIR/r2-state.json.tmp" \
  && mv "$STATE_DIR/r2-state.json.tmp" "$STATE_DIR/r2-state.json"
printf '{"ts": %s, "mode": "%s"}\n' "$now" "$MODE" >> "$STATE_DIR/r2-history.jsonl"
if [ "$(wc -l < "$STATE_DIR/r2-history.jsonl")" -gt 3000 ]; then
  tail -n 2000 "$STATE_DIR/r2-history.jsonl" > "$STATE_DIR/r2-history.jsonl.tmp" \
    && mv "$STATE_DIR/r2-history.jsonl.tmp" "$STATE_DIR/r2-history.jsonl"
fi
chmod 0644 "$STATE_DIR/r2-state.json" "$STATE_DIR/r2-history.jsonl" 2>/dev/null || true
[ "$MODE" = p25 ] && rm -f "$STATE_DIR/r2-latch.json"

systemctl stop $ALL 2>/dev/null || true
sleep "$SETTLE_STOP"
if timeout 12 ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -i /root/.ssh/id_ed25519 rgardner@radio.srvr bounce 2>/dev/null; then
  echo "r2-mode: R2 source bounced fresh"
else
  echo "r2-mode: WARN source bounce failed (op25 may run deaf)" >&2
fi
sleep "$SETTLE_BOUNCE"
case "$MODE" in
  noaa) systemctl reset-failed wx-on-r2.service 2>/dev/null || true; systemctl start wx-on-r2.service ;;
  p25)  systemctl reset-failed rtltcp-bridge.service op25-ems.service 2>/dev/null || true
        systemctl start rtltcp-bridge.service op25-ems.service op25-watch.timer ;;
  ais)  systemctl reset-failed rtltcp-bridge.service 2>/dev/null || true
        systemctl start rtltcp-bridge.service ;;
  vdl2) systemctl reset-failed vdl2-on-r2.service 2>/dev/null || true
        systemctl start vdl2-on-r2.service ;;
  acars) systemctl reset-failed acars-on-r2.service 2>/dev/null || true
        systemctl start acars-on-r2.service ;;
  atc)  systemctl reset-failed monitor.service 2>/dev/null || true; systemctl start monitor.service ;;
esac
echo "r2-mode -> $MODE"
```

- [ ] **Step 4: Run the r2_mode harness**

Run: `cd terraform/modules/scanner-compute && bash tests/test_r2_mode.sh`
Expected: `# 13 passed, 0 failed`

- [ ] **Step 5: Write the failing r2_return harness**

Create `terraform/modules/scanner-compute/tests/test_r2_return.sh`:

```bash
#!/usr/bin/env bash
# Harness for r2_return.sh: shims systemctl, stub r2-mode.sh, temp state dir.
# Run: bash tests/test_r2_return.sh   (from the scanner-compute module dir)
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../r2_return.sh"
PASS=0; FAIL=0

setup() {
  T="$(mktemp -d)"; mkdir -p "$T/bin" "$T/state"
  export R2_RETURN_STATE_DIR="$T/state" R2_RETURN_R2_MODE="$T/bin/r2-mode.sh"
  export FAKE_DIR="$T" FAKE_ACTIVE="" FAKE_FAILED=""
  cat > "$T/bin/systemctl" <<'SHIM'
#!/usr/bin/env bash
verb="$1"; shift; [ "${1:-}" = "--quiet" ] && shift
case "$verb" in
  is-active) [[ " $FAKE_ACTIVE " == *" $1 "* ]] && exit 0 || exit 3;;
  is-failed) [[ " $FAKE_FAILED " == *" $1 "* ]] && exit 0 || exit 1;;
esac
exit 0
SHIM
  cat > "$T/bin/r2-mode.sh" <<'SHIM'
#!/usr/bin/env bash
echo "$1" >> "$FAKE_DIR/r2mode.log"
SHIM
  chmod +x "$T/bin/"*
}
state() { printf '{"mode": "%s", "since": %s}\n' "$1" "$(( $(date +%s) - $2 ))" > "$T/state/r2-state.json"; }
latch() { printf '{"mode": "%s", "latched": %s, "hold_until": %s}\n' "$1" "$2" "$3" > "$T/state/r2-latch.json"; }
run() { PATH="$T/bin:$PATH" bash "$SCRIPT" >> "$T/out.log" 2>&1; }
returned() { [ -f "$T/r2mode.log" ] && grep -qx p25 "$T/r2mode.log"; }
check() { local d="$1"; shift; if eval "$@"; then PASS=$((PASS+1)); echo "ok   - $d"; else FAIL=$((FAIL+1)); echo "FAIL - $d  [$*]"; cat "$T/out.log"; fi; }

echo "# p25 running -> nothing"
setup; export FAKE_ACTIVE="op25-ems.service"; state p25 99999; run
check "no switch on p25" '! returned'; rm -rf "$T"

echo "# atc unlatched past 30 min -> p25"
setup; export FAKE_ACTIVE="monitor.service"; state atc 1900; run
check "returned" 'returned'; rm -rf "$T"

echo "# atc unlatched at 10 min -> nothing"
setup; export FAKE_ACTIVE="monitor.service"; state atc 600; run
check "not yet" '! returned'; rm -rf "$T"

echo "# atc latched -> nothing"
setup; export FAKE_ACTIVE="monitor.service"; state atc 99999; latch atc true 0; run
check "latch holds" '! returned'; rm -rf "$T"

echo "# stale latch for another mode -> ignored"
setup; export FAKE_ACTIVE="vdl2-on-r2.service"; state vdl2 1900; latch atc true 0; run
check "stale latch ignored" 'returned'; rm -rf "$T"

echo "# hold_until in the future -> nothing; in the past -> p25"
setup; export FAKE_ACTIVE="monitor.service"; state atc 1900; latch atc false $(( $(date +%s) + 600 )); run
check "hold respected" '! returned'
latch atc false $(( $(date +%s) - 5 )); run
check "returns after hold" 'returned'; rm -rf "$T"

echo "# idle past cooldown -> p25 (boot / ATC stopped)"
setup; state atc 300; run
check "idle returns" 'returned'; rm -rf "$T"

echo "# idle within cooldown (switch in progress) -> nothing"
setup; state atc 30; run
check "mid-switch ignored" '! returned'; rm -rf "$T"

echo "# idle with a failed mode unit -> leave it to the watchdogs"
setup; export FAKE_FAILED="acars-on-r2.service"; state acars 300; run
check "failed unit not ours" '! returned'; rm -rf "$T"

echo "# no state file -> adopt the running mode, no switch"
setup; export FAKE_ACTIVE="monitor.service"; run
check "no switch" '! returned'
check "adopted atc" 'grep -q "\"atc\"" "$T/state/r2-state.json"'; rm -rf "$T"

echo "# state disagrees with running unit -> adopt, no switch"
setup; export FAKE_ACTIVE="acars-on-r2.service"; state p25 99999; run
check "no switch on mismatch" '! returned'
check "adopted acars" 'grep -q "\"acars\"" "$T/state/r2-state.json"'; rm -rf "$T"

echo "# $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
```

- [ ] **Step 6: Run it to verify it fails**

Run: `cd terraform/modules/scanner-compute && bash tests/test_r2_return.sh`
Expected: FAIL lines (the script does not exist yet)

- [ ] **Step 7: Implement `r2_return.sh`**

Create `terraform/modules/scanner-compute/r2_return.sh`:

```bash
#!/usr/bin/env bash
# Discone auto-return to P25 (scanner-compute / .83). platform-managed —
# terraform re-apply rewrites it; tune via env (r2-return.service).
#
# P25 is the discone default (2026-10-02): any other mode returns to P25 after
# R2_RETURN_AFTER_SEC (30 min) unless the switch was LATCHED, or a scheduled
# job asked to hold it until `hold_until` (atc-rec). An idle discone (fresh
# boot, ATC stopped) returns at the next tick. A latch only counts while its
# mode matches the running mode. COOLDOWN after any switch keeps it from
# firing while r2-mode.sh is mid stop->bounce->start (all units briefly
# inactive). A FAILED mode unit is left to op25-watch / r2-watch.
set -uo pipefail

STATE_DIR="${R2_RETURN_STATE_DIR:-/var/lib/scanner-compute}"
R2_MODE="${R2_RETURN_R2_MODE:-/opt/scanner-compute/r2-mode.sh}"
AFTER="${R2_RETURN_AFTER_SEC:-1800}"
COOLDOWN="${R2_RETURN_COOLDOWN:-120}"
MODES="p25:op25-ems.service atc:monitor.service acars:acars-on-r2.service vdl2:vdl2-on-r2.service"

log() { echo "r2-return: $*"; }

# jget <file> <key> -> value ("" if missing/unreadable; numbers as ints, bools lower-case)
jget() {
  python3 - "$1" "$2" <<'PY'
import json, sys
try:
    v = json.load(open(sys.argv[1])).get(sys.argv[2])
except Exception:
    v = None
if isinstance(v, bool):
    print(str(v).lower())
elif isinstance(v, (int, float)):
    print(int(v))
elif v is None:
    print("")
else:
    print(v)
PY
}

now="$(date +%s)"
active=""
for mu in $MODES; do
  if systemctl is-active --quiet "${mu#*:}"; then active="${mu%%:*}"; break; fi
done
[ "$active" = p25 ] && exit 0

st_mode="$(jget "$STATE_DIR/r2-state.json" mode)"
since="$(jget "$STATE_DIR/r2-state.json" since)"

if [ -n "$active" ] && { [ -z "$since" ] || [ "$st_mode" != "$active" ]; }; then
  # Started outside r2-mode.sh (or first run): adopt it, start its clock now.
  printf '{"mode": "%s", "since": %s}\n' "$active" "$now" > "$STATE_DIR/r2-state.json"
  log "adopted running mode $active"
  exit 0
fi
since="${since:-0}"
[ $((now - since)) -lt "$COOLDOWN" ] && exit 0

if [ -z "$active" ]; then
  for mu in $MODES; do
    systemctl is-failed --quiet "${mu#*:}" && exit 0
  done
  log "discone idle — returning to P25"
  "$R2_MODE" p25
  exit 0
fi

l_mode="$(jget "$STATE_DIR/r2-latch.json" mode)"
if [ "$l_mode" = "$active" ]; then
  [ "$(jget "$STATE_DIR/r2-latch.json" latched)" = true ] && exit 0
  hold="$(jget "$STATE_DIR/r2-latch.json" hold_until)"
  [ -n "$hold" ] && [ "$now" -lt "$hold" ] && exit 0
fi

if [ $((now - since)) -ge "$AFTER" ]; then
  log "$active for $(( (now - since) / 60 )) min, unlatched — returning to P25"
  "$R2_MODE" p25
fi
```

- [ ] **Step 8: Run both harnesses plus the existing watchdog harnesses**

Run: `cd terraform/modules/scanner-compute && bash tests/test_r2_mode.sh && bash tests/test_r2_return.sh && bash tests/test_op25_watch.sh && bash tests/test_r2_watch.sh`
Expected: `13 passed`, `14 passed`, `13 passed`, `15 passed`, each with `0 failed`

- [ ] **Step 9: Commit**

```bash
git add terraform/modules/scanner-compute/r2_mode.sh terraform/modules/scanner-compute/r2_return.sh \
  terraform/modules/scanner-compute/tests/test_r2_mode.sh terraform/modules/scanner-compute/tests/test_r2_return.sh
git commit -m "scanner-compute: r2-mode state/history/lock + r2-return (P25 default, latch-aware)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: Provisioner wiring (`main.tf` + `provision-scanner.sh.tpl`)

**Files:**
- Modify: `terraform/modules/scanner-compute/main.tf` (the `templatefile` map, around lines 162–174)
- Modify: `terraform/modules/scanner-compute/provision-scanner.sh.tpl`

**Interfaces:**
- Consumes the files from Tasks 1–6 as template variables `p25_db_py`, `p25_recorder_py`, `p25_archive_py`, `p25_archive_html`, `r2_mode_sh` and `r2_return_sh`.
- Produces these units on .83: `p25-recorder.service`, `p25-continuous.service`, `p25-archive.service`, `r2-return.service`, `r2-return.timer`, plus `/etc/scanner-compute/p25-archive.env` (keep-if-absent).

- [ ] **Step 1: Add the template variables**

In `main.tf`, inside the `templatefile(... {` map, after `r2_watch_sh = file("${path.module}/r2_watch.sh")`, add:

```hcl
    r2_mode_sh              = file("${path.module}/r2_mode.sh")
    r2_return_sh            = file("${path.module}/r2_return.sh")
    p25_db_py               = file("${path.module}/p25_db.py")
    p25_recorder_py         = file("${path.module}/p25_recorder.py")
    p25_archive_py          = file("${path.module}/p25_archive.py")
    p25_archive_html        = file("${path.module}/p25_archive.html")
```

- [ ] **Step 2: Make `r2-mode.sh` platform-owned**

In `provision-scanner.sh.tpl`, replace the whole block from `if [ -f /opt/scanner-compute/r2-mode.sh ]; then` through its closing `fi` (the inline keep-if-absent script, about lines 373–405) with:

```bash
# r2_mode.sh, platform-owned (ALWAYS rewritten since 2026-10-02): stop-all ->
# Pi source bounce -> start, plus r2-state.json / r2-history.jsonl for
# r2-return and the P25 archive coverage strip, flock-serialized. scanner-api
# writes r2-latch.json before calling it (sudoers args unchanged).
cat > /opt/scanner-compute/r2-mode.sh <<'R2MODEEOF'
${r2_mode_sh}
R2MODEEOF
chmod +x /opt/scanner-compute/r2-mode.sh
```

- [ ] **Step 3: Point new installs of `ems.liq` at 23460 and migrate existing ones**

In the keep-if-absent `ems.liq` heredoc, change `audio.py -u 23456 -x 1.35 -s` to `audio.py -u 23460 -x 1.35 -s`. Right after that `if/else/fi` block, add:

```bash
# p25-recorder owns op25's audio ports (23456/23457) and forwards to
# 23460/23461; audio.py binds P and P+1. Migrate a hand-kept ems.liq in place.
EMS_LIQ_MIGRATED=""
if grep 'audio.py -u 23456 ' /opt/scanner-compute/ems.liq >/dev/null; then
  sed -i 's|audio.py -u 23456 |audio.py -u 23460 |' /opt/scanner-compute/ems.liq
  EMS_LIQ_MIGRATED=1
  echo "    ems.liq: audio.py moved to :23460 (p25-recorder tap)"
fi
```

- [ ] **Step 4: Retire the rolling-window monitor captions**

In the keep-if-absent `transcribe.env` heredoc, change `TRANSCRIBE_ALWAYS=true` to `TRANSCRIBE_ALWAYS=false`. Right after its closing `fi`, add:

```bash
# Per-call transcription moved to p25-archive (2026-10-02); the rolling 8 s
# window captions of /ems.mp3 are retired. Rollback: set it back to true.
TRANSCRIBE_MIGRATED=""
if grep '^TRANSCRIBE_ALWAYS=true' /etc/scanner-compute/transcribe.env >/dev/null; then
  sed -i 's/^TRANSCRIBE_ALWAYS=true/TRANSCRIBE_ALWAYS=false/' /etc/scanner-compute/transcribe.env
  TRANSCRIBE_MIGRATED=1
fi
```

- [ ] **Step 5: Order ems-stream after the recorder**

In the `ems-stream.service` heredoc's `[Unit]` section, change:

```
After=op25-ems.service
Wants=op25-ems.service
```
to:
```
After=op25-ems.service p25-recorder.service
Wants=op25-ems.service p25-recorder.service
```

- [ ] **Step 6: Add the archive section**

Insert this block immediately before the line `systemctl daemon-reload` that precedes the `# Boot model (2026-07-11)` comment:

```bash
echo "==> P25 archive (recorder tap + continuous + archive/timeline + auto-return)"
# op25 -> p25-recorder (:23456/7, forwards to liquidsoap :23460/1 FIRST) ->
# per-call clips; p25-continuous segments /ems.mp3; p25-archive transcribes,
# prunes (7 d clips / 48 h continuous / 4 GB cap) and serves the timeline on
# 127.0.0.1:8083, proxied by scanner-api at ems.rg2.io/archive. All code is
# platform-owned (always rewritten). Spec:
# docs/superpowers/specs/2026-10-02-p25-archive-timeline-design.md
install -d -o scanner -g scanner -m 0750 /var/lib/p25-archive
install -d -o scanner -g scanner -m 0750 /var/lib/p25-archive/clips /var/lib/p25-archive/continuous /var/lib/p25-archive/incidents
cat > /opt/scanner-compute/p25_db.py <<'P25DBEOF'
${p25_db_py}
P25DBEOF
cat > /opt/scanner-compute/p25_recorder.py <<'P25RECEOF'
${p25_recorder_py}
P25RECEOF
cat > /opt/scanner-compute/p25_archive.py <<'P25ARCHEOF'
${p25_archive_py}
P25ARCHEOF
cat > /opt/scanner-compute/p25_archive.html <<'P25HTMLEOF'
${p25_archive_html}
P25HTMLEOF
chmod 0755 /opt/scanner-compute/p25_recorder.py /opt/scanner-compute/p25_archive.py
chown scanner:scanner /opt/scanner-compute/p25_db.py /opt/scanner-compute/p25_recorder.py \
  /opt/scanner-compute/p25_archive.py /opt/scanner-compute/p25_archive.html

if [ ! -f /etc/scanner-compute/p25-archive.env ]; then
  cat > /etc/scanner-compute/p25-archive.env <<'EOF'
# P25 archive tuning (keep-if-absent). Defaults live in p25_archive.py /
# p25_recorder.py; uncomment to override.
#P25ARCH_CLIP_DAYS=7
#P25ARCH_CONT_HOURS=48
#P25ARCH_MAX_BYTES=4e9
#P25REC_GAP_SEC=1.5
#P25REC_MIN_SEC=0.5
EOF
  chmod 0644 /etc/scanner-compute/p25-archive.env
fi

cat > /etc/systemd/system/p25-recorder.service <<'EOF'
[Unit]
Description=P25 archive recorder (op25 UDP audio tap -> per-call clips; forwards to liquidsoap)
After=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
EnvironmentFile=-/etc/scanner-compute/p25-archive.env
ExecStart=/usr/bin/python3 /opt/scanner-compute/p25_recorder.py
Restart=always
RestartSec=1s
TimeoutStopSec=10s

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/p25-continuous.service <<'EOF'
[Unit]
Description=P25 archive continuous recording (/ems.mp3 -> start-time-named segments)
After=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
Environment=TZ=UTC
ExecStart=/usr/bin/ffmpeg -hide_banner -loglevel warning -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 10 -i http://${icecast_host}:${icecast_port}/ems.mp3 -c copy -f segment -segment_time 3600 -segment_atclocktime 1 -reset_timestamps 1 -strftime 1 /var/lib/p25-archive/continuous/%%Y-%%m-%%d_%%H%%M%%S.mp3
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/p25-archive.service <<'EOF'
[Unit]
Description=P25 archive service (per-call Whisper transcripts, pruning, timeline API on 127.0.0.1:8083)
After=network-online.target

[Service]
Type=simple
User=scanner
Group=scanner
EnvironmentFile=/etc/scanner-compute/transcribe.env
EnvironmentFile=-/etc/scanner-compute/p25-archive.env
ExecStart=/usr/bin/python3 /opt/scanner-compute/p25_archive.py
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

cat > /opt/scanner-compute/r2-return.sh <<'R2RETURNEOF'
${r2_return_sh}
R2RETURNEOF
chmod +x /opt/scanner-compute/r2-return.sh

cat > /etc/systemd/system/r2-return.service <<'EOF'
[Unit]
Description=discone auto-return to P25 (30 min unless latched / held)

[Service]
Type=oneshot
ExecStart=/opt/scanner-compute/r2-return.sh
EOF

cat > /etc/systemd/system/r2-return.timer <<'EOF'
[Unit]
Description=Check the discone auto-return to P25 every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable p25-recorder.service p25-continuous.service p25-archive.service r2-return.timer >/dev/null 2>&1
if [ -n "$EMS_LIQ_MIGRATED" ]; then
  # audio.py still holds :23456 — stop it, let the recorder bind, restart it on :23460.
  systemctl stop ems-stream.service || true
  systemctl restart p25-recorder.service
  sleep 1
  systemctl start ems-stream.service || true
else
  systemctl restart p25-recorder.service
fi
systemctl restart p25-continuous.service p25-archive.service r2-return.timer
[ -n "$TRANSCRIBE_MIGRATED" ] && { systemctl restart scanner-transcribe.service || true; }
echo "    p25-recorder: $(systemctl is-active p25-recorder) · p25-continuous: $(systemctl is-active p25-continuous) · p25-archive: $(systemctl is-active p25-archive) · r2-return.timer: $(systemctl is-active r2-return.timer)"
```

- [ ] **Step 7: Update the boot-model comment**

Replace the comment line `# r2-mode.sh; the R2 rests on the last-used mode (no boot default, no auto-returns).` with:

```bash
# r2-mode.sh. Since 2026-10-02 P25 is the DEFAULT: r2-return.timer returns the
# discone to P25 at boot / when idle, and 30 min after any other mode unless
# that switch was latched (r2-latch.json). op25 units stay boot-disabled —
# r2-return starts them through r2-mode.sh (fresh source bounce first).
```

- [ ] **Step 8: Render the template and check it**

Run:
```bash
cd terraform && terraform -chdir=. validate 2>&1 | tail -3
cd modules/scanner-compute && grep -n 'R2MODEEOF\|P25DBEOF\|P25RECEOF\|P25ARCHEOF\|P25HTMLEOF\|R2RETURNEOF' provision-scanner.sh.tpl | wc -l
grep -c 'R2MODEEOF\|P25DBEOF\|P25RECEOF\|P25ARCHEOF\|P25HTMLEOF\|R2RETURNEOF' p25_db.py p25_recorder.py p25_archive.py p25_archive.html r2_mode.sh r2_return.sh
```
Expected:
- `Success! The configuration is valid.` If `validate` needs init, run it on thebeast in Task 10 instead and note that here.
- The heredoc grep prints `12` (6 openers and 6 closers).
- Every source file prints `0`, meaning no file contains its own heredoc delimiter.

Then render the script offline to check the bash syntax:

```bash
cd terraform/modules/scanner-compute && python3 - <<'EOF'
import re, pathlib, subprocess
tpl = pathlib.Path("provision-scanner.sh.tpl").read_text()
files = {"r2_mode_sh":"r2_mode.sh","r2_return_sh":"r2_return.sh","p25_db_py":"p25_db.py",
         "p25_recorder_py":"p25_recorder.py","p25_archive_py":"p25_archive.py","p25_archive_html":"p25_archive.html"}
for k, f in files.items():
    tpl = tpl.replace("${%s}" % k, pathlib.Path(f).read_text())
tpl = re.sub(r"%\{[^}]*\}", "", tpl).replace("$${", "${")
tpl = re.sub(r"\$\{[a-z_][a-z0-9_.]*\}", "X", tpl)
pathlib.Path("/tmp/claude-render.sh").write_text(tpl)
print(subprocess.run(["bash", "-n", "/tmp/claude-render.sh"], capture_output=True, text=True).stderr or "bash -n OK")
EOF
```
Expected: `bash -n OK`

- [ ] **Step 9: Commit**

```bash
git add terraform/modules/scanner-compute/main.tf terraform/modules/scanner-compute/provision-scanner.sh.tpl
git commit -m "scanner-compute: provision P25 archive units, recorder tap ports, r2-return timer

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 8: scanner repo — status `call` field, latch/hold, `/archive` proxy, switcher UI

**Files (repo `/home/rgardner/projects/scanner`, branch `feat/p25-archive-timeline` off `main`):**
- Modify: `v2/scanner_api.py`
- Test: `v2/tests/test_r2_latch.py`, `v2/tests/test_archive_proxy.py`, `v2/tests/test_status_call.py`

**Interfaces:**
- Consumes the files from Task 6: `r2-state.json`, `r2-latch.json`. It also consumes Task 4's routes on `http://127.0.0.1:8083`.
- Produces:
  - `GET /api/status` gains `"call": {"tgid","talkgroup","radio"} | null` (used by the Task 2 recorder).
  - `GET /api/r2/state` gains `latched`, `hold_until`, `returns_at`.
  - `POST /api/r2/mode` and `POST /api/monitor/tune` accept `latch` (bool) and `hold_until` (epoch).
  - `/archive*` and `/api/archive/*` are proxied for GET, POST and DELETE, with the write guard applied before forwarding.

- [ ] **Step 1: Create the branch**

```bash
cd /home/rgardner/projects/scanner && git checkout main && git pull --ff-only && git checkout -b feat/p25-archive-timeline
```

- [ ] **Step 2: Write the failing tests**

Create `v2/tests/test_status_call.py`:

```python
"""/api/status exposes the open call's tgid/talkgroup/radio for p25-recorder."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scanner_api as sa  # noqa: E402


class StatusCallTest(unittest.TestCase):
    def tearDown(self):
        sa.STATE.open_call = None
        sa.STATE.last_trunk = 0

    def test_open_call_exposed(self):
        sa.STATE.last_trunk = time.monotonic()
        sa.STATE.open_call = {"tgid": "4229", "talkgroup": "Jackson PD (Police)", "radio": "87198",
                              "ts": "x", "_private": 1}
        self.assertEqual(sa.status_payload()["call"],
                         {"tgid": "4229", "talkgroup": "Jackson PD (Police)", "radio": "87198"})

    def test_no_call_is_null(self):
        sa.STATE.last_trunk = time.monotonic()
        sa.STATE.open_call = None
        self.assertIsNone(sa.status_payload()["call"])

    def test_stale_op25_is_null(self):
        sa.STATE.last_trunk = 0
        self.assertIsNone(sa.status_payload()["call"])


if __name__ == "__main__":
    unittest.main()
```

Create `v2/tests/test_r2_latch.py`:

```python
"""Latch / hold_until plumbing for the discone auto-return (platform r2_return.sh)."""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scanner_api as sa  # noqa: E402


class LatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._dir, self._env = sa.R2_STATE_DIR, sa.MONITOR_ENV
        sa.R2_STATE_DIR = self.tmp.name
        sa.MONITOR_ENV = os.path.join(self.tmp.name, "monitor.env")
        self._popen, self._active = sa.subprocess.Popen, sa._unit_active
        self.calls = []
        sa.subprocess.Popen = lambda args, **kw: self.calls.append(args)
        self.active = "monitor.service"
        sa._unit_active = lambda u: u == self.active

    def tearDown(self):
        sa.R2_STATE_DIR, sa.MONITOR_ENV = self._dir, self._env
        sa.subprocess.Popen, sa._unit_active = self._popen, self._active
        self.tmp.cleanup()

    def latch(self):
        p = os.path.join(self.tmp.name, "r2-latch.json")
        return json.load(open(p)) if os.path.exists(p) else None

    def state(self, mode, ago):
        with open(os.path.join(self.tmp.name, "r2-state.json"), "w") as f:
            json.dump({"mode": mode, "since": time.time() - ago}, f)

    def test_latched_switch_writes_latch(self):
        ok, _ = sa.r2_set_mode("vdl2", latch=True)
        self.assertTrue(ok)
        self.assertEqual(self.latch(), {"mode": "vdl2", "latched": True, "hold_until": 0.0})
        self.assertEqual(self.calls[-1][-1], "vdl2")

    def test_unlatched_switch_removes_latch(self):
        sa.r2_set_mode("vdl2", latch=True)
        sa.r2_set_mode("acars")
        self.assertIsNone(self.latch())

    def test_p25_clears_latch(self):
        sa.r2_set_mode("acars", latch=True)
        sa.r2_set_mode("p25", latch=True)
        self.assertIsNone(self.latch())

    def test_atc_hold_until_via_monitor_tune(self):
        ok, _ = sa.monitor_tune(125_525_000, "am", 0, latch=False, hold_until=1234.0)
        self.assertTrue(ok)
        self.assertEqual(self.latch(), {"mode": "atc", "latched": False, "hold_until": 1234.0})

    def test_state_reports_return_countdown(self):
        self.state("atc", 600)
        st = sa.r2_state()
        self.assertEqual((st["mode"], st["latched"]), ("atc", False))
        self.assertAlmostEqual(st["returns_at"], time.time() + sa.R2_RETURN_AFTER_SEC - 600, delta=5)

    def test_state_latched_has_no_countdown(self):
        self.state("atc", 600)
        sa.r2_set_mode("atc", 125_525_000, latch=True)
        st = sa.r2_state()
        self.assertTrue(st["latched"])
        self.assertIsNone(st["returns_at"])

    def test_stale_latch_for_other_mode_ignored(self):
        with open(os.path.join(self.tmp.name, "r2-latch.json"), "w") as f:
            json.dump({"mode": "vdl2", "latched": True, "hold_until": 0}, f)
        self.state("atc", 60)
        self.assertFalse(sa.r2_state()["latched"])

    def test_hold_extends_countdown(self):
        self.state("atc", 600)
        hold = time.time() + 7200
        with open(os.path.join(self.tmp.name, "r2-latch.json"), "w") as f:
            json.dump({"mode": "atc", "latched": False, "hold_until": hold}, f)
        self.assertAlmostEqual(sa.r2_state()["returns_at"], hold, delta=1)

    def test_p25_and_idle_have_no_countdown(self):
        self.active = "op25-ems.service"
        self.assertIsNone(sa.r2_state()["returns_at"])
        self.active = ""
        self.assertEqual(sa.r2_state()["mode"], "idle")
        self.assertIsNone(sa.r2_state()["returns_at"])


if __name__ == "__main__":
    unittest.main()
```

Create `v2/tests/test_archive_proxy.py`:

```python
"""scanner-api reverse-proxies /archive + /api/archive/* to p25-archive, with the
off-LAN write guard applied BEFORE anything is forwarded."""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scanner_api as sa  # noqa: E402

SEEN = []


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        SEEN.append((self.command, self.path, self.headers.get("Range"), body))
        if self.path.startswith("/api/archive/clip/"):
            self.send_response(206)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Range", "bytes 0-3/10")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"abcd")
            return
        data = json.dumps({"ok": True, "path": self.path}).encode()
        self.send_response(201 if self.command == "POST" else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = _reply


class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls._url = sa.ARCHIVE_URL
        sa.ARCHIVE_URL = f"http://127.0.0.1:{cls.up.server_address[1]}"
        cls.api = ThreadingHTTPServer(("127.0.0.1", 0), sa.Handler)
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.api.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        sa.ARCHIVE_URL = cls._url
        cls.api.shutdown(); cls.up.shutdown()

    def setUp(self):
        SEEN.clear()

    def req(self, method, path, headers=None, body=None):
        r = urllib.request.Request(self.base + path, method=method, headers=headers or {},
                                   data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_get_with_range_passthrough(self):
        code, h, body = self.req("GET", "/api/archive/clip/7", {"Range": "bytes=0-3"})
        self.assertEqual((code, body, h["Content-Range"], h["Accept-Ranges"]),
                         (206, b"abcd", "bytes 0-3/10", "bytes"))
        self.assertEqual(SEEN[0][:3], ("GET", "/api/archive/clip/7", "bytes=0-3"))

    def test_page_and_query_string(self):
        code, _, body = self.req("GET", "/archive?t=1&span=3600")
        self.assertEqual(code, 200)
        self.assertEqual(SEEN[0][1], "/archive?t=1&span=3600")

    def test_offlan_non_admin_post_blocked_before_forwarding(self):
        code, _, _ = self.req("POST", "/api/archive/incidents",
                              {"X-Real-IP": "203.0.113.9", "X-authentik-groups": "family",
                               "Content-Type": "application/json"}, {"name": "x"})
        self.assertEqual(code, 403)
        self.assertEqual(SEEN, [])

    def test_offlan_non_admin_delete_blocked(self):
        code, _, _ = self.req("DELETE", "/api/archive/incidents/1",
                              {"X-Real-IP": "203.0.113.9", "X-authentik-groups": "family"})
        self.assertEqual(code, 403)
        self.assertEqual(SEEN, [])

    def test_lan_post_and_delete_forwarded_with_body(self):
        code, _, _ = self.req("POST", "/api/archive/incidents",
                              {"Content-Type": "application/json"}, {"name": "Crash"})
        self.assertEqual(code, 201)
        self.assertEqual(json.loads(SEEN[0][3]), {"name": "Crash"})
        code, _, _ = self.req("DELETE", "/api/archive/incidents/1",
                              {"X-Real-IP": "203.0.113.9", "X-authentik-groups": "homelab-admin"})
        self.assertEqual((code, SEEN[1][0]), (200, "DELETE"))

    def test_upstream_down_is_502(self):
        saved = sa.ARCHIVE_URL
        sa.ARCHIVE_URL = "http://127.0.0.1:1"
        try:
            self.assertEqual(self.req("GET", "/api/archive/calls")[0], 502)
        finally:
            sa.ARCHIVE_URL = saved

    def test_non_archive_paths_untouched(self):
        self.assertEqual(self.req("GET", "/api/nope")[0], 404)
        self.assertEqual(SEEN, [])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cd /home/rgardner/projects/scanner/v2 && python3 -m unittest discover -s tests -v 2>&1 | tail -5`
Expected: FAIL/ERROR. Missing pieces include `KeyError: 'call'`, `AttributeError: ... 'R2_STATE_DIR'` and `... 'ARCHIVE_URL'`.

- [ ] **Step 4: Implement the status `call` field**

In `v2/scanner_api.py`, `status_payload()`:
- Change the not-fresh return to `{"current": None, "call": None, "sdr_owner": "op25", "upcoming_passes": []}`.
- Change the final return to:

```python
        call = ({k: STATE.open_call.get(k) for k in ("tgid", "talkgroup", "radio")}
                if STATE.open_call else None)
        return {"current": {"name": "ems_scanner", "detail": detail}, "call": call,
                "sdr_owner": "op25", "upcoming_passes": []}
```

Also update the module docstring line `GET  /api/status ...` to mention `"call": {tgid,talkgroup,radio}|null`.

- [ ] **Step 5: Implement latch, hold and the countdown**

Replace the comment above `R2_UNITS` ("…the R2 rests on the last-used mode and never auto-returns.") with "…P25 is the default: platform r2-return.timer returns the discone to P25 30 min after any other mode unless the switch was latched (r2-latch.json, written here before r2-mode.sh runs)." Then, after `R2_UNITS`, add:

```python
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
```

Replace `r2_state()` with:

```python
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
```

Change `r2_set_mode`'s signature to `def r2_set_mode(mode, freq=None, audio_mode="am", squelch=0.0, latch=False, hold_until=0):`. Make these edits inside it:
- In the `if mode in ("p25", "acars", "vdl2"):` branch, before `subprocess.Popen(...)`, add:
  ```python
          try:
              _write_latch(mode, latch, hold_until)
          except OSError as e:
              return False, f"latch write failed: {e}"
  ```
- In the `atc` branch, after the `monitor.env` write and before `subprocess.Popen(...)`, add the same `try/_write_latch("atc", latch, hold_until)/except` block.

Change `monitor_tune`'s signature to `def monitor_tune(freq, mode, squelch, latch=False, hold_until=0):` and its last line to `return r2_set_mode("atc", freq, mode, squelch, latch, hold_until)`.

In `do_POST`:
- `/api/monitor/tune`: change the call to `monitor_tune(freq, str(d.get("mode", "nfm")), float(d.get("squelch", 0) or 0), bool(d.get("latch")), float(d.get("hold_until") or 0))`.
- `/api/r2/mode`: change the call to `r2_set_mode(mode, freq, str(d.get("audio_mode", "am")), float(d.get("squelch", 0) or 0), bool(d.get("latch")), float(d.get("hold_until") or 0))`.

Update the `/api` endpoint list string to `"/api/r2/mode (POST {mode:p25|atc|acars|vdl2, latch?, hold_until?})"` and add `"/archive"`.

- [ ] **Step 6: Implement the archive proxy**

Add `import http.client` to the imports. Near `EVENTS_PATH`, add:

```python
ARCHIVE_URL = os.environ.get("ARCHIVE_URL", "http://127.0.0.1:8083")


def _is_archive_path(path):
    return path == "/archive" or path.startswith("/archive/") or path.startswith("/api/archive/")
```

Add these methods to `Handler`:

```python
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
                      "Cache-Control"):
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
        if is_forbidden_write("DELETE", self.headers):
            return self._send(403, {"ok": False, "error": "admin required"})
        if _is_archive_path(urlparse(self.path).path):
            return self._proxy_archive("DELETE")
        self._send(404, {"error": "not found"})
```

In `do_GET`, right after the `/api/whoami` check, add:

```python
        if _is_archive_path(url.path):
            return self._proxy_archive("GET")
```

In `do_POST`, right after the guard block and before `url = urlparse(self.path)`, insert this. The body is read raw here, so the existing decode below only runs for non-archive paths:

```python
        if _is_archive_path(urlparse(self.path).path):
            length = int(self.headers.get("Content-Length") or 0)
            return self._proxy_archive("POST", self.rfile.read(length) if length else b"")
```

- [ ] **Step 7: Implement the switcher UI (inside `CAPTIONS_HTML`)**

1. Header nav: change `<a href="https://p25.rg2.io/">archive</a>` to `<a href="/archive">archive</a>`.
2. CSS: add these two rules before `</style>`:
   ```css
   .latch{display:flex;gap:.4rem;align-items:center;font-size:.75rem;color:var(--text-dim);margin:.45rem 0 0}
   .r2note{font-size:.75rem;color:var(--amber);min-height:1em;margin-top:.2rem}
   ```
3. Markup: immediately after the closing `</div>` of `<div class="modebar">`, add:
   ```html
   <label class="latch"><input type="checkbox" id="latch"> &#128274; latch &mdash; stay on the mode I pick (no auto-return to P25)</label>
   <div class="r2note" id="r2note"></div>
   ```
4. P25 transcript bar: in `<span><a href="/transcript" ...>full log &#8599;</a>`, insert `<a href="/archive">archive &amp; timeline</a> &nbsp; ` before `<a href="/transcript"`.
5. In `clickMode`, change the body to `JSON.stringify({mode:m,latch:m!=='p25'&&$('latch').checked})`.
6. In the tune fetch (`fetch('/api/monitor/tune',...)`), change the body to `JSON.stringify({freq:freq,mode:mode,squelch:sq,latch:$('latch').checked})`.
7. At the end of `applyR2(d)` (before its closing `}`), add:
   ```js
    var n=$('r2note');if(n){if(d.latched)n.textContent=activeMode.toUpperCase()+' · 🔒 latched';
     else if(d.returns_at){var mins=Math.max(0,Math.round((d.returns_at*1000-Date.now())/60000));n.textContent=activeMode.toUpperCase()+' · back to P25 in '+mins+' min'}
     else n.textContent=''}
   ```

- [ ] **Step 8: Run all scanner tests**

Run: `cd /home/rgardner/projects/scanner/v2 && python3 -m unittest discover -s tests -v 2>&1 | tail -4`
Expected: all OK (authz + status_call 3 + r2_latch 9 + archive_proxy 7)

- [ ] **Step 9: Commit**

```bash
cd /home/rgardner/projects/scanner
git add v2/scanner_api.py v2/tests/test_status_call.py v2/tests/test_r2_latch.py v2/tests/test_archive_proxy.py
git commit -m "scanner-api: P25 default + latch, /archive proxy, status call tag

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 9: radio repo — atc-rec holds the discone and returns it to P25

**Files (repo `/home/rgardner/projects/radio`, branch `feat/p25-archive-timeline` off `main`):**
- Modify: `files/opt/sdr-tuner/atc-rec-tick.py` (`r2()` and the START/else branches of `main()`)
- Test: `tests/test_atc_rec_hold.py`

**Interfaces:**
- Consumes Task 8's `POST /api/r2/mode` `hold_until`, sent through `.84 /api/scanner/r2/mode`, which passes the JSON through unchanged.

- [ ] **Step 1: Create the branch**

```bash
cd /home/rgardner/projects/radio && git checkout main && git pull --ff-only && git checkout -b feat/p25-archive-timeline
```

- [ ] **Step 2: Write the failing test**

Create `tests/test_atc_rec_hold.py`:

```python
"""atc-rec holds the discone on ATC for the recording window (hold_until) and
returns it to P25 — the discone default — afterwards (platform 2026-10-02)."""
import importlib.util
import json
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "files" / "opt" / "sdr-tuner" / "atc-rec-tick.py"


def load():
    spec = importlib.util.spec_from_file_location("atc_rec_tick", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class AtcRecHoldTest(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.bodies = []

        class R:
            def read(_self):
                return b"{}"

        def fake_urlopen(req, timeout=None):
            self.bodies.append(json.loads(req.data))
            return R()
        self.patch = mock.patch.object(self.m.urllib.request, "urlopen", fake_urlopen)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_r2_atc_sends_hold_until(self):
        self.m.r2("atc", 125.525, hold_until=1759400000)
        self.assertEqual(self.bodies[-1], {"mode": "atc", "freq": "125.525M", "audio_mode": "am",
                                           "hold_until": 1759400000})

    def test_r2_without_hold_omits_it(self):
        self.m.r2("p25")
        self.assertEqual(self.bodies[-1], {"mode": "p25"})

    def test_source_returns_to_p25_not_noaa(self):
        src = SRC.read_text()
        self.assertNotIn('r2("noaa")', src)
        self.assertIn('r2("p25")', src)
        self.assertIn('hold_until=want["end"]', src)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run it to verify it fails**

Run: `cd /home/rgardner/projects/radio && python3 -m unittest tests.test_atc_rec_hold -v`
Expected: FAIL (`r2() got an unexpected keyword argument 'hold_until'`, and `r2("noaa")` is still present)

- [ ] **Step 4: Implement**

In `files/opt/sdr-tuner/atc-rec-tick.py`:

Replace `def r2(mode, freq=None):` and its body-building lines with:

```python
def r2(mode, freq=None, hold_until=None):
    """Drive the R2-mode coordinator through the radio app's scanner gateway.
    hold_until (epoch) keeps the discone's 30-min auto-return to P25 away until
    the recording window ends."""
    body = {"mode": mode}
    if freq:
        body.update({"freq": f"{freq}M", "audio_mode": "am"})
    if hold_until:
        body["hold_until"] = hold_until
```

The `try: … urlopen …` part stays unchanged.

In `main()`, change `r2("atc", want["freq"])              # preempt the R2 onto ATC` to:

```python
            r2("atc", want["freq"], hold_until=want["end"])   # preempt + hold for the window
```

And change:

```python
        if state.get("tuned"):
            r2("noaa")                           # back to the 24/7 default
```
to:
```python
        if state.get("tuned"):
            r2("p25")                            # back to the discone default (P25)
```

- [ ] **Step 5: Run the radio tests**

Run: `cd /home/rgardner/projects/radio && python3 -m unittest discover -s tests -v 2>&1 | tail -3`
Expected: all OK

- [ ] **Step 6: Commit**

```bash
git add files/opt/sdr-tuner/atc-rec-tick.py tests/test_atc_rec_hold.py
git commit -m "atc-rec: hold the discone for the window, return to P25 (discone default)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 10: Deploy + live acceptance on .83 / .84

**Files:** none new. If live verification forces a fix, fix it in the owning task's file with a test, and commit it.

This task is run by the controller session, not a subagent: it touches production. Use the jump-host form for every .83 command:
`J='ssh deploy@192.168.6.163'; R83="ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83"`, then `$J "$R83 '<cmd>'"`.

- [ ] **Step 1: Confirm op25's audio target and record a baseline**

Run:
```bash
$J "$R83 'ss -ulpn | grep -E \":2345[67]|:2346[01]\"; grep -n \"\\-w\\|udp\" /opt/scanner-compute/run-op25.sh | head; cp -n /opt/scanner-compute/r2-mode.sh /opt/scanner-compute/r2-mode.sh.pre-archive; cp -n /opt/scanner-compute/ems.liq /opt/scanner-compute/ems.liq.pre-archive; cp -n /etc/scanner-compute/transcribe.env /etc/scanner-compute/transcribe.env.pre-archive; systemctl is-active op25-ems ems-stream'"
```
Expected: audio.py is on 23456/23457, op25 sends to 127.0.0.1 (the default for `-w`), and the backups are created. If op25 targets a non-loopback host, change `bind_udp` in `p25_recorder.py` to bind `0.0.0.0` (with a test), then re-run Task 2 Step 4.

- [ ] **Step 2: Deploy the scanner-api first** (backward compatible: latch fields are optional, and the proxy returns 502 until the archive is up)

Run: `cd /home/rgardner/projects/scanner && ./v2/deploy.sh`
Then: `$J "$R83 'curl -s localhost:8081/api/status; echo; curl -s localhost:8081/api/r2/state'"`
Expected: status has a `"call"` key and r2/state has a `"returns_at"` key.

- [ ] **Step 3: Re-provision scanner-compute from thebeast**

Run:
```bash
cd /home/rgardner/projects/platform && rsync -az terraform tools docs deploy@192.168.6.163:/home/deploy/platform/
ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform validate && terraform taint module.scanner_compute.null_resource.provision && terraform apply -auto-approve -target=module.scanner_compute 2>&1 | tail -40'
```
Expected: apply completes and the provision log shows `p25-recorder: active · p25-continuous: active · p25-archive: active · r2-return.timer: active` and `ems.liq: audio.py moved to :23460`. Never use `rsync --delete`: tfstate lives only on thebeast.

- [ ] **Step 4: Verify the live audio path survived the port move**

Run:
```bash
$J "$R83 'ss -ulpn | grep -E \":2345[67]|:2346[01]\"; systemctl is-active ems-stream p25-recorder; journalctl -u p25-recorder -n 5 --no-pager'"
curl -s -m 20 -o /tmp/claude-ems.mp3 https://icecast.rg2.io/ems.mp3; ls -la /tmp/claude-ems.mp3
```
Expected:
- p25_recorder (python3) owns 23456/23457, and audio.py owns 23460/23461.
- The 20 s pull is about 80 KB.
- Listen to `icecast.rg2.io/ems.mp3` during traffic. If you can't confirm audio by ear, stop the recorder and roll back (Step 10).

- [ ] **Step 5: Verify clips and transcripts accumulate (wait about 10 min)**

Run:
```bash
$J "$R83 'ls -la /var/lib/p25-archive/clips/*/ | tail -5; sqlite3 /var/lib/p25-archive/archive.db \"select datetime(start_ts,\\\"unixepoch\\\"),round(duration,1),tgid,talkgroup,substr(transcript,1,60) from calls order by start_ts desc limit 10\" 2>/dev/null || python3 -c \"import sqlite3;c=sqlite3.connect(\\\"/var/lib/p25-archive/archive.db\\\");[print(r) for r in c.execute(\\\"select start_ts,duration,tgid,talkgroup,transcript from calls order by start_ts desc limit 10\\\")]\"; ls -la /var/lib/p25-archive/continuous/'"
```
Expected:
- Rows with plausible durations (1–20 s).
- Most rows tagged with talkgroups that match op25's console.
- Transcripts filling in (if gti-ai is up).
- A continuous segment file growing.

If **more than about 20 %** of calls are untagged, note it as a follow-up. The tag poll can be tightened later.

- [ ] **Step 6: Exercise the recorder-crash path**

Run: `$J "$R83 'systemctl kill -s KILL p25-recorder; sleep 3; systemctl is-active p25-recorder; journalctl -u p25-recorder -n 3 --no-pager'"`
Expected: active again within about 2 s. Any salvaged `.part` is logged. Continuous keeps growing, which you can confirm from its file size before and after.

- [ ] **Step 7: Exercise auto-return and latch** (with a 2-min return so it runs quickly)

Run:
```bash
$J "$R83 'mkdir -p /etc/systemd/system/r2-return.service.d && printf \"[Service]\nEnvironment=R2_RETURN_AFTER_SEC=120\n\" > /etc/systemd/system/r2-return.service.d/test.conf && systemctl daemon-reload'"
curl -s -X POST -H 'Content-Type: application/json' -d '{"mode":"acars"}' http://192.168.6.83:8081/api/r2/mode
```
Wait about 4–5 minutes (cooldown plus 120 s plus a timer tick). Then run `curl -s http://192.168.6.83:8081/api/r2/state`.
Expected: `"mode": "p25"`.

Then latch:
```bash
curl -s -X POST -H 'Content-Type: application/json' -d '{"mode":"acars","latch":true}' http://192.168.6.83:8081/api/r2/mode
```
Wait about 5 minutes, then check `/api/r2/state`.
Expected: `"mode": "acars", "latched": true`. Then switch back with `{"mode":"p25"}`. Remove the test drop-in: `$J "$R83 'rm /etc/systemd/system/r2-return.service.d/test.conf && systemctl daemon-reload'"`.

- [ ] **Step 8: Deploy atc-rec on .84 (single file only)**

`.84` runs the unmerged `stream-health-debug` tree, so do **not** run `deploy.sh --rack`. Find where the file lives and copy only it:
```bash
R84="ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.84"
$J "$R84 'ls -la /opt/sdr-tuner/atc-rec-tick.py && cp -n /opt/sdr-tuner/atc-rec-tick.py /opt/sdr-tuner/atc-rec-tick.py.pre-archive'"
$J "$R84 'cat > /opt/sdr-tuner/atc-rec-tick.py'" < /home/rgardner/projects/radio/files/opt/sdr-tuner/atc-rec-tick.py
$J "$R84 'python3 -m py_compile /opt/sdr-tuner/atc-rec-tick.py && echo ok'"
```
Expected: `ok`. If the live path differs, use that path.

- [ ] **Step 9: Timeline UI acceptance through the real hostname**

Use the Playwright MCP to open `https://ems.rg2.io/archive` (on the LAN, trusted) and check each of the following:

1. Lanes show today's real talkgroups, and the coverage strip shows the ACARS test bands from Step 7 in amber.
2. Clicking a block plays real audio, and the transcript row highlights.
3. Searching a word seen in a fresh transcript finds it.
4. Shift-dragging 5 minutes and choosing Keep creates an incident. Force a prune pass with `$J "$R83 'cd /opt/scanner-compute && sudo -u scanner python3 -c \"import p25_archive as a,p25_db,time;print(a.prune(p25_db.connect(),a.BASE,time.time()))\"'"`. The incident must still open at `/archive/incidents/<id>`.
5. Continuous mode plays from a clicked time.
6. The `ems.rg2.io` main page shows the latch checkbox and the "back to P25 in N min" note when on another mode, and its "archive" links open `/archive`.

- [ ] **Step 10: Rollback recipe (only if Step 4 or Step 5 fails badly)**

```bash
$J "$R83 'systemctl mask --now p25-recorder; systemctl disable --now p25-continuous p25-archive r2-return.timer; cp /opt/scanner-compute/ems.liq.pre-archive /opt/scanner-compute/ems.liq; cp /etc/scanner-compute/transcribe.env.pre-archive /etc/scanner-compute/transcribe.env; systemctl restart ems-stream scanner-transcribe'"
```

`mask`, not `disable`: `ems-stream` has `Wants=p25-recorder`, so restarting it would
pull a merely-disabled recorder straight back up to race `audio.py` for :23456. To roll
forward again: `systemctl unmask p25-recorder`, then re-provision (which migrates
`ems.liq` to `-u 23460` and starts the recorder).

---

### Task 11: Docs, memory, PRs

**Files:**
- Modify: `CLAUDE.md` (platform) — add a top "Current state" bullet; update the `ems.rg2.io` NPM-map entry and the "rests on the last-used mode" phrases.
- Modify: `docs/session_notes.md`
- Modify: memory `discone-nwr-tonight.md` (R2-mode coordinator) and `MEMORY.md` pointer line.

- [ ] **Step 1: Update CLAUDE.md**

Add as the first bullet under "Current state":

```markdown
- **2026-10-02: P25 archive + timeline LIVE + P25 = discone default** (spec/plan
  `docs/superpowers/{specs,plans}/2026-10-02-p25-archive-timeline*`). `p25-recorder`
  taps op25's UDP audio (owns :23456/7, forwards FIRST to liquidsoap/audio.py now on
  **:23460/1**) → per-call clips tagged from scanner-api `/api/status.call`;
  `p25-continuous` segments `/ems.mp3` (start-time names); `p25-archive` (127.0.0.1:8083)
  transcribes per call via gti-ai (replaces the 8 s window captions —
  `TRANSCRIBE_ALWAYS=false`), prunes (7 d clips / 48 h continuous / 4 GB cap; incidents
  kept forever as copies) and serves **`ems.rg2.io/archive`** (talkgroup-lane canvas
  timeline, coverage strip with discone-mode bands, FTS search, Keep-as-incident) via
  scanner-api's proxy + write guard. **Auto-return:** `r2-return.timer` puts the discone
  back on P25 at boot/idle and 30 min after any other mode unless latched (checkbox on
  ems.rg2.io → `r2-latch.json`); atc-rec sends `hold_until`. `r2-mode.sh` is now
  platform-owned (always rewritten; state/history/flock). Data `/var/lib/p25-archive`.
```

Replace every remaining "rests on the last-used mode (no auto-returns)" / "no auto-return" statement about the discone in CLAUDE.md with "returns to P25 after 30 min unless latched (2026-10-02)". Find them with `grep -n "last-used\|auto-return" CLAUDE.md`.

- [ ] **Step 2: session_notes + memory**

- Append a dated 2026-10-02 entry to `docs/session_notes.md` with what shipped, the live verification results from Task 10 (tag rate, transcript backlog, the recovery times observed), and any follow-ups.
- Update the memory file `/home/rgardner/.claude/projects/-home-rgardner-projects-platform/memory/discone-nwr-tonight.md`: the discone defaults to P25 with a 30-min auto-return and latch, and the audio ports moved to 23460/1.
- Update its `MEMORY.md` index line to match.

- [ ] **Step 3: Commit and open PRs**

```bash
cd /home/rgardner/projects/platform && git add CLAUDE.md docs/session_notes.md && git commit -m "docs: P25 archive + P25-default discone

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
git push -u origin feat/p25-archive-timeline
gh pr create --title "P25 archive + timeline; P25 as discone default" --body "$(cat <<'EOF'
Implements docs/superpowers/specs/2026-10-02-p25-archive-timeline-design.md.

- p25-recorder: op25 UDP tap -> per-call talkgroup-tagged clips (forwards to liquidsoap first; audio.py moved to :23460/1)
- p25-continuous: 48 h /ems.mp3 safety recording
- p25-archive: per-call Whisper transcripts, pruning (7 d / 48 h / 4 GB), timeline API + page at ems.rg2.io/archive, keep-as-incident
- r2-return.timer + platform-owned r2-mode.sh: P25 default, 30-min auto-return, latch
- Companion PRs: scanner (status call tag, latch, /archive proxy), radio (atc-rec hold_until)

Live-verified on .83: see docs/session_notes.md 2026-10-02.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
EOF
)"
cd /home/rgardner/projects/scanner && git push -u origin feat/p25-archive-timeline && gh pr create --title "scanner-api: P25 default + latch, /archive proxy, status call tag" --body "Companion to platform feat/p25-archive-timeline.

🤖 Generated with [Claude Code](https://claude.com/claude-code)"
cd /home/rgardner/projects/radio && git push -u origin feat/p25-archive-timeline && gh pr create --title "atc-rec: hold discone for window, return to P25" --body "Companion to platform feat/p25-archive-timeline.

🤖 Generated with [Claude Code](https://claude.com/claude-code)"
```

Do not merge. The user reviews and asks for the merge.
