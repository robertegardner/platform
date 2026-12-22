"""PR 4 security tests for radio (S-11 whisper_service, S-18 no changeme defaults)."""
import asyncio
import importlib.util
import inspect
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

MODULE_DIR = Path(__file__).resolve().parent.parent
APP_DIR = MODULE_DIR / "app"
PLATFORM_ROOT = MODULE_DIR.parents[2]


def _load_whisper_with_stubs():
    """Import whisper_service with lightweight stubs for optional GPU/ASGI deps."""
    stubs = {}

    if "fastapi" not in sys.modules:
        fa = types.ModuleType("fastapi")
        fa_resp = types.ModuleType("fastapi.responses")

        class _HTTPException(Exception):
            def __init__(self, status_code, detail=""):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        class _FastAPI:
            def __init__(self, lifespan=None):
                self.lifespan = lifespan
                self.middlewares = []
                self.routes = {}

            def middleware(self, kind):
                def deco(fn):
                    self.middlewares.append((kind, fn))
                    return fn
                return deco

            def get(self, path):
                return lambda fn: self.routes.setdefault(("GET", path), fn)

            def post(self, path):
                return lambda fn: self.routes.setdefault(("POST", path), fn)

        class _JSONResponse:
            def __init__(self, content, status_code=200):
                self.content = content
                self.status_code = status_code

        fa.FastAPI = _FastAPI
        fa.File = lambda default=None: default
        fa.HTTPException = _HTTPException
        fa.Request = object
        fa.UploadFile = object
        fa_resp.JSONResponse = _JSONResponse
        stubs["fastapi"] = fa
        stubs["fastapi.responses"] = fa_resp

    if "faster_whisper" not in sys.modules:
        fw = types.ModuleType("faster_whisper")
        fw.WhisperModel = mock.Mock()
        stubs["faster_whisper"] = fw

    for k, v in stubs.items():
        sys.modules[k] = v

    path = PLATFORM_ROOT / "tools" / "whisper-svc" / "whisper_service.py"
    spec = importlib.util.spec_from_file_location("whisper_service_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeReq:
    def __init__(self, path, headers=None):
        self.url = types.SimpleNamespace(path=path)
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}


class WhisperSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ws = _load_whisper_with_stubs()

    def test_require_token_rejects_missing_and_defaults(self):
        for bad in ("", "change-me", "changeme", "  "):
            with mock.patch.dict(os.environ, {"WHISPER_TOKEN": bad}, clear=False):
                with self.assertRaises(RuntimeError, msg=repr(bad)):
                    self.ws.require_token()
        with mock.patch.dict(os.environ, {"WHISPER_TOKEN": "s3cr3t-real-token"}, clear=False):
            self.assertEqual(self.ws.require_token(), "s3cr3t-real-token")

    def test_check_bearer_uses_constant_time_compare(self):
        with mock.patch.object(self.ws.hmac, "compare_digest", wraps=self.ws.hmac.compare_digest) as cd:
            self.assertTrue(self.ws._check_bearer("Bearer abc", "abc"))
            self.assertFalse(self.ws._check_bearer("Bearer abd", "abc"))
            self.assertEqual(cd.call_count, 2)

    def test_transcribe_is_sync_not_coroutine(self):
        self.assertFalse(inspect.iscoroutinefunction(self.ws.transcribe))

    def test_middleware_rejects_before_body_read(self):
        called = []

        async def call_next(_req):
            called.append(True)
            return types.SimpleNamespace(status_code=200)

        with mock.patch.dict(os.environ, {"WHISPER_TOKEN": "top-secret"}, clear=False):
            # /health bypasses auth
            r = asyncio.run(self.ws._auth_and_size_guard(_FakeReq("/health"), call_next))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(called), 1)

            # Missing/bad token rejected with 401 before call_next
            r = asyncio.run(self.ws._auth_and_size_guard(
                _FakeReq("/transcribe", {"Authorization": "Bearer wrong"}), call_next))
            self.assertEqual(r.status_code, 401)
            self.assertEqual(len(called), 1)

            # Oversized Content-Length rejected with 413 before call_next
            r = asyncio.run(self.ws._auth_and_size_guard(
                _FakeReq("/transcribe", {
                    "Authorization": "Bearer top-secret",
                    "Content-Length": str(self.ws.MAX_UPLOAD_BYTES + 1),
                }), call_next))
            self.assertEqual(r.status_code, 413)
            self.assertEqual(len(called), 1)

            # Valid auth + size proceeds
            r = asyncio.run(self.ws._auth_and_size_guard(
                _FakeReq("/transcribe", {
                    "Authorization": "Bearer top-secret",
                    "Content-Length": "1024",
                }), call_next))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(called), 2)

        # Unset/default token fails closed with 503
        with mock.patch.dict(os.environ, {"WHISPER_TOKEN": "change-me"}, clear=False):
            r = asyncio.run(self.ws._auth_and_size_guard(_FakeReq("/transcribe"), call_next))
            self.assertEqual(r.status_code, 503)


class IcecastDefaultsTest(unittest.TestCase):
    def test_no_changeme_default_in_app_or_hd_stream(self):
        app_src = (APP_DIR / "app.py").read_text()
        hd_src = (APP_DIR / "hd_stream.py").read_text()
        self.assertNotIn('"changeme"', app_src)
        self.assertNotIn('"changeme"', hd_src)
        self.assertIn('sys.exit("hd_stream: ICECAST_PASS is not set")', hd_src)


if __name__ == "__main__":
    unittest.main()
