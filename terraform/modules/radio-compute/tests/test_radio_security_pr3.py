"""PR 3 security tests for sdr-tuner (S-09 XSS/_dbg_capture, S-17 /api/art & mount)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP_DIR))

import app as tuner_app  # noqa: E402


class _FakeArtResp:
    def __init__(self, status=200, content_type="image/jpeg", chunks=(b"\xff\xd8\xff\xe0jpeg",)):
        self.status_code = status
        self.headers = {"Content-Type": content_type}
        self._chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size=65536):
        yield from self._chunks

    def close(self):
        self.closed = True


class SecurityPr3Test(unittest.TestCase):
    def setUp(self):
        tuner_app.DEBUG_LOG.clear()
        self.client = tuner_app.app.test_client()

    # -- S-09: _dbg_capture skips 401/403 --
    def test_dbg_capture_skips_403_and_401(self):
        # Off-LAN family POST triggers 403 before reaching route
        r = self.client.post(
            "/api/tune",
            json={"freq": "<img src=x onerror=alert(1)>", "band": "fm"},
            headers={"X-Real-IP": "203.0.113.9", "X-authentik-groups": "family"},
            environ_base={"REMOTE_ADDR": "192.168.40.49"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertEqual(len(tuner_app.DEBUG_LOG), 0)

    # -- S-17: /api/art --
    def test_art_rejects_non_mzstatic_and_credentials(self):
        for u in (
            "http://is1-ssl.mzstatic.com/a.jpg",
            "https://evil.example/a.jpg",
            "https://user:pass@is1-ssl.mzstatic.com/a.jpg",
            "https://mzstatic.com.evil.example/a.jpg",
        ):
            r = self.client.get("/api/art", query_string={"u": u})
            self.assertEqual(r.status_code, 403, u)

    def test_art_blocks_redirects_and_bad_types_and_oversize(self):
        url = "https://is1-ssl.mzstatic.com/image/thumb/a.jpg"
        fake_redir = _FakeArtResp(status=302, content_type="image/jpeg")
        with mock.patch.object(tuner_app.requests, "get", return_value=fake_redir) as get:
            r = self.client.get("/api/art", query_string={"u": url})
            self.assertEqual(r.status_code, 502)
            self.assertIs(get.call_args.kwargs["allow_redirects"], False)
            self.assertTrue(fake_redir.closed)

        for bad_ct in ("text/html; charset=utf-8", "image/svg+xml"):
            fake = _FakeArtResp(status=200, content_type=bad_ct)
            with mock.patch.object(tuner_app.requests, "get", return_value=fake):
                r = self.client.get("/api/art", query_string={"u": url})
                self.assertEqual(r.status_code, 502, bad_ct)
                self.assertTrue(fake.closed)

        big = _FakeArtResp(status=200, content_type="image/jpeg",
                           chunks=(b"x" * (tuner_app.MAX_ART_BYTES + 1),))
        with mock.patch.object(tuner_app.requests, "get", return_value=big):
            r = self.client.get("/api/art", query_string={"u": url})
            self.assertEqual(r.status_code, 502)
            self.assertTrue(big.closed)

    def test_art_allows_valid_jpeg_with_nosniff(self):
        url = "https://is1-ssl.mzstatic.com/image/thumb/a.jpg"
        fake = _FakeArtResp(status=200, content_type="image/jpeg; charset=binary", chunks=(b"abc",))
        with mock.patch.object(tuner_app.requests, "get", return_value=fake):
            r = self.client.get("/api/art", query_string={"u": url})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data, b"abc")
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertTrue(fake.closed)

    # -- S-17: /api/now_playing?mount= --
    def test_now_playing_rejects_invalid_mount(self):
        for bad in ("../etc/passwd", "a/b", "..", "fm;id", "foo bar"):
            r = self.client.get("/api/now_playing", query_string={"mount": bad})
            self.assertEqual(r.status_code, 400, bad)

    def test_now_playing_accepts_valid_mount(self):
        r = self.client.get("/api/now_playing", query_string={"mount": "m95_7.mp3"})
        self.assertEqual(r.status_code, 200)

    # -- S-09: template escaping checks --
    def test_templates_escape_untrusted_fields(self):
        tpl = APP_DIR / "templates"
        dash = (tpl / "dash.html").read_text()
        self.assertIn("replace(/'/g,'&#39;')", dash)
        self.assertIn("_esc(e.detail||'')", dash)
        self.assertIn("_esc(tg)", dash)
        self.assertIn("encodeURIComponent(j.id)", dash)

        radio = (tpl / "radio.html").read_text()
        self.assertIn("function esc(s)", radio)
        self.assertIn("esc(s.call || s.ps", radio)
        self.assertIn("esc(label)", radio)
        self.assertIn("esc(city)", radio)

        wxsat = (tpl / "wxsat.html").read_text()
        self.assertIn("escapeHTML(p.satellite)", wxsat)
        self.assertIn("encodeURIComponent", wxsat)
        self.assertIn("const ocCls", wxsat)


if __name__ == "__main__":
    unittest.main()
