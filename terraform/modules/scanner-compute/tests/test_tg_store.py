"""tg_store: precedence, RR shadow sync, TSV publish, rows/filter."""
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_db  # noqa: E402
import tg_overrides as to  # noqa: E402
import tg_store as ts  # noqa: E402

NOW = 1_759_400_000.0


def rr(tgid, alpha, **kw):
    d = {"tgid": tgid, "alpha_tag": alpha, "description": "", "category": "", "tag": "",
         "mode": "D"}
    d.update(kw)
    return d


class ResolveTest(unittest.TestCase):
    def test_precedence(self):
        ov = {"alpha_tag": "Mine", "confidence": "", "description": "", "category": "",
              "tag": "", "mode": "", "notes": ""}
        rrrow = {"rr_alpha_tag": "Theirs"}
        self.assertEqual(ts.resolve(4203, ov, rrrow)["source"], "user")
        self.assertEqual(ts.resolve(4203, ov, rrrow)["confidence"], 100)
        self.assertEqual(ts.resolve(4203, None, rrrow)["label"], "Theirs")
        self.assertEqual(ts.resolve(4203, None, rrrow)["confidence"], 90)
        r = ts.resolve(4203, None, {"rr_alpha_tag": None})
        self.assertEqual((r["source"], r["label"]), ("inferred", "Cape Sher Disp?"))
        r = ts.resolve(4203, None, None, infer=False)
        self.assertEqual((r["source"], r["label"], r["confidence"]), ("none", "TG 4203", 0))

    def test_user_confidence_override(self):
        ov = {"alpha_tag": "Mine", "confidence": "55"}
        self.assertEqual(ts.resolve(1, ov)["confidence"], 55)

    def test_group(self):
        self.assertEqual(ts.resolve(1, {"alpha_tag": "JPD", "category": "Police"})["group"], "police")
        self.assertEqual(ts.resolve(1, {"alpha_tag": "x", "tag": "Fire Dispatch"})["group"], "fire")
        self.assertEqual(ts.resolve(1, {"alpha_tag": "x", "tag": "EMS-Tac"})["group"], "ems")
        self.assertEqual(ts.resolve(1, {"alpha_tag": "Thing"})["group"], "other")


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.conn = p25_db.connect(os.path.join(d, "a.db"))
        ts.init(self.conn)
        self.ov = to.OverrideFile(os.path.join(d, "ov.csv"), to.TG_FIELDS)
        self.rov = to.OverrideFile(os.path.join(d, "rid.csv"), to.RID_FIELDS)
        self.tsv = os.path.join(d, "tags.tsv")
        self.st = ts.TgStore(self.conn, self.ov, self.rov, True, self.tsv)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_rr_sync_never_clobbers_user(self):
        self.st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
        c = self.st.rr_apply([rr(4229, "Jackson Police"), rr(4237, "Cape SO Disp")], NOW)
        self.assertEqual((c["added"], c["updated"], c["unchanged"]), (2, 0, 0))
        self.assertEqual(self.st.resolve(4229)["label"], "Jackson PD")
        self.assertEqual(self.ov.load()[4229]["alpha_tag"], "Jackson PD")
        self.assertEqual(self.st.resolve(4237)["source"], "rr")
        det = self.st.detail(4229)
        self.assertEqual(det["rr_alpha_tag"], "Jackson Police")

    def test_rr_counts(self):
        self.st.rr_apply([rr(1, "a"), rr(2, "b")], NOW)
        c = self.st.rr_apply([rr(1, "a"), rr(2, "B"), rr(3, "c")], NOW + 1)
        self.assertEqual((c["added"], c["updated"], c["unchanged"]), (1, 1, 1))

    def test_rr_apply_is_atomic(self):
        with self.assertRaises(Exception):
            self.st.rr_apply([rr(1, "a"), {"tgid": "bad"}], NOW)
        self.assertEqual(self.st.resolve(1)["source"], "inferred")      # statewide guess, not rr
        self.assertIsNone(self.st.detail(1)["rr_alpha_tag"])

    def test_save_sets_dirty_and_mark_submitted(self):
        self.st.save_override(4241, {"alpha_tag": "Cape Fire"}, NOW)
        self.assertEqual(self.st.detail(4241)["dirty"], 1)
        self.assertEqual(self.st.mark_submitted([4241], NOW + 5), 1)
        d = self.st.detail(4241)
        self.assertEqual((d["dirty"], d["submitted_at"]), (0, NOW + 5))

    def test_delete_override_reverts(self):
        self.st.save_override(4241, {"alpha_tag": "Cape Fire"}, NOW)
        self.assertTrue(self.st.delete_override(4241))
        self.assertEqual(self.st.resolve(4241)["source"], "inferred")

    def test_accept(self):
        r = self.st.accept(4203, "inferred", NOW)
        self.assertEqual((r["source"], r["label"], r["confidence"]), ("user", "Cape Sher Disp", 60))
        self.st.rr_apply([rr(6103, "Perry SO")], NOW)
        self.assertEqual(self.st.accept(6103, "rr", NOW)["confidence"], 100)
        with self.assertRaises(ValueError):
            self.st.accept(9999, "rr", NOW)
        with self.assertRaises(ValueError):
            self.st.accept(9999, "magic", NOW)

    def test_publish_tsv(self):
        self.st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
        self.st.rr_apply([rr(4237, "Cape SO Disp")], NOW)
        lines = Path(self.tsv).read_text().splitlines()
        self.assertIn("4229\tJackson PD\tuser", lines)
        self.assertIn("4237\tCape SO Disp\trr", lines)

    def test_publish_through_symlink(self):
        real = os.path.join(self.tmp.name, "real.tsv")
        Path(real).write_text("")
        link = os.path.join(self.tmp.name, "link.tsv")
        os.symlink(real, link)
        st = ts.TgStore(self.conn, self.ov, self.rov, True, link)
        st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
        self.assertTrue(os.path.islink(link))
        self.assertIn("Jackson PD", Path(real).read_text())

    def test_publish_failure_is_logged_not_raised(self):
        st = ts.TgStore(self.conn, self.ov, self.rov, True, "/nonexistent/dir/tags.tsv")
        st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)     # no exception
        self.assertFalse(st.publish_tsv())

    def test_rid_label(self):
        self.st.set_rid(88124, {"label": "Engine 1"})
        self.assertEqual(self.rov.load()[88124]["label"], "Engine 1")
        self.st.set_rid(88124, {"label": "", "notes": ""})
        self.assertEqual(self.rov.load(), {})

    def _activity(self):
        self.conn.execute("INSERT INTO talkgroup_activity(tgid,hits,first_heard,last_heard,total_seconds)"
                          " VALUES(4241,10,?,?,30),(6103,3,?,?,9)", (NOW - 9 * 86400, NOW - 60,
                                                                    NOW - 100, NOW - 50))
        self.conn.execute("INSERT INTO tg_rid_links(tgid,rid,count,last_seen) VALUES"
                          "(4241,88124,6,?),(4241,88094,3,?),(4241,99556,1,?),(4241,4998,1,?)",
                          (NOW,) * 4)

    def test_rows(self):
        self._activity()
        rows = {r["tgid"]: r for r in self.st.rows()}
        r = rows[4241]
        self.assertEqual(r["hits"], 10)
        self.assertEqual([x["rid"] for x in r["top_rids"]], [88124, 88094, 99556])
        self.assertEqual(r["top_rids"][0]["county"], "Cape Girardeau")
        self.assertIsNone(r["mismatch"])
        self.assertEqual(r["inferred"]["alpha_tag"], "Cape TG?")
        self.assertEqual(list(rows)[0], 4241)                 # hits desc

    def test_filter_rows(self):
        self._activity()
        self.st.save_override(6103, {"alpha_tag": "Perry SO", "category": "Perry County",
                                     "tag": "Law Dispatch"}, NOW)
        rows = self.st.rows()
        f = lambda **q: [r["tgid"] for r in ts.filter_rows(rows, q, NOW)]
        self.assertEqual(f(view="unknown"), [4241])
        self.assertEqual(f(source="user"), [6103])
        self.assertEqual(f(dirty="1"), [6103])
        self.assertEqual(f(q="perry"), [6103])
        self.assertEqual(f(q="4241"), [4241])
        self.assertEqual(f(county="cape"), [4241])
        self.assertEqual(f(tag="Law Dispatch"), [6103])
        self.assertEqual(f(days="7"), [4241, 6103])
        self.assertEqual(f(days="0.0001"), [])

    DETAIL_KEYS = sorted([
        'alpha_tag', 'category', 'clips', 'confidence', 'description', 'dirty',
        'encrypted_count', 'first_heard', 'group', 'hits', 'inferred', 'label', 'last_heard',
        'mismatch', 'mode', 'notes', 'rid_count', 'rids', 'rr_alpha_tag', 'rr_category',
        'rr_description', 'rr_mode', 'rr_synced_at', 'rr_tag', 'source', 'submitted_at', 'tag',
        'tgid', 'top_rids', 'total_seconds', 'user_modified_at'])

    def test_unknown_view_only_heard_after_rr_import(self):
        self._activity()
        self.conn.execute("INSERT INTO talkgroup_activity(tgid,hits,encrypted_count)"
                          " VALUES(7001,0,2)")
        self.st.rr_apply([rr(t, f"RR {t}") for t in range(20000, 20500)], NOW)
        ids = [r["tgid"] for r in ts.filter_rows(self.st.rows(), {"view": "unknown"}, NOW)]
        self.assertEqual(sorted(ids), [4241, 6103, 7001])
        self.assertEqual(len(ts.filter_rows(self.st.rows(), {}, NOW)), 503)

    def test_detail_does_not_call_rows_and_keys_unchanged(self):
        self._activity()
        self.st.rr_apply([rr(4241, "Cape TG"), rr(30000, "Unheard")], NOW)
        with patch.object(self.st, "rows", side_effect=AssertionError("rows() called")):
            d = self.st.detail(4241)
            u = self.st.detail(30000)
            n = self.st.detail(9)
        self.assertEqual(sorted(d), self.DETAIL_KEYS)
        self.assertEqual(sorted(u), self.DETAIL_KEYS)
        self.assertEqual(sorted(n), self.DETAIL_KEYS)
        self.assertEqual((d["hits"], d["rid_count"], d["rr_alpha_tag"]), (10, 4, "Cape TG"))
        self.assertEqual([x["rid"] for x in d["top_rids"]], [88124, 88094, 99556])
        self.assertEqual([x["rid"] for x in d["rids"]], [88124, 88094, 99556, 4998])
        self.assertEqual((u["source"], u["hits"], u["rids"]), ("rr", 0, []))
        row = next(r for r in self.st.rows() if r["tgid"] == 4241)
        for k in row:
            self.assertEqual(row[k], d[k], k)

    def test_top_rids_grouped(self):
        self._activity()
        self.rov.upsert(88124, {"label": "Engine 1"})
        top = self.st.top_rids([4241, 6103], 2)
        self.assertEqual([x["rid"] for x in top[4241]], [88124, 88094])
        self.assertEqual(top[4241][0]["label"], "Engine 1")
        self.assertEqual(top.get(6103, []), [])

    def test_publish_tsv_quotes_mode_and_lock(self):
        self.st.save_override(4229, {"alpha_tag": 'The "Jackson" PD'}, NOW)
        self.assertIn("4229\tThe 'Jackson' PD\tuser", Path(self.tsv).read_text().splitlines())
        self.assertEqual(os.stat(self.tsv).st_mode & 0o777, 0o644)
        real = self.st.resolve_all
        seen = []

        def spy():
            seen.append(ts._PUBLISH_LOCK.locked())
            return real()
        with patch.object(self.st, "resolve_all", side_effect=spy):
            self.assertTrue(self.st.publish_tsv())
        self.assertEqual(seen, [True])          # lines built INSIDE the lock

    def test_publish_tsv_concurrent(self):
        """Two threads each calling publish_tsv 50 times; no exception, file parses, no temp files."""
        self.st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
        self.st.rr_apply([rr(4237, "Cape SO Disp")], NOW)
        errors = []
        def publish_many():
            for _ in range(50):
                try:
                    self.st.publish_tsv()
                except Exception as e:
                    errors.append(e)
        threads = [threading.Thread(target=publish_many) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # Verify file parses and has expected content
        lines = Path(self.tsv).read_text().splitlines()
        content_lines = [l for l in lines if not l.startswith("#")]
        self.assertIn("4229\tJackson PD\tuser", content_lines)
        self.assertIn("4237\tCape SO Disp\trr", content_lines)
        # Verify no temp files left
        tmpfiles = [f for f in os.listdir(self.tmp.name) if ".tags-" in f]
        self.assertEqual(tmpfiles, [])

    def test_publish_tsv_with_resolve_error(self):
        """publish_tsv returns False when resolve_all raises; no temp file left."""
        self.st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
        with patch.object(self.st, 'resolve_all', side_effect=sqlite3.OperationalError("DB busy")):
            result = self.st.publish_tsv()
        self.assertFalse(result)
        # Verify no temp files left
        tmpfiles = [f for f in os.listdir(self.tmp.name) if ".tags-" in f]
        self.assertEqual(tmpfiles, [])

    def test_save_override_tolerates_materialize_error(self):
        """save_override returns normally even when materialize raises."""
        with patch.object(self.st, 'materialize',
                          side_effect=sqlite3.OperationalError("DB locked")):
            # This should not raise — save_override catches exceptions from after_change
            r = self.st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
            # The save succeeded (overrides file was written)
            self.assertEqual(self.ov.load()[4229]["alpha_tag"], "Jackson PD")
            self.assertEqual(r["alpha_tag"], "Jackson PD")


if __name__ == "__main__":
    unittest.main()
