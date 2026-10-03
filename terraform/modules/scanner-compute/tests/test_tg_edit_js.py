"""Static checks for tg_edit.js (shared edit dialog)."""
import shutil
import subprocess
import json
import unittest
from pathlib import Path

JS = Path(__file__).resolve().parent.parent / "tg_edit.js"

# Minimal DOM stub: open() -> fetch(detail) -> render(); print the dialog HTML.
HARNESS = r"""
const fs = require('fs');
function el(){return {style:{},value:'',textContent:'',className:'',disabled:false,
  addEventListener(){},focus(){},appendChild(){},querySelector(){return el()},close(){},showModal(){}}}
let dlg=null;
global.document={getElementById(){return dlg},createElement(t){const e=el();if(t==='dialog')dlg=e;return e},
  head:el(),body:el()};
global.window={};
const detail=JSON.parse(process.argv[2]);
global.fetch=()=>Promise.resolve({ok:true,json:()=>Promise.resolve(detail)});
eval(fs.readFileSync(process.argv[1],'utf8'));
window.TgEdit.open(detail.tgid);
setTimeout(()=>{process.stdout.write(dlg.innerHTML)},20);
"""


class EditJsTest(unittest.TestCase):
    def setUp(self):
        self.js = JS.read_text(encoding="utf-8")

    def test_api_surface(self):
        self.assertIn("window.TgEdit", self.js)
        for s in ("open:", "TAGS:", "'/api/archive/talkgroups/'", "Law Dispatch", "Fire-Tac",
                  "maxlength=\"32\"", "16"):
            self.assertIn(s, self.js, s)

    def test_save_sends_json_content_type(self):
        self.assertIn("method:'POST',headers:{'Content-Type':'application/json'}", self.js)

    def test_inferred_prefill(self):
        self.assertIn("replace(/\\?$/", self.js)
        self.assertIn("rr_mode", self.js)

    def test_no_absolute_api_urls(self):
        self.assertNotRegex(self.js, r"https?://[^\"' ]*/api/")

    def test_escapes_rr_values(self):
        self.assertIn("esc(", self.js)

    def _render(self, detail):
        base = {"tgid": 4241, "label": "x", "source": "none", "confidence": 0,
                "alpha_tag": "", "description": "", "category": "", "tag": "", "mode": "",
                "notes": "", "inferred": None}
        base.update(detail)
        r = subprocess.run(["node", "-e", HARNESS, str(JS), json.dumps(base)],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def _conf(self, detail):
        import re
        m = re.search(r'id="te-conf"[^>]*value="([^"]*)"', self._render(detail))
        self.assertIsNotNone(m)
        return m[1]

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_confidence_default_by_prefill_source(self):
        inf = {"alpha_tag": "Cape TG?", "description": "Cape (inferred)", "category": "Cape",
               "tag": ""}
        self.assertEqual(self._conf({"source": "rr", "label": "Cape Fire",
                                     "rr_alpha_tag": "Cape Fire", "inferred": inf}), "100")
        self.assertEqual(self._conf({"source": "inferred", "label": "Cape TG?",
                                     "inferred": inf}), "60")
        self.assertEqual(self._conf({"source": "user", "label": "Mine", "alpha_tag": "Mine",
                                     "confidence": 55, "rr_alpha_tag": "RR"}), "55")
        self.assertEqual(self._conf({"source": "none", "label": "TG 4241"}), "100")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_parses(self):
        r = subprocess.run(["node", "--check", str(JS)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
