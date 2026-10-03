"""Static checks on /archive/talkgroups."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "p25_talkgroups.html"


class TgPageTest(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_structure(self):
        self.assertIn("<title>P25 Talkgroups</title>", self.html)
        for i in ("tabs", "v-unknown", "v-all", "v-radios", "v-export", "flt", "csvfile",
                  "syncnow", "commit", "rrstat"):
            self.assertRegex(self.html, rf'id="{i}"', i)
        self.assertIn('src="/archive/tg_edit.js"', self.html)
        self.assertIn('name="viewport"', self.html)

    def test_actions_present(self):
        for s in ("accept", "'inferred'", "'rr'", "export.csv?set=all", "export.csv?set=dirty",
                  "export.csv?set=diff", "radios/export.csv", "mark-submitted", "#tg="):
            self.assertIn(s, self.html, s)

    def test_only_relative_api_urls(self):
        self.assertNotRegex(self.html, r"https?://[^\"' ]*/api/")

    def test_fix_round_1(self):
        self.assertIn("data-notes", self.html)
        self.assertIn("hashchange", self.html)
        self.assertNotRegex(self.html, r"<a[^>]*>\s*<button")
        self.assertIn('class="btn" download', self.html)
        self.assertRegex(self.html, r'id="syncnow" disabled')

    def test_posts_send_content_types(self):
        posts = re.findall(r"method:'POST',headers:\{'Content-Type':([^}]*)\}", self.html)
        self.assertEqual(len(posts), 3)
        for p in posts:
            self.assertIn("'application/json'", p)
        self.assertIn("post('talkgroups/import',t,'text/csv')", self.html)

    def test_rr_sync_is_async(self):
        self.assertIn("sync started", self.html)
        self.assertIn("in_progress", self.html)
        self.assertRegex(self.html, r"setTimeout\(loadStatus,3000\)")
        self.assertRegex(self.html, r"disabled=!r\.configured\|\|r\.in_progress")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_script_parses(self):
        js = "\n".join(re.findall(r"<script>(.*?)</script>", self.html, re.S))
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
