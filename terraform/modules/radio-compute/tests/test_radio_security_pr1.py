"""PR 1 security regression tests for sdr-tuner (S-01, S-02, S-03, S-06, S-08)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import app as tuner_app  # noqa: E402
import ui_settings  # noqa: E402

LAN = {"REMOTE_ADDR": "192.168.6.50"}
NPM = "192.168.40.47"


class _FakeUpstream:
    def __init__(self, status=200, body=b'{"ok":true}', headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {"Content-Type": "application/json"}
        self.closed = False

    def iter_content(self, chunk_size=65536):
        if self._body:
            yield self._body

    def close(self):
        self.closed = True


class SecurityPr1Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.env_path = root / "active.env"
        self.ab_a = root / "am-compare-a.env"
        self.ab_b = root / "am-compare-b.env"
        self.settings_path = root / "ui.json"
        self.patches = [
            mock.patch.object(tuner_app, "ENV_PATH", self.env_path),
            mock.patch.object(tuner_app, "AB_ENV", {"a": self.ab_a, "b": self.ab_b}),
            mock.patch.object(ui_settings, "SETTINGS_PATH", self.settings_path),
            mock.patch.object(tuner_app, "sysctl", return_value=mock.Mock(returncode=0, stderr="")),
            mock.patch.object(tuner_app, "clear_runtime_state"),
        ]
        for p in self.patches:
            p.start()
        self.client = tuner_app.app.test_client()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _post_json(self, path, payload, headers=None, remote="192.168.6.50"):
        hdrs = {"Origin": "http://localhost"}
        if headers:
            hdrs.update(headers)
        return self.client.post(path, json=payload, headers=hdrs,
                                environ_base={"REMOTE_ADDR": remote})

    def _post_form(self, path, data, headers=None, remote="192.168.6.50"):
        hdrs = {"Origin": "http://localhost"}
        if headers:
            hdrs.update(headers)
        return self.client.post(path, data=data, headers=hdrs,
                                environ_base={"REMOTE_ADDR": remote})

    # -- S-01: Frequency / band injection blocked --
    def test_tune_form_rejects_injection_and_out_of_range(self):
        for bad in ("100.7\n$(id)", "99.3;id", "99.3'$(id)'", "NaN", "inf", "50.0", "120.0"):
            r = self._post_form("/tune", {"freq": bad, "band": "fm"})
            self.assertEqual(r.status_code, 400, bad)
        self.assertFalse(self.env_path.exists())

    def test_api_tune_rejects_injection_and_out_of_range(self):
        for payload in (
            {"freq": "100.7\nFOO=bar", "band": "fm"},
            {"freq": "99.3;id", "band": "fm"},
            {"freq": "800\n$(whoami)", "band": "am"},
            {"freq": "2000", "band": "am"},
            {"freq": "100.7", "band": "sw"},
            {"freq": "100.7", "band": "fm", "subchannel": 99},
        ):
            r = self._post_json("/api/tune", payload)
            self.assertEqual(r.status_code, 400, payload)
        self.assertFalse(self.env_path.exists())

    def test_api_tune_accepts_canonical_values(self):
        r = self._post_json("/api/tune", {"freq": "99.3M", "band": "fm", "subchannel": 0})
        self.assertEqual(r.status_code, 200)
        self.assertIn("FREQ=99.3M\n", self.env_path.read_text())
        r = self._post_json("/api/tune", {"freq": "960k", "band": "am"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("FREQ=960k\n", self.env_path.read_text())

    def test_abcompare_rejects_injection(self):
        for bad in ("960\n$(id)", "960;touch /tmp/pwn", "100", "2000", "NaN"):
            r = self._post_json("/api/abcompare/start", {"freq": bad})
            self.assertEqual(r.status_code, 400, bad)
        self.assertFalse(self.ab_a.exists())
        self.assertFalse(self.ab_b.exists())

    def test_station_override_validates_freq(self):
        r = self._post_json("/api/station-override", {"band": "fm", "freq": "99.3;id", "name": "X"})
        self.assertEqual(r.status_code, 400)

    # -- S-08: CSRF & stream_url validation --
    def test_atomic_write_keeps_secret_file_private(self):
        import os
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / "active.env"
            env.write_text("ICECAST_PASS=x\n")
            os.chmod(env, 0o600)
            old_umask = os.umask(0o022)
            try:
                tuner_app._atomic_write(env, "ICECAST_PASS=y\n")
                fresh = Path(d) / "new.env"
                tuner_app._atomic_write(fresh, "A=1\n")
                shared = Path(d) / "am-compare-a.env"
                shared.write_text("SOURCE=dx-r2\n")
                os.chmod(shared, 0o644)
                tuner_app._atomic_write(shared, "SOURCE=hf-plus\n")
            finally:
                os.umask(old_umask)
            self.assertEqual(env.read_text(), "ICECAST_PASS=y\n")
            self.assertEqual(env.stat().st_mode & 0o777, 0o600)
            self.assertEqual(fresh.stat().st_mode & 0o777, 0o600)
            self.assertEqual(shared.stat().st_mode & 0o777, 0o644)

    def test_api_post_requires_json_content_type(self):
        r = self.client.post("/api/tune", data="freq=99.3",
                             content_type="application/x-www-form-urlencoded",
                             headers={"Origin": "http://localhost"},
                             environ_base=LAN)
        self.assertEqual(r.status_code, 415)

    def test_form_post_blocks_cross_origin_and_missing_origin(self):
        r = self.client.post("/tune", data={"freq": "99.3", "band": "fm"},
                             headers={"Origin": "https://evil.example"},
                             environ_base=LAN)
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/tune", data={"freq": "99.3", "band": "fm"},
                             environ_base=LAN)
        self.assertEqual(r.status_code, 403)
        r = self.client.post("/tune", data={"freq": "99.3", "band": "fm"},
                             headers={"Sec-Fetch-Site": "cross-site",
                                      "Origin": "http://localhost"},
                             environ_base=LAN)
        self.assertEqual(r.status_code, 403)

    def test_settings_validates_stream_url(self):
        for bad in ("javascript:alert(1)", "https://evil.example/a.mp3",
                    "//evil.example/a.mp3", "file:///etc/passwd"):
            r = self._post_form("/settings", {"stream_url": bad})
            self.assertEqual(r.status_code, 400, bad)
        for good in ("", "/fm.mp3", "https://icecast.rg2.io/fm.mp3",
                     "http://192.168.6.82:8000/fm.mp3"):
            r = self._post_form("/settings", {"stream_url": good})
            self.assertEqual(r.status_code, 302, good)

    # -- S-03: /api/scanner/<subpath> gateway hardening --
    def test_scanner_gateway_forwards_verified_identity_and_delete(self):
        fake = _FakeUpstream(200, b'{"ok":true}')
        with mock.patch.object(tuner_app.requests, "request", return_value=fake) as req:
            r = self.client.delete(
                "/api/scanner/archive/incidents/42",
                headers={
                    "X-Real-IP": "203.0.113.9",
                    "X-authentik-username": "admin",
                    "X-authentik-groups": "family|homelab-admin",
                    "Origin": "http://localhost",
                },
                environ_base={"REMOTE_ADDR": NPM},
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_data(), b'{"ok":true}')
        r.close()
        self.assertTrue(fake.closed)
        call_kw = req.call_args.kwargs
        self.assertEqual(call_kw["method"], "DELETE")
        self.assertEqual(call_kw["headers"]["X-Real-IP"], "203.0.113.9")
        self.assertEqual(call_kw["headers"]["X-authentik-username"], "admin")
        self.assertEqual(call_kw["headers"]["X-authentik-groups"], "family|homelab-admin")

    def test_scanner_gateway_strips_forged_headers_from_untrusted_peer(self):
        fake = _FakeUpstream(200, b"{}")
        with mock.patch.object(tuner_app.requests, "request", return_value=fake) as req:
            r = self.client.get(
                "/api/scanner/status",
                headers={
                    "X-Real-IP": "192.168.6.10",
                    "X-authentik-username": "root",
                    "X-authentik-groups": "homelab-admin",
                },
                environ_base={"REMOTE_ADDR": "192.168.5.99"},
            )
        self.assertEqual(r.status_code, 200)
        fwd = req.call_args.kwargs["headers"]
        self.assertEqual(fwd["X-Real-IP"], "192.168.5.99")
        self.assertNotIn("X-authentik-groups", fwd)
        self.assertNotIn("X-authentik-username", fwd)

    def test_scanner_gateway_blocks_traversal_and_unknown_roots(self):
        with mock.patch.object(tuner_app.requests, "request") as req:
            for bad in ("../etc/passwd", "status/../../secret", "unknown/foo", "archive\\x"):
                r = self.client.get(f"/api/scanner/{bad}", environ_base=LAN)
                self.assertEqual(r.status_code, 404, bad)
            req.assert_not_called()

    def test_scanner_gateway_supports_put(self):
        fake = _FakeUpstream(200, b'{"ok":true}')
        with mock.patch.object(tuner_app.requests, "request", return_value=fake) as req:
            r = self.client.put("/api/scanner/archive/tags", json={"a": 1},
                                headers={"Origin": "http://localhost"},
                                environ_base=LAN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(req.call_args.kwargs["method"], "PUT")
        self.assertEqual(req.call_args.kwargs["headers"]["X-Real-IP"], "192.168.6.50")


if __name__ == "__main__":
    unittest.main()
