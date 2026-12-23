"""Security tests for comics-display (S-04: SSRF, XSS, authz, CSRF, CORS)."""
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.request
from email.message import Message
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import comics  # noqa: E402

NPM = "192.168.40.47"


def _hdrs(**kw):
    m = Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


def _addrinfo(ip):
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(fam, socket.SOCK_STREAM, 0, "", (ip, 80, 0, 0) if fam == socket.AF_INET6 else (ip, 80))]


class UrlValidationTest(unittest.TestCase):
    def test_blocks_non_http_schemes_and_credentials(self):
        for bad in (
            "file:///etc/passwd",
            "ftp://example.com/a.png",
            "javascript:alert(1)",
            "data:image/png;base64,AAAA",
            "http://user:pass@93.184.216.34/a.png",
            "http://93.184.216.34/a\r\n.png",
        ):
            with self.assertRaises(ValueError, msg=bad):
                comics._validate_public_url(bad)

    def test_blocks_non_global_ips(self):
        for ip in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.6.84",
                   "169.254.169.254", "100.64.0.1", "::1", "fc00::1", "fe80::1"):
            with mock.patch.object(comics.socket, "getaddrinfo", return_value=_addrinfo(ip)):
                with self.assertRaises(ValueError, msg=ip):
                    comics._validate_public_url("http://example.invalid/a.png")

    def test_allows_global_public_ip(self):
        with mock.patch.object(comics.socket, "getaddrinfo", return_value=_addrinfo("93.184.216.34")):
            self.assertEqual(
                comics._validate_public_url("https://example.com/strip.png"),
                "https://example.com/strip.png",
            )

    def test_allowlisted_host_may_resolve_privately(self):
        # Our own rg2.io sites resolve to the proxy's private address on the LAN.
        with mock.patch.object(comics, "FETCH_ALLOW_HOSTS", frozenset({"vantage.rg2.io"})), \
                mock.patch.object(comics.socket, "getaddrinfo", return_value=_addrinfo("192.168.40.49")):
            self.assertEqual(comics._validate_public_url("https://Vantage.rg2.io/a.png"),
                             "https://Vantage.rg2.io/a.png")
            for bad in ("https://other.rg2.io/a.png", "ftp://vantage.rg2.io/a.png",
                        "https://u:p@vantage.rg2.io/a.png"):
                with self.assertRaises(ValueError, msg=bad):
                    comics._validate_public_url(bad)

    def test_both_npm_nodes_are_trusted_proxies_by_default(self):
        # Backends see NPM arrive from the node addresses, never the .49 VIP.
        hdr = {"X-Real-IP": "192.168.6.1"}
        for node in ("192.168.40.47", "192.168.40.48"):
            self.assertTrue(comics.auth_context(hdr, node)["trusted"], node)

    def test_redirect_handler_blocks_internal_target(self):
        handler = comics._SafeRedirectHandler()
        req = urllib.request.Request("https://example.com/start")
        with mock.patch.object(comics.socket, "getaddrinfo", return_value=_addrinfo("127.0.0.1")):
            with self.assertRaises(ValueError):
                handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/secret")


class AuthzTest(unittest.TestCase):
    def test_missing_peer_and_header_fails_closed(self):
        self.assertTrue(comics.is_forbidden_write("POST", _hdrs()))
        self.assertFalse(comics.auth_context(_hdrs())["trusted"])

    def test_direct_lan_peer_allowed_and_untrusted_vlan_denied(self):
        self.assertFalse(comics.is_forbidden_write("POST", _hdrs(), "192.168.6.50"))
        self.assertTrue(comics.is_forbidden_write("POST", _hdrs(), "192.168.5.20"))
        self.assertTrue(comics.is_forbidden_write("POST", _hdrs(), "203.0.113.9"))

    def test_forged_headers_from_non_proxy_rejected(self):
        forged = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="homelab-admin")
        self.assertTrue(comics.is_forbidden_write("POST", forged, "192.168.5.20"))
        self.assertTrue(comics.is_forbidden_write("POST", forged, None))
        self.assertFalse(comics.is_forbidden_write("POST", forged, NPM))

    def test_npm_peer_enforces_group_offlan(self):
        fam = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family")
        adm = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family|homelab-admin")
        self.assertTrue(comics.is_forbidden_write("POST", fam, NPM))
        self.assertTrue(comics.is_forbidden_write("DELETE", fam, NPM))
        self.assertFalse(comics.is_forbidden_write("POST", adm, NPM))

    def test_empty_trusted_proxies_fails_closed(self):
        old = comics.TRUSTED_PROXIES
        comics.TRUSTED_PROXIES = ()
        try:
            forged = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="homelab-admin")
            self.assertTrue(comics.is_forbidden_write("POST", forged, NPM))
        finally:
            comics.TRUSTED_PROXIES = old


class HttpHandlerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._saved = (comics.DATA_DIR, comics.POOL_DIR, comics.SOURCES_PATH,
                       comics.STATE_PATH, list(comics._SOURCES), dict(comics._META),
                       dict(comics._STATE))
        comics.DATA_DIR = self.tmp.name
        comics.POOL_DIR = os.path.join(self.tmp.name, "pool")
        comics.SOURCES_PATH = os.path.join(self.tmp.name, "sources.json")
        comics.STATE_PATH = os.path.join(self.tmp.name, "state.json")
        os.makedirs(comics.POOL_DIR, exist_ok=True)
        comics._SOURCES.clear()
        comics._META.clear()
        self.srv = comics.ThreadingHTTPServer(("127.0.0.1", 0), comics.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        (comics.DATA_DIR, comics.POOL_DIR, comics.SOURCES_PATH,
         comics.STATE_PATH, old_srcs, old_meta, old_state) = self._saved
        comics._SOURCES[:] = old_srcs
        comics._META.clear()
        comics._META.update(old_meta)
        comics._STATE.clear()
        comics._STATE.update(old_state)
        self.tmp.cleanup()

    def _req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            c.close()

    def test_no_wildcard_cors_header(self):
        code, hdrs, _ = self._req("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertNotIn("Access-Control-Allow-Origin", hdrs)

    def test_non_json_post_rejected_with_415(self):
        code, _, _ = self._req("POST", "/api/next",
                               headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 415)

    def test_add_source_rejects_ssrf_and_bad_slug(self):
        hdrs = {"Content-Type": "application/json"}
        code, _, data = self._req("POST", "/api/sources",
                                  json.dumps({"name": "evil", "type": "image",
                                              "url": "file:///etc/passwd"}), hdrs)
        self.assertEqual(code, 400, data)
        code, _, data = self._req("POST", "/api/sources",
                                  json.dumps({"name": "bad", "type": "gocomics",
                                              "slug": "../etc/passwd"}), hdrs)
        self.assertEqual(code, 400, data)
        real_gai = socket.getaddrinfo

        def _fake_gai(host, port, *args, **kwargs):
            if host == "internal.local":
                return _addrinfo("192.168.6.1")
            return real_gai(host, port, *args, **kwargs)

        with mock.patch.object(comics.socket, "getaddrinfo", side_effect=_fake_gai):
            code, _, data = self._req("POST", "/api/sources",
                                      json.dumps({"name": "lan", "type": "ogimage",
                                                  "url": "http://internal.local/"}), hdrs)
            self.assertEqual(code, 400, data)

    def test_page_html_escapes_and_sends_json_headers(self):
        self.assertIn("function esc(", comics.PAGE_HTML)
        self.assertIn("${esc(s.name)}", comics.PAGE_HTML)
        self.assertIn("${esc(arg)}", comics.PAGE_HTML)
        self.assertIn("esc(m.error", comics.PAGE_HTML)
        for fn in ('fetch("/api/next",{method:"POST",headers:{"Content-Type":"application/json"}',
                   '/toggle",{method:"POST",headers:{"Content-Type":"application/json"}',
                   '/refresh",{method:"POST",headers:{"Content-Type":"application/json"}'):
            self.assertIn(fn, comics.PAGE_HTML)


class RenderMemoryBounds(unittest.TestCase):
    """render() refuses oversized sources and shrinks before it copies."""

    @staticmethod
    def _png(mode, size, **kw):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new(mode, size, 0).save(buf, "PNG", **kw)
        return buf.getvalue()

    def test_oversized_source_is_refused_before_decoding(self):
        raw = self._png("P", (5000, 5000))  # 25 MP, a few KB on the wire
        with mock.patch.object(comics.Image.Image, "load",
                               side_effect=AssertionError("decoded")):
            with self.assertRaises(ValueError) as cm:
                comics.render(raw, "auto", None)
        self.assertIn("too large", str(cm.exception))

    def test_limit_is_configurable(self):
        raw = self._png("L", (400, 300))
        with mock.patch.object(comics, "MAX_SOURCE_PIXELS", 100000):
            with self.assertRaises(ValueError):
                comics.render(raw, "auto", None)
        png, bmp, _ = comics.render(raw, "auto", None)
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_every_source_mode_renders_a_panel_sized_frame(self):
        import io
        from PIL import Image
        cases = [self._png("RGB", (1600, 900)), self._png("RGBA", (1600, 900)),
                 self._png("L", (300, 2000)), self._png("LA", (640, 480)),
                 self._png("P", (1200, 400)), self._png("P", (1200, 400), transparency=0)]
        for raw in cases:
            for caption in (None, "A caption."):
                png, bmp, mode = comics.render(raw, "auto", caption)
                self.assertEqual(Image.open(io.BytesIO(png)).size, (comics.W, comics.H))
                self.assertEqual(Image.open(io.BytesIO(bmp)).size, (comics.W, comics.H))
                self.assertIn(mode, ("mono", "color"))

    def test_transparent_pixels_become_paper_white(self):
        import io
        from PIL import Image
        raw = self._png("RGBA", (800, 480))  # fully transparent black
        png, _, _ = comics.render(raw, "mono", None)
        self.assertEqual(Image.open(io.BytesIO(png)).convert("RGB").getpixel((400, 240)),
                         (255, 255, 255))


class FetchLeakAndBackoff(unittest.TestCase):
    """A refused fetch must not leak its connection, nor be retried every 30 s."""

    def setUp(self):
        self._meta = dict(comics._META)
        comics._META.clear()

    def tearDown(self):
        comics._META.clear()
        comics._META.update(self._meta)

    def test_http_error_response_is_closed(self):
        import urllib.error
        fp = mock.Mock()
        err = urllib.error.HTTPError("https://example.com/x", 403, "Forbidden", Message(), fp)
        with mock.patch.object(comics, "_validate_public_url", side_effect=lambda u: u), \
                mock.patch.object(comics._OPENER, "open", side_effect=err):
            with self.assertRaises(OSError) as cm:
                comics._http_get("https://example.com/x")
        fp.close.assert_called()
        self.assertEqual(str(cm.exception), "HTTP Error 403: Forbidden")
        self.assertNotIsInstance(cm.exception, urllib.error.HTTPError)

    def test_no_opener_is_built_per_request(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = b"ok"
        with mock.patch.object(comics, "_validate_public_url", side_effect=lambda u: u), \
                mock.patch.object(comics._OPENER, "open", return_value=resp), \
                mock.patch.object(comics.urllib.request, "build_opener",
                                  side_effect=AssertionError("built an opener")):
            self.assertEqual(comics._http_get("https://example.com/x"), b"ok")

    def test_retry_delay_doubles_up_to_the_cap(self):
        self.assertEqual([comics._retry_delay(n) for n in (1, 2, 3, 4)], [60, 120, 240, 480])
        self.assertEqual(comics._retry_delay(50), comics.RETRY_MAX_SEC)

    def test_failing_source_backs_off_and_force_overrides(self):
        calls = []

        def boom(src):
            calls.append(1)
            raise OSError("HTTP Error 403: Forbidden")

        src = {"id": "t-backoff", "type": "boom"}
        clock = [1000000]
        with mock.patch.dict(comics.FETCHERS, {"boom": boom}), \
                mock.patch.object(comics, "_now", side_effect=lambda: clock[0]), \
                mock.patch.object(comics, "_has_frame", return_value=False):
            self.assertFalse(comics.fetch_source(src))           # first failure
            for _ in range(5):                                   # the 30 s loop
                clock[0] += 10
                self.assertFalse(comics.fetch_source(src))
            self.assertEqual(len(calls), 1)
            clock[0] += 10                                       # 60 s after it
            comics.fetch_source(src)
            self.assertEqual(len(calls), 2)
            clock[0] += 100                                      # < 120 s
            comics.fetch_source(src)
            self.assertEqual(len(calls), 2)
            comics.fetch_source(src, force=True)                 # the UI button
            self.assertEqual(len(calls), 3)
            self.assertEqual(comics._META["t-backoff"]["fails"], 3)

    def test_success_clears_the_failure_count(self):
        src = {"id": "t-recover", "type": "fine"}
        comics._META["t-recover"] = {"ok": False, "fails": 7, "fetched_at": 0}
        with mock.patch.dict(comics.FETCHERS, {"fine": lambda s: (b"raw", "u")}), \
                mock.patch.object(comics, "render", return_value=(b"p", b"b", "mono")), \
                mock.patch.object(comics, "_atomic_write"):
            self.assertTrue(comics.fetch_source(src))
        self.assertNotIn("fails", comics._META["t-recover"])


if __name__ == "__main__":
    unittest.main()
