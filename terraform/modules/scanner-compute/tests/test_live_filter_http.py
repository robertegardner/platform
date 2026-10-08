"""p25_archive live-filter endpoints: /api/archive/filter + /api/archive/live.
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import live_filter  # noqa: E402
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402


class LiveFilterHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        html = base / "page.html"
        html.write_text("<!doctype html>")
        tags = base / "tags.tsv"
        tags.write_text("4237\tSheriff / Law Disp (Police)\n")
        self.cfg = pa.Cfg(base, str(base / "a.db"), base / "hist.jsonl", tags, html, infer=False)
        self.srv = pa.make_server(self.cfg, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.conn = p25_db.connect(self.cfg.db_path)
        self.clip = base / "c.mp3"
        self.clip.write_bytes(b"\xff" * 64)

    def tearDown(self):
        self.conn.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def add(self, tgid, age, talkgroup=None):
        now = time.time()
        return p25_db.insert_call(self.conn, now - age, now - age + 2, 2.0, tgid, talkgroup,
                                  None, str(self.clip))

    def req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.url + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    # ---- /filter ----
    def test_filter_default_when_no_file(self):
        code, d = self.req("GET", "/api/archive/filter")
        self.assertEqual(code, 200)
        self.assertEqual((d["default"], d["tg"]), ("play", {}))
        self.assertEqual(d["talkgroups"], [])

    def test_filter_post_round_trip_and_talkgroup_rows(self):
        self.add(4237, 60, "Sheriff / Law Disp (Police)")
        self.add(4237, 30, "Sheriff / Law Disp (Police)")
        self.add(5000, 3 * 86400)                       # heard 3 days ago
        code, d = self.req("POST", "/api/archive/filter",
                           {"default": "mute", "tg": {"4237": "play", "999": "mute"}})
        self.assertEqual(code, 200)
        self.assertIsInstance(d["updated"], float)
        code, d = self.req("GET", "/api/archive/filter")
        self.assertEqual(d["default"], "mute")
        rows = {r["tgid"]: r for r in d["talkgroups"]}
        self.assertEqual(set(rows), {4237, 5000, 999})  # heard in 7 d + listed
        self.assertEqual(rows[4237]["calls_24h"], 2)
        self.assertEqual(rows[4237]["state"], "play")
        self.assertEqual(rows[5000]["calls_24h"], 0)
        self.assertIsNone(rows[5000]["state"])
        self.assertIsNone(rows[999]["last_heard"])
        self.assertEqual(rows[4237]["group"], "police")
        self.assertEqual([r["tgid"] for r in d["talkgroups"]], [4237, 5000, 999])

    def test_filter_post_rejects_bad_body(self):
        cases = (({"default": "loud"}, "default"),
                 ({"default": "play", "tg": {"abc": "play"}}, "talkgroup id"),
                 (["x"], "object"))
        for body, why in cases:
            code, d = self.req("POST", "/api/archive/filter", body)
            self.assertEqual(code, 400, body)
            self.assertIn(why, d["error"], body)       # rejected for the RIGHT reason
        self.assertFalse(self.cfg.filter_path.exists())

    def test_filter_post_ignores_client_updated(self):
        code, d = self.req("POST", "/api/archive/filter",
                           {"default": "play", "tg": {}, "updated": 10**400})
        self.assertEqual(code, 200)
        self.assertIsInstance(d["updated"], float)
        self.assertLess(abs(d["updated"] - time.time()), 30)

    def test_filter_post_requires_default(self):
        code, d = self.req("POST", "/api/archive/filter", {})
        self.assertEqual(code, 400)
        self.assertEqual(d, {"error": "default required"})
        self.assertFalse(self.cfg.filter_path.exists())

    # ---- /live ----
    def test_live_without_after_returns_only_last_id(self):
        cid = self.add(4237, 10)
        code, d = self.req("GET", "/api/archive/live")
        self.assertEqual((code, d["calls"], d["last_id"]), (200, [], cid))

    def test_live_pages_by_after_and_applies_filter(self):
        a = self.add(4237, 20, "Sheriff / Law Disp (Police)")
        live_filter.save(self.cfg.filter_path, live_filter.Filter("play", {5000: "mute"}))
        b = self.add(5000, 15)
        c = self.add(None, 10)                          # untagged -> default (play)
        code, d = self.req("GET", f"/api/archive/live?after={a - 1}")
        self.assertEqual([x["id"] for x in d["calls"]], [a, c])
        self.assertEqual(d["last_id"], c)
        self.assertEqual(d["calls"][0]["url"], f"/api/archive/clip/{a}")
        self.assertEqual(d["calls"][0]["label"], "Sheriff / Law Disp")   # resolved (tags TSV migrated to a user label)
        code, d = self.req("GET", f"/api/archive/live?after={c}")
        self.assertEqual((d["calls"], d["last_id"]), ([], c))
        self.assertTrue(b)

    def test_live_untagged_muted_when_default_mute(self):
        a = self.add(None, 10)
        live_filter.save(self.cfg.filter_path, live_filter.Filter("mute", {}))
        code, d = self.req("GET", f"/api/archive/live?after={a - 1}")
        self.assertEqual((d["calls"], d["last_id"]), ([], a))

    def test_live_window_excludes_old_calls(self):
        old = self.add(4237, 400)
        new = self.add(4237, 5)
        code, d = self.req("GET", f"/api/archive/live?after={old - 1}")
        self.assertEqual([x["id"] for x in d["calls"]], [new])

    def test_live_after_beyond_max_resyncs(self):
        cid = self.add(4237, 5)
        code, d = self.req("GET", f"/api/archive/live?after={cid + 500}")
        self.assertEqual((d["calls"], d["last_id"]), ([], cid))

    def test_live_bad_after_treated_as_fresh(self):
        cid = self.add(4237, 5)
        code, d = self.req("GET", "/api/archive/live?after=abc")
        self.assertEqual((code, d["calls"], d["last_id"]), (200, [], cid))


if __name__ == "__main__":
    unittest.main()
