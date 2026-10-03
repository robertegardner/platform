"""tg_activity: calls -> counters, idempotent + prune-safe; encrypted events."""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_db  # noqa: E402
import tg_activity as ta  # noqa: E402
import tg_overrides as to  # noqa: E402
import tg_store as ts  # noqa: E402

NOW = 1_759_400_000.0


class AggTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "a.db")
        self.conn = p25_db.connect(self.db)
        ts.init(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def add(self, start, tgid, radio, dur=2.0):
        return p25_db.insert_call(self.conn, start, start + dur, dur, tgid, f"TG {tgid}",
                                  radio, f"/x/{start}.mp3")

    def act(self, tgid):
        return dict(self.conn.execute("SELECT * FROM talkgroup_activity WHERE tgid=?",
                                      (tgid,)).fetchone())

    def test_counts(self):
        self.add(NOW, 4241, "88124"); self.add(NOW + 10, 4241, "88124", 3.0)
        self.add(NOW + 20, 4241, None); self.add(NOW + 30, None, "88094")
        r = ta.aggregate(self.conn)
        self.assertEqual((r["calls"], r["new_tgids"]), (4, [4241]))
        a = self.act(4241)
        self.assertEqual((a["hits"], a["first_heard"], a["last_heard"], a["total_seconds"]),
                         (3, NOW, NOW + 20, 7.0))
        rid = dict(self.conn.execute("SELECT * FROM radio_ids WHERE rid=88124").fetchone())
        self.assertEqual((rid["hit_count"], rid["inferred_agency"]), (2, "Cape Girardeau"))
        self.assertEqual(self.conn.execute("SELECT hit_count FROM radio_ids WHERE rid=88094")
                         .fetchone()[0], 1)
        link = self.conn.execute("SELECT count FROM tg_rid_links WHERE tgid=4241 AND rid=88124")
        self.assertEqual(link.fetchone()[0], 2)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM tg_rid_links WHERE rid=88094").fetchone())

    def test_idempotent(self):
        self.add(NOW, 4241, "88124")
        ta.aggregate(self.conn)
        self.assertEqual(ta.aggregate(self.conn)["calls"], 0)
        self.assertEqual(self.act(4241)["hits"], 1)

    def test_post_prune_no_double_count(self):
        a = self.add(NOW, 4241, "88124")
        ta.aggregate(self.conn)
        self.conn.execute("DELETE FROM calls WHERE id=?", (a,))
        self.add(NOW + 100, 4241, "88124")
        r = ta.aggregate(self.conn)
        self.assertEqual((r["calls"], r["new_tgids"]), (1, []))
        self.assertEqual(self.act(4241)["hits"], 2)

    def test_batches_backfill(self):
        for i in range(7):
            self.add(NOW + i, 4241, "88124")
        self.assertEqual(ta.aggregate(self.conn, batch=3)["calls"], 3)
        self.assertEqual(ta.aggregate(self.conn, batch=3)["calls"], 3)
        self.assertEqual(ta.aggregate(self.conn, batch=3)["calls"], 1)
        self.assertEqual(self.act(4241)["hits"], 7)

    def test_bad_radio_ignored(self):
        self.add(NOW, 4241, "garbage")
        ta.aggregate(self.conn)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM radio_ids").fetchone())

    def test_aggregate_concurrent_with_save(self):
        for i in range(200):
            self.add(NOW + i, 4000 + i % 50, str(88000 + i))
        d = self.tmp.name
        other = p25_db.connect(self.db, init=False)
        st = ts.TgStore(other, to.OverrideFile(os.path.join(d, "o.csv"), to.TG_FIELDS),
                        to.OverrideFile(os.path.join(d, "r.csv"), to.RID_FIELDS), True,
                        os.path.join(d, "t.tsv"))
        errs = []

        def saver():
            try:
                for i in range(20):
                    st.save_override(4000 + i, {"alpha_tag": f"T{i}"}, NOW)
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        th = threading.Thread(target=saver)
        th.start()
        while ta.aggregate(self.conn, batch=10)["calls"]:
            pass
        th.join()
        other.close()
        self.assertEqual(errs, [])
        self.assertEqual(sum(r[0] for r in self.conn.execute(
            "SELECT hits FROM talkgroup_activity")), 200)

    def test_table_emptied_then_reused_ids(self):
        # Insert 3 calls, aggregate
        self.add(NOW, 4241, "88124")
        self.add(NOW + 1, 4241, "88124")
        self.add(NOW + 2, 4241, "88124")
        r1 = ta.aggregate(self.conn)
        self.assertEqual(r1["calls"], 3)
        self.assertEqual(self.act(4241)["hits"], 3)

        # Delete ALL calls (simulates 7-day prune emptying the table)
        self.conn.execute("DELETE FROM calls")

        # Insert 2 new calls (SQLite reuses IDs 1, 2)
        self.add(NOW + 100, 4241, "88124")
        self.add(NOW + 101, 4241, "88124")

        # Aggregate again → should find both new calls
        r2 = ta.aggregate(self.conn)
        self.assertEqual(r2["calls"], 2)
        self.assertEqual(r2["new_tgids"], [])
        self.assertEqual(self.act(4241)["hits"], 5)  # 3 + 2

        # Third aggregate finds nothing (idempotent)
        r3 = ta.aggregate(self.conn)
        self.assertEqual(r3["calls"], 0)
        self.assertEqual(self.act(4241)["hits"], 5)

    def test_watermark_row_pruned_normally(self):
        # Insert 3 calls
        self.add(NOW, 4241, "88124")
        self.add(NOW + 1, 4242, "88124")
        self.add(NOW + 2, 4243, "88124")
        r1 = ta.aggregate(self.conn)
        self.assertEqual(r1["calls"], 3)

        # Simulate normal prune: delete oldest 2 calls, keep watermark row and newer row
        # Watermark row is the one with id=3
        self.conn.execute("DELETE FROM calls WHERE id IN (1, 2)")

        # Add new calls with higher IDs
        self.add(NOW + 10, 4244, "88124")
        self.add(NOW + 11, 4245, "88124")

        # Aggregate should find the 2 new calls
        r2 = ta.aggregate(self.conn)
        self.assertEqual(r2["calls"], 2)
        self.assertEqual(r2["new_tgids"], [4244, 4245])

        # Verify no double-counting: only 4244 and 4245 have hits=1
        for tgid in [4241, 4242, 4243]:
            self.assertEqual(self.act(tgid)["hits"], 1)
        for tgid in [4244, 4245]:
            self.assertEqual(self.act(tgid)["hits"], 1)

    def test_concurrent_aggregate_no_double_count(self):
        # Insert 100 calls with different tgids
        for i in range(100):
            self.add(NOW + i, 4000 + i, "88124")

        # Two separate connections, each loops aggregate until 0 calls
        conn2 = p25_db.connect(self.db, init=False)
        errs = []
        results = []

        def aggregate_loop(conn, thread_id):
            try:
                total = 0
                while True:
                    r = ta.aggregate(conn, batch=5)
                    total += r["calls"]
                    if r["calls"] == 0:
                        break
                results.append(total)
            except Exception as e:  # noqa: BLE001
                errs.append(e)

        t1 = threading.Thread(target=aggregate_loop, args=(self.conn, 1))
        t2 = threading.Thread(target=aggregate_loop, args=(conn2, 2))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        conn2.close()

        # No errors
        self.assertEqual(errs, [])
        # Total hits must be exactly 100 (no double-counting or missed calls)
        self.assertEqual(sum(r[0] for r in self.conn.execute(
            "SELECT hits FROM talkgroup_activity")), 100)


class EncryptedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = p25_db.connect(os.path.join(self.tmp.name, "a.db"))
        ts.init(self.conn)
        self.ev = os.path.join(self.tmp.name, "ev.jsonl")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def write(self, *evs, mode="a"):
        with open(self.ev, mode) as f:
            for e in evs:
                f.write((e if isinstance(e, str) else json.dumps(e)) + "\n")

    def enc(self, tgid):
        r = self.conn.execute("SELECT encrypted_count, hits FROM talkgroup_activity WHERE tgid=?",
                              (tgid,)).fetchone()
        return tuple(r) if r else None

    def test_counts_only_encrypted_with_epoch(self):
        self.write({"tgid": "4210", "t": NOW, "encrypted": True},
                   {"tgid": "4210", "t": NOW, "encrypted": False},
                   {"tgid": "4210", "encrypted": True}, "not json",
                   {"tgid": "4210", "t": NOW + 5, "encrypted": 1})
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 2)
        self.assertEqual(self.enc(4210), (2, 0))

    def test_offset_watermark(self):
        self.write({"tgid": "4210", "t": NOW, "encrypted": True})
        ta.ingest_encrypted(self.conn, self.ev)
        self.write({"tgid": "4210", "t": NOW + 1, "encrypted": True})
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 1)
        self.assertEqual(self.enc(4210), (2, 0))

    def test_rewrite_restarts(self):
        self.write({"tgid": "4210", "t": NOW, "encrypted": True},
                   {"tgid": "4210", "t": NOW + 1, "encrypted": True})
        ta.ingest_encrypted(self.conn, self.ev)
        os.unlink(self.ev)
        self.write({"tgid": "4211", "t": NOW + 2, "encrypted": True}, mode="w")
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 1)
        self.assertEqual(self.enc(4211), (1, 0))

    def test_partial_last_line_waits(self):
        with open(self.ev, "w") as f:
            f.write(json.dumps({"tgid": "4210", "t": NOW, "encrypted": True}))  # no newline
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 0)
        with open(self.ev, "a") as f:
            f.write("\n")
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 1)

    def test_missing_file(self):
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 0)


if __name__ == "__main__":
    unittest.main()
