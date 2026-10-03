"""Static checks for tg_edit.js (shared edit dialog)."""
import shutil
import subprocess
import unittest
from pathlib import Path

JS = Path(__file__).resolve().parent.parent / "tg_edit.js"


class EditJsTest(unittest.TestCase):
    def setUp(self):
        self.js = JS.read_text(encoding="utf-8")

    def test_api_surface(self):
        self.assertIn("window.TgEdit", self.js)
        for s in ("open:", "TAGS:", "'/api/archive/talkgroups/'", "Law Dispatch", "Fire-Tac",
                  "maxlength=\"32\"", "16"):
            self.assertIn(s, self.js, s)

    def test_inferred_prefill(self):
        self.assertIn("replace(/\\?$/", self.js)
        self.assertIn("rr_mode", self.js)

    def test_no_absolute_api_urls(self):
        self.assertNotRegex(self.js, r"https?://[^\"' ]*/api/")

    def test_escapes_rr_values(self):
        self.assertIn("esc(", self.js)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_parses(self):
        r = subprocess.run(["node", "--check", str(JS)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
