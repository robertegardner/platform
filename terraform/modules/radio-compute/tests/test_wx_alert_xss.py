"""XSS escaping regression tests for wx_alert.PAGE (S-09)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wx_alert  # noqa: E402


class WxAlertXssTest(unittest.TestCase):
    def test_esc_escapes_quotes_and_href_uses_safe_url(self):
        page = wx_alert.PAGE
        self.assertIn("replace(/[&<>\"']/g", page)
        self.assertIn("'&#39;'", page)
        self.assertIn("function safeUrl(", page)
        self.assertIn("esc(safeUrl(a.nws_url))", page)
        self.assertIn("esc(safeUrl(c.url))", page)


if __name__ == "__main__":
    unittest.main()
