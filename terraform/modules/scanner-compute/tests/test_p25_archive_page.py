"""Static checks on the timeline page: required ids exist, the script parses
(node --check), and it only calls relative /api/archive URLs."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "p25_archive.html"


class PageTest(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_narrow_transcript_grid(self):
        self.assertIn("@media(max-width:600px){.xl{grid-template-columns:4.6rem 1fr}.xl .tx{grid-column:1/-1}}", self.html)

    def test_required_ids(self):
        for i in ("tl", "q", "jump", "au", "xs", "keep", "results", "incidents", "keepdlg"):
            self.assertRegex(self.html, rf'id="{i}"', i)

    def test_title_and_dark_tokens(self):
        self.assertIn("<title>P25 Archive</title>", self.html)
        self.assertIn(":root{", self.html)

    def test_only_relative_api_urls(self):
        self.assertNotRegex(self.html, r"https?://[^\"' ]*/api/")
        self.assertIn("'/api/archive/", self.html)

    def test_keep_dialog_guards(self):
        """I6: a stale 'save' returnValue must not let Esc on a later dialog POST
        an incident; nothing keeps/POSTs from the incident view."""
        self.assertIn("$('keepdlg').returnValue='';$('keepdlg').showModal()", self.html)
        self.assertRegex(self.html, r"addEventListener\('close',function\(\)\{if\(\$\('keepdlg'\)"
                                    r"\.returnValue!=='save'\|\|!S\.sel\|\|S\.incident\)return;")
        self.assertIn("e.shiftKey&&x>LABEL_W&&!S.incident", self.html)
        self.assertIn("$('keep').disabled=!!S.incident||", self.html)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_script_parses(self):
        js = "\n".join(re.findall(r"<script>(.*?)</script>", self.html, re.S))
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_talkgroup_popover(self):
        for i in ("pop", "chips"):
            self.assertRegex(self.html, rf'id="{i}"', i)
        self.assertIn('src="/archive/tg_edit.js"', self.html)
        self.assertIn("function openPop(", self.html)
        self.assertIn("data-tg=", self.html)
        self.assertIn("TgEdit.open(", self.html)
        self.assertIn("function renderChips(", self.html)


if __name__ == "__main__":
    unittest.main()
