"""Talkgroup / radio-ID activity counters, aggregated from archive.db calls.
platform-managed — terraform re-apply rewrites it.

Walks calls forward from a watermark (tg_meta.agg_last_call_id) so counters
outlive the 7-day clip prune and never double-count; the recorder is never
involved. Encrypted calls produce no audio (so no calls row): they're counted
from scanner-api's call-events.jsonl ("encrypted": true, epoch "t").
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import moswin_inference  # noqa: E402
import tg_store  # noqa: E402

_ACT = ("INSERT INTO talkgroup_activity(tgid,hits,first_heard,last_heard,total_seconds)"
        " VALUES(?,1,?,?,?) ON CONFLICT(tgid) DO UPDATE SET hits=hits+1,"
        " first_heard=MIN(COALESCE(first_heard,excluded.first_heard),excluded.first_heard),"
        " last_heard=MAX(COALESCE(last_heard,0),excluded.last_heard),"
        " total_seconds=total_seconds+excluded.total_seconds")
_RID = ("INSERT INTO radio_ids(rid,first_heard,last_heard,hit_count,inferred_agency)"
        " VALUES(?,?,?,1,?) ON CONFLICT(rid) DO UPDATE SET hit_count=hit_count+1,"
        " first_heard=MIN(COALESCE(first_heard,excluded.first_heard),excluded.first_heard),"
        " last_heard=MAX(COALESCE(last_heard,0),excluded.last_heard),"
        " inferred_agency=excluded.inferred_agency")
_LINK = ("INSERT INTO tg_rid_links(tgid,rid,count,last_seen) VALUES(?,?,1,?)"
         " ON CONFLICT(tgid,rid) DO UPDATE SET count=count+1,"
         " last_seen=MAX(COALESCE(last_seen,0),excluded.last_seen)")
_ENC = ("INSERT INTO talkgroup_activity(tgid,hits,first_heard,last_heard,encrypted_count)"
        " VALUES(?,0,?,?,1) ON CONFLICT(tgid) DO UPDATE SET encrypted_count=encrypted_count+1,"
        " last_heard=MAX(COALESCE(last_heard,0),excluded.last_heard)")


def _rid(v):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def aggregate(conn, batch=5000):
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Read watermarks inside transaction for consistent snapshot
        last = int(tg_store.get_meta(conn, "agg_last_call_id", "0"))
        last_start_str = tg_store.get_meta(conn, "agg_last_call_start", None)

        # Check if watermark row still exists with same timestamp (not reused)
        where_clause = "WHERE id>?"
        where_args = [last]
        if last > 0 and last_start_str is not None:
            last_start = float(last_start_str)
            wm_row = conn.execute("SELECT start_ts FROM calls WHERE id=?", (last,)).fetchone()
            if wm_row is None or wm_row["start_ts"] != last_start:
                # Watermark row is gone or reused → use fallback to catch both old-but-newer and new rows
                where_clause = "WHERE id>? OR (id<=? AND start_ts>?)"
                where_args = [last, last, last_start]

        rows = conn.execute(f"SELECT id, start_ts, end_ts, duration, tgid, radio FROM calls"
                            f" {where_clause} ORDER BY id LIMIT ?", where_args + [batch]).fetchall()
        if not rows:
            conn.execute("COMMIT")
            return {"calls": 0, "new_tgids": []}

        new = []
        for r in rows:
            t = r["tgid"]
            if t is not None:
                t = int(t)
                if conn.execute("SELECT 1 FROM talkgroup_activity WHERE tgid=?",
                                (t,)).fetchone() is None and t not in new:
                    new.append(t)
                conn.execute(_ACT, (t, r["start_ts"], r["start_ts"], r["duration"] or 0))
            rid = _rid(r["radio"])
            if rid:
                conn.execute(_RID, (rid, r["start_ts"], r["start_ts"],
                                    moswin_inference.county_for_rid(rid)))
                if t is not None:
                    conn.execute(_LINK, (t, rid, r["start_ts"]))
        tg_store.set_meta(conn, "agg_last_call_id", rows[-1]["id"])
        tg_store.set_meta(conn, "agg_last_call_start", rows[-1]["start_ts"])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"calls": len(rows), "new_tgids": new}


def ingest_encrypted(conn, path):
    try:
        st = os.stat(path)
    except OSError:
        return 0
    ino = str(st.st_ino)

    conn.execute("BEGIN IMMEDIATE")
    try:
        # Read watermarks inside transaction for consistent snapshot
        off = int(tg_store.get_meta(conn, "enc_offset", "0"))
        if tg_store.get_meta(conn, "enc_inode") != ino or off > st.st_size:
            off = 0

        # Read file inside transaction
        with open(path, "rb") as f:
            f.seek(off)
            data = f.read()
        end = data.rfind(b"\n")
        if end < 0:
            conn.execute("COMMIT")
            return 0

        n = 0
        for line in data[:end].splitlines():
            try:
                ev = json.loads(line)
                tgid, t = int(ev["tgid"]), float(ev["t"])
            except (ValueError, KeyError, TypeError):
                continue
            if not ev.get("encrypted"):
                continue
            conn.execute(_ENC, (tgid, t, t))
            n += 1
        tg_store.set_meta(conn, "enc_offset", off + end + 1)
        tg_store.set_meta(conn, "enc_inode", ino)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return n
