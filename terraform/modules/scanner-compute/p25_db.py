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
CREATE INDEX IF NOT EXISTS calls_tgid_start ON calls(tgid, start_ts DESC);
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
        conn.execute("PRAGMA synchronous=NORMAL")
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


def calls_after(conn, after_id, since_ts, limit=200):
    """Calls with id > after_id that started at/after since_ts, in id (= close) order."""
    return _rows(conn.execute(
        f"SELECT {_cols()} FROM calls WHERE id > ? AND start_ts >= ? ORDER BY id LIMIT ?",
        (after_id, since_ts, limit)))


def max_call_id(conn):
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM calls").fetchone()[0]


def tg_recent(conn, since_ts, day_ts):
    """tgid -> {last_heard, calls_24h} over tagged calls since since_ts."""
    cur = conn.execute(
        "SELECT tgid, MAX(start_ts), SUM(start_ts >= ?) FROM calls"
        " WHERE start_ts >= ? AND tgid IS NOT NULL GROUP BY tgid", (day_ts, since_ts))
    return {r[0]: {"last_heard": r[1], "calls_24h": int(r[2] or 0)} for r in cur}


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
