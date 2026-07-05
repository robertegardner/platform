import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wxsat_notify  # noqa: E402


class NotifyTest(unittest.TestCase):
    def test_unconfigured_returns_false_no_raise(self):
        with mock.patch.dict(os.environ, {"NTFY_URL": "", "NTFY_TOPIC": ""}, clear=False):
            self.assertFalse(wxsat_notify.notify("pass", "t", "m"))

    def test_posts_to_topic_url(self):
        env = {"NTFY_URL": "https://ntfy.sh", "NTFY_TOPIC": "meteor-cape"}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch("wxsat_notify.urllib.request.urlopen") as uo:
            uo.return_value.__enter__ = lambda s: s
            uo.return_value.__exit__ = lambda *a: False
            ok = wxsat_notify.notify("decode", "Meteor decode", "M2-4 45deg", tags="satellite")
        self.assertTrue(ok)
        req = uo.call_args[0][0]
        self.assertEqual(req.full_url, "https://ntfy.sh/meteor-cape")
        self.assertEqual(req.data, b"M2-4 45deg")
        self.assertEqual(req.headers.get("Title"), "Meteor decode")
        self.assertEqual(req.headers.get("Tags"), "satellite")

    def test_trailing_slash_in_url_is_normalized(self):
        env = {"NTFY_URL": "https://ntfy.sh/", "NTFY_TOPIC": "x"}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch("wxsat_notify.urllib.request.urlopen") as uo:
            uo.return_value.__enter__ = lambda s: s
            uo.return_value.__exit__ = lambda *a: False
            wxsat_notify.notify("pass", "t", "m")
        self.assertEqual(uo.call_args[0][0].full_url, "https://ntfy.sh/x")

    def test_never_raises_on_network_error(self):
        env = {"NTFY_URL": "https://ntfy.sh", "NTFY_TOPIC": "x"}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch("wxsat_notify.urllib.request.urlopen", side_effect=OSError("boom")):
            self.assertFalse(wxsat_notify.notify("pass", "t", "m"))

    def _urlopen_ok(self, uo):
        uo.return_value.__enter__ = lambda s: s
        uo.return_value.__exit__ = lambda *a: False

    def test_attach_uploads_file_as_body_with_message_in_header(self):
        import pathlib
        import tempfile
        env = {"NTFY_URL": "https://ntfy.sh", "NTFY_TOPIC": "meteor-cape"}
        with tempfile.TemporaryDirectory() as td:
            img = pathlib.Path(td) / "MSU-MR-123.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch("wxsat_notify.urllib.request.urlopen") as uo:
                self._urlopen_ok(uo)
                ok = wxsat_notify.notify("decode", "Meteor decode: M2-4",
                                         "image - elev 89deg", tags="satellite",
                                         attach=str(img))
        self.assertTrue(ok)
        req = uo.call_args[0][0]
        # image bytes are the body; text moves to the Message header
        self.assertEqual(req.data, b"\x89PNG\r\n\x1a\nFAKE")
        self.assertEqual(req.headers.get("Filename"), "MSU-MR-123.png")
        self.assertEqual(req.headers.get("Message"), "image - elev 89deg")
        self.assertEqual(req.headers.get("Title"), "Meteor decode: M2-4")
        self.assertEqual(req.headers.get("Tags"), "satellite")

    def test_attach_missing_file_falls_back_to_text_body(self):
        env = {"NTFY_URL": "https://ntfy.sh", "NTFY_TOPIC": "x"}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch("wxsat_notify.urllib.request.urlopen") as uo:
            self._urlopen_ok(uo)
            ok = wxsat_notify.notify("decode", "t", "m", attach="/no/such/file.png")
        self.assertTrue(ok)
        req = uo.call_args[0][0]
        self.assertEqual(req.data, b"m")            # message stays the body
        self.assertIsNone(req.headers.get("Filename"))

    def test_attach_message_header_is_latin1_safe(self):
        """Non-ASCII in the message must not crash urllib's header encoding."""
        import pathlib
        import tempfile
        env = {"NTFY_URL": "https://ntfy.sh", "NTFY_TOPIC": "x"}
        with tempfile.TemporaryDirectory() as td:
            img = pathlib.Path(td) / "i.png"
            img.write_bytes(b"IMG")
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch("wxsat_notify.urllib.request.urlopen") as uo:
                self._urlopen_ok(uo)
                ok = wxsat_notify.notify("decode", "t", "image — elev 89°",
                                         attach=str(img))
        self.assertTrue(ok)
        req = uo.call_args[0][0]
        self.assertEqual(req.data, b"IMG")
        req.headers.get("Message").encode("latin-1")  # must not raise


if __name__ == "__main__":
    unittest.main()
