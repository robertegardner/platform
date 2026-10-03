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
from unittest.mock import patch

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

    def test_talkgroup_invalid_chars_ignored(self):
        """Superscript 2 and other non-ASCII digits should not crash filter."""
        # superscript 2 (²) is U+00B2, invalid for int()
        code, _, body = self.get(f"/api/archive/calls?from={NOW - 200}&to={NOW}&tg=%C2%B2,4229")
        self.assertEqual(code, 200)
        # Should only get calls with tgid 4229, not crash on invalid tgid
        calls = json.loads(body)["calls"]
        self.assertEqual([c["tgid"] for c in calls], [4229])

    def test_incident_create_error_returns_500(self):
        """If create_incident raises, POST should return 500 with JSON, not dropped connection."""
        with patch.object(pa, 'create_incident', side_effect=OSError("disk full")):
            code, d = self.send("POST", "/api/archive/incidents",
                                {"name": "Test", "from": NOW - 10, "to": NOW})
            self.assertEqual(code, 500)
            self.assertEqual(d["error"], "could not keep incident")

    def test_clip_deleted_between_getsize_and_open(self):
        """Clip file deleted after lookup → serve_file opens before headers, returns 404."""
        # Create a temporary clip file, insert call, then delete the file
        clip = Path(self.cfg.base) / "clips" / "d" / "deleted.mp3"
        clip.write_bytes(b"audio")
        conn = p25_db.connect(self.cfg.db_path, init=False)
        cid = p25_db.insert_call(conn, NOW + 100, NOW + 105, 3.0, 4237,
                                 "Sheriff / Law Disp (Police)", "1", str(clip))
        conn.close()
        clip.unlink()  # File deleted after insert
        # GET should return 404 JSON, not corrupted response
        code, _, body = self.get(f"/api/archive/clip/{cid}")
        self.assertEqual((code, json.loads(body)), (404, {"error": "not found"}))

    def test_continuous_at_error_returns_500(self):
        """If continuous_at() raises, error boundary prevents headers-already-sent corruption."""
        with patch.object(pa, 'continuous_at', side_effect=RuntimeError("corrupted index")):
            code, _, body = self.get(f"/api/archive/continuous?ts={NOW - 900}")
            self.assertEqual((code, json.loads(body)), (500, {"error": "internal error"}))

    def test_delete_incident_error_returns_500(self):
        """If delete_incident() raises, DELETE returns 500 JSON (not headers-already-sent)."""
        with patch.object(pa, 'delete_incident', side_effect=OSError("unlink failed")):
            code, d = self.send("DELETE", "/api/archive/incidents/1")
            self.assertEqual(code, 500)
            self.assertEqual(d["error"], "could not delete incident")


    def test_calls_carry_resolved_labels(self):
        code, _, body = self.get(f"/api/archive/calls?from={NOW - 3600}&to={NOW}")
        calls = {c["tgid"]: c for c in json.loads(body)["calls"]}
        self.assertEqual(calls[4237]["label"], "Sheriff / Law Disp")
        self.assertEqual(calls[4237]["label_source"], "user")
        self.assertEqual(calls[4237]["talkgroup"], "Sheriff / Law Disp (Police)")   # stored, untouched

    def test_talkgroups_shape(self):
        code, _, body = self.get("/api/archive/talkgroups")
        t = json.loads(body)["4237"]
        self.assertEqual((t["label"], t["source"], t["category"], t["group"]),
                         ("Sheriff / Law Disp", "user", "police", "police"))
        self.assertEqual(t["name"], t["label"])

    def test_bootstrap_migrated_and_published(self):
        self.assertTrue(self.cfg.tg_over.exists())
        self.assertIn("4237\tSheriff / Law Disp\tuser", self.cfg.tags.read_text())


if __name__ == "__main__":
    unittest.main()
