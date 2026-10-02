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
