"""Talkgroup/radio HTTP routes on p25-archive."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402
import tg_activity  # noqa: E402

NOW = 1_759_400_000.0
RR_HDR = "Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category\n"


class TgHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        for name, body in (("page.html", "<html></html>"), ("p25_talkgroups.html", "<html>tg</html>"),
                           ("tg_edit.js", "window.TgEdit={}"), ("tags.tsv", "")):
            (base / name).write_text(body)
        self.cfg = pa.Cfg(base, str(base / "a.db"), base / "h.jsonl", base / "tags.tsv",
                          base / "page.html")
        conn = p25_db.connect(self.cfg.db_path)
        (base / "c.mp3").write_bytes(b"\xff" * 10)
        for i in range(6):
            p25_db.insert_call(conn, NOW - 100 + i, NOW - 99 + i, 1.0, 4241, "TG 4241",
                               "88124", str(base / "c.mp3"))
        conn.close()
        self.srv = pa.make_server(self.cfg, "127.0.0.1", 0)
        c = p25_db.connect(self.cfg.db_path, init=False)
        tg_activity.aggregate(c)
        c.close()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=None, ctype="application/json"):
        data = body if isinstance(body, bytes) else (
            json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(self.url + path, data=data, method=method,
                                   headers={"Content-Type": ctype} if data is not None else {})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def j(self, *a, **k):
        code, h, body = self.req(*a, **k)
        return code, json.loads(body)

    def test_pages(self):
        code, h, body = self.req("GET", "/archive/talkgroups")
        self.assertEqual((code, body), (200, b"<html>tg</html>"))
        code, h, body = self.req("GET", "/archive/tg_edit.js")
        self.assertEqual(code, 200)
        self.assertIn("javascript", h["Content-Type"])

    def test_list_unknown_and_detail(self):
        code, d = self.j("GET", "/api/archive/talkgroups/list?view=unknown")
        self.assertEqual(code, 200)
        row = d["rows"][0]
        self.assertEqual((row["tgid"], row["hits"], row["source"]), (4241, 6, "inferred"))
        self.assertIn("rr", d)
        code, d = self.j("GET", "/api/archive/talkgroups/4241")
        self.assertEqual((code, len(d["clips"]), d["rids"][0]["rid"]), (200, 5, 88124))

    def test_save_accept_revert(self):
        code, d = self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "Cape Fire Disp",
                                                                 "tag": "Fire Dispatch"})
        self.assertEqual((code, d["source"], d["label"]), (200, "user", "Cape Fire Disp"))
        self.assertIn("4241\tCape Fire Disp\tuser", self.cfg.tags.read_text())
        code, d = self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": ""})
        self.assertEqual(code, 400)
        code, d = self.j("DELETE", "/api/archive/talkgroups/4241/override")
        self.assertEqual((code, d["source"]), (200, "inferred"))
        code, d = self.j("POST", "/api/archive/talkgroups/4241/accept", {"from": "inferred"})
        self.assertEqual((code, d["label"]), (200, "Cape TG"))
        code, d = self.j("POST", "/api/archive/talkgroups/4241/accept", {"from": "rr"})
        self.assertEqual(code, 400)

    def test_import_csv_and_export(self):
        code, d = self.j("POST", "/api/archive/talkgroups/import",
                         (RR_HDR + "4241,1091,Cape Fire,D,,Fire Dispatch,Cape\nbad,,,,,,\n").encode(),
                         ctype="text/csv")
        self.assertEqual((code, d["added"], len(d["skipped"])), (200, 1, 1))
        code, h, body = self.req("GET", "/api/archive/talkgroups/export.csv?set=all")
        self.assertEqual(code, 200)
        self.assertIn('attachment; filename="moswin-talkgroups-all.csv"', h["Content-Disposition"])
        self.assertIn(b"4241,1091,Cape Fire", body)
        code, h, body = self.req("GET", "/api/archive/talkgroups/export.csv?set=bogus")
        self.assertEqual(code, 400)

    def test_diff_export_and_mark_submitted(self):
        self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "Cape Fire"})
        code, h, body = self.req("GET", "/api/archive/talkgroups/export.csv?set=diff")
        self.assertIn(b"RIDs Observed", body)
        self.assertIn(b"88124", body)
        code, d = self.j("POST", "/api/archive/talkgroups/mark-submitted", {"set": "dirty"})
        self.assertEqual((code, d["marked"]), (200, 1))
        code, d = self.j("GET", "/api/archive/talkgroups/list?dirty=1")
        self.assertEqual(d["rows"], [])

    def test_diff_export_does_not_call_detail(self):
        self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "Cape Fire"})
        with patch.object(pa.tg_store.TgStore, "detail", side_effect=AssertionError("detail")):
            code, h, body = self.req("GET", "/api/archive/talkgroups/export.csv?set=diff")
        self.assertEqual(code, 200)
        self.assertIn(b"88124", body)

    def test_radios(self):
        code, d = self.j("POST", "/api/archive/radios/88124", {"label": "Engine 1"})
        self.assertEqual(code, 200)
        code, d = self.j("GET", "/api/archive/radios")
        self.assertEqual((d["radios"][0]["rid"], d["radios"][0]["label"]), (88124, "Engine 1"))
        code, h, body = self.req("GET", "/api/archive/radios/export.csv")
        self.assertIn(b"88124,Engine 1,Cape Girardeau", body)

    def test_rr_sync_without_key_is_409(self):
        code, d = self.j("POST", "/api/archive/talkgroups/rr-sync", {})
        self.assertEqual(code, 409)

    def wait_sync(self, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            code, d = self.j("GET", "/api/archive/talkgroups/status")
            if not d["rr"]["in_progress"]:
                return d
            time.sleep(0.02)
        self.fail("rr-sync never finished")

    def test_rr_sync_with_key(self):
        rows = [{"tgid": 4241, "alpha_tag": "Cape Fire", "description": "", "category": "",
                 "tag": "", "mode": "D"}]
        with patch.object(pa.tg_http.rr_import, "client_from_env", return_value=object()), \
             patch.object(pa.tg_http.rr_import, "fetch_moswin", return_value=rows) as f:
            code, d = self.j("POST", "/api/archive/talkgroups/rr-sync", {})
            self.assertEqual((code, d), (202, {"started": True}))
            st = self.wait_sync()
        self.assertEqual(st["rr"]["last_sync"]["added"], 1)
        self.assertIsNone(st["rr"]["last_error"])
        self.assertEqual(f.call_args.args[2:], ("63701", None))

    def test_rr_sync_passes_cfg_zip_and_sid(self):
        self.cfg.rr_zip, self.cfg.rr_sid = "63755", "1234"
        with patch.object(pa.tg_http.rr_import, "client_from_env", return_value=object()), \
             patch.object(pa.tg_http.rr_import, "fetch_moswin", return_value=[]) as f:
            self.j("POST", "/api/archive/talkgroups/rr-sync", {})
            self.wait_sync()
        self.assertEqual(f.call_args.args[2:], ("63755", "1234"))

    def test_rr_sync_concurrent_is_409(self):
        gate = threading.Event()

        def slow(*a, **k):
            gate.wait(5)
            return []
        with patch.object(pa.tg_http.rr_import, "client_from_env", return_value=object()), \
             patch.object(pa.tg_http.rr_import, "fetch_moswin", side_effect=slow):
            self.assertEqual(self.j("POST", "/api/archive/talkgroups/rr-sync", {})[0], 202)
            code, d = self.j("POST", "/api/archive/talkgroups/rr-sync", {})
            self.assertEqual((code, d), (409, {"error": "sync in progress"}))
            self.assertTrue(self.j("GET", "/api/archive/talkgroups/status")[1]["rr"]["in_progress"])
            gate.set()
            st = self.wait_sync()
        self.assertFalse(st["rr"]["in_progress"])
        self.assertIsNotNone(st["rr"]["last_sync"])

    def test_commit_concurrent_is_409(self):
        gate, entered = threading.Event(), threading.Event()

        def slow(*a, **k):
            entered.set()
            gate.wait(5)
            return True, "pushed"
        out = {}
        with patch.object(pa.tg_http.tg_git, "commit_push", side_effect=slow):
            t = threading.Thread(target=lambda: out.setdefault(
                "r", self.j("POST", "/api/archive/talkgroups/commit", {})))
            t.start()
            self.assertTrue(entered.wait(5))
            code, d = self.j("POST", "/api/archive/talkgroups/commit", {})
            gate.set()
            t.join(5)
        self.assertEqual((code, d), (409, {"error": "commit in progress"}))
        self.assertEqual(out["r"][0], 200)
        with patch.object(pa.tg_http.tg_git, "commit_push", return_value=(True, "ok")):
            self.assertEqual(self.j("POST", "/api/archive/talkgroups/commit", {})[0], 200)

    def test_status(self):
        code, d = self.j("GET", "/api/archive/talkgroups/status")
        self.assertEqual((code, d["rr"]["configured"]), (200, False))

    def test_commit_reports_git_result(self):
        with patch.object(pa.tg_http.tg_git, "commit_push", return_value=(False, "no deploy key")):
            code, d = self.j("POST", "/api/archive/talkgroups/commit", {})
        self.assertEqual((code, d["ok"], d["message"]), (200, False, "no deploy key"))

    def test_body_cap(self):
        # The server answers 413 and closes WITHOUT draining the body, so under load
        # the client can hit EPIPE/ECONNRESET mid-send: also a refusal.
        try:
            code, d = self.j("POST", "/api/archive/talkgroups/import",
                             b"x" * (pa.tg_http.MAX_BODY + 1), ctype="text/csv")
        except urllib.error.URLError as e:
            self.assertIsInstance(e.reason, (BrokenPipeError, ConnectionResetError))
            return
        self.assertEqual(code, 413)

    def test_save_internal_error_is_500(self):
        with patch.object(pa.tg_overrides.OverrideFile, "upsert", side_effect=OSError("disk")):
            code, d = self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "X"})
        self.assertEqual((code, d["error"]), (500, "internal error"))

    def test_rr_sync_valueerror_is_recorded(self):
        with patch.object(pa.tg_http.rr_import, "client_from_env", return_value=object()), \
             patch.object(pa.tg_http.rr_import, "fetch_moswin", side_effect=ValueError("bad xml")):
            code, d = self.j("POST", "/api/archive/talkgroups/rr-sync", {})
            self.assertEqual(code, 202)
            d = self.wait_sync()
        self.assertIn("bad xml", d["rr"]["last_error"]["error"])
        self.assertIsNone(d["rr"]["last_sync"])

    def test_rr_sync_success_clears_error(self):
        with patch.object(pa.tg_http.rr_import, "client_from_env", return_value=object()), \
             patch.object(pa.tg_http.rr_import, "fetch_moswin", side_effect=OSError("net")):
            self.j("POST", "/api/archive/talkgroups/rr-sync", {})
            self.assertIsNotNone(self.wait_sync()["rr"]["last_error"])
        with patch.object(pa.tg_http.rr_import, "client_from_env", return_value=object()), \
             patch.object(pa.tg_http.rr_import, "fetch_moswin", return_value=[]):
            self.j("POST", "/api/archive/talkgroups/rr-sync", {})
            d = self.wait_sync()
        self.assertIsNone(d["rr"]["last_error"])

    def test_bad_content_length_400(self):
        import http.client
        for val in ("abc", "-5"):
            c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
            c.putrequest("POST", "/api/archive/talkgroups/import")
            c.putheader("Content-Length", val)
            c.endheaders()
            self.assertEqual(c.getresponse().status, 400)
            c.close()

    def test_oversize_413_then_server_alive(self):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        c.putrequest("POST", "/api/archive/talkgroups/import")
        c.putheader("Content-Length", str(pa.tg_http.MAX_BODY + 1))
        c.endheaders()
        self.assertEqual(c.getresponse().status, 413)
        c.close()
        self.assertEqual(self.req("GET", "/api/archive/radios")[0], 200)

    def test_unsafe_overrides_file_saves_are_400(self):
        self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "Cape Fire"})
        p = Path(self.cfg.tg_over.path)
        p.write_text(p.read_text() + '4242,"' + "x" * 200_000 + '",,,,,,\n')
        os.utime(p, ns=(time.time_ns(), time.time_ns() + 1_000_000_000))
        msg = "overrides file failed to parse — fix it by hand before saving"
        with patch("builtins.print"):
            for method, path, body in (("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "X"}),
                                       ("POST", "/api/archive/talkgroups/4241/accept",
                                        {"from": "inferred"}),
                                       ("DELETE", "/api/archive/talkgroups/4241/override", None)):
                code, d = self.j(method, path, body)
                self.assertEqual((code, d["error"]), (400, msg), path)
            code, d = self.j("GET", "/api/archive/talkgroups/4241")
        self.assertEqual((code, d["label"]), (200, "Cape Fire"))

    def test_id_range_checks_400(self):
        for path, body in (("/api/archive/talkgroups/0", {"alpha_tag": "X"}),
                           ("/api/archive/talkgroups/65536", {"alpha_tag": "X"}),
                           ("/api/archive/talkgroups/0/accept", {"from": "inferred"}),
                           ("/api/archive/talkgroups/70000/accept", {"from": "inferred"}),
                           ("/api/archive/radios/0", {"label": "X"}),
                           ("/api/archive/radios/16777216", {"label": "X"})):
            code, d = self.j("POST", path, body)
            self.assertEqual(code, 400, path)
        for t in (0, 65536):
            code, d = self.j("DELETE", f"/api/archive/talkgroups/{t}/override")
            self.assertEqual(code, 400, t)
        self.assertFalse(Path(self.cfg.tg_over.path).exists() and
                         "65536" in Path(self.cfg.tg_over.path).read_text())
        self.assertEqual(self.j("POST", "/api/archive/talkgroups/65535", {"alpha_tag": "X"})[0], 200)
        self.assertEqual(self.j("POST", "/api/archive/radios/16777215", {"label": "X"})[0], 200)

    def test_content_type_required_415(self):
        for ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            code, d = self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "X"}, ctype=ct)
            self.assertEqual(code, 415, ct)
        code, d = self.j("POST", "/api/archive/talkgroups/import", (RR_HDR + "1,1,a,D,,,\n").encode(),
                         ctype="application/json")
        self.assertEqual(code, 415)
        code, d = self.j("POST", "/api/archive/talkgroups/import", (RR_HDR + "1,1,a,D,,,\n").encode(),
                         ctype="text/plain")
        self.assertEqual(code, 415)
        self.assertNotIn("4241", Path(self.cfg.tg_over.path).read_text()
                         if Path(self.cfg.tg_over.path).exists() else "")
        code, d = self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "X"},
                         ctype="application/json; charset=utf-8")
        self.assertEqual(code, 200)
        code, d = self.j("POST", "/api/archive/talkgroups/import", (RR_HDR + "1,1,a,D,,,\n").encode(),
                         ctype="text/csv; charset=utf-8")
        self.assertEqual(code, 200)

    def test_unknown_route_404(self):
        self.assertEqual(self.req("GET", "/api/archive/talkgroups/abc")[0], 404)
        self.assertEqual(self.req("POST", "/api/archive/nope", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
