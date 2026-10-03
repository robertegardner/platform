"""tg_overrides: CSV store, validation, TSV migration."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tg_overrides as to  # noqa: E402


class OverrideFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "ov.csv")
        self.ov = to.OverrideFile(self.path, to.TG_FIELDS)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_is_empty(self):
        self.assertFalse(self.ov.exists())
        self.assertEqual(self.ov.load(), {})

    def test_sorted_stable_write(self):
        self.ov.upsert(6103, {"alpha_tag": "Perry SO"})
        self.ov.upsert(4229, {"alpha_tag": "Jackson PD", "confidence": "100"})
        text = Path(self.path).read_text()
        self.assertEqual(text.splitlines()[0],
                         "tgid,alpha_tag,description,category,tag,mode,confidence,notes")
        self.assertTrue(text.splitlines()[1].startswith("4229,Jackson PD"))
        self.assertTrue(text.splitlines()[2].startswith("6103,Perry SO"))
        self.assertNotIn("\r", text)

    def test_hand_edit_reload(self):
        self.ov.upsert(4229, {"alpha_tag": "Jackson PD"})
        self.assertEqual(self.ov.load()[4229]["alpha_tag"], "Jackson PD")
        time.sleep(0.01)
        Path(self.path).write_text(
            "tgid,alpha_tag,description,category,tag,mode,confidence,notes\n4229,JPD,,,,,,\n")
        os.utime(self.path, ns=(time.time_ns(), time.time_ns() + 1_000_000))
        self.assertEqual(self.ov.load()[4229]["alpha_tag"], "JPD")

    def test_tolerant_load(self):
        Path(self.path).write_text(
            "﻿tgid,alpha_tag,description,category,tag,mode,confidence,notes,extra\n"
            "\n4229,Jackson PD,,,,,,,x\nabc,Bad,,,,,,\n4237,Sheriff,,,,,\n")
        rows = self.ov.load()
        self.assertEqual(sorted(rows), [4229, 4237])
        self.assertEqual(rows[4237]["notes"], "")

    def test_delete(self):
        self.ov.upsert(1, {"alpha_tag": "x"})
        self.assertTrue(self.ov.delete(1))
        self.assertFalse(self.ov.delete(1))
        self.assertEqual(self.ov.load(), {})

    def test_load_returns_copy(self):
        self.ov.upsert(1, {"alpha_tag": "x"})
        self.ov.load()[1]["alpha_tag"] = "mutated"
        self.assertEqual(self.ov.load()[1]["alpha_tag"], "x")

    def test_unicode_digit_key_skipped(self):
        # Unicode digits (e.g., "²") should be skipped, not crash
        Path(self.path).write_text(
            "tgid,alpha_tag,description,category,tag,mode,confidence,notes\n"
            "4229,Jackson PD,,,,,\n"
            "²,SuperScript,,,,,\n"
            "4237,Sheriff,,,,,\n")
        rows = self.ov.load()
        self.assertEqual(sorted(rows), [4229, 4237])

    def test_latin1_byte_in_row(self):
        # Latin-1 byte (e.g., é = b"\xe9") should load with replacement, not crash
        # Write bytes directly with Latin-1 encoding
        content = "tgid,alpha_tag,description,category,tag,mode,confidence,notes\n4229,Caf\xe9,,,,,\n4237,Sheriff,,,,,\n"
        Path(self.path).write_bytes(content.encode("latin-1"))
        rows = self.ov.load()
        self.assertEqual(sorted(rows), [4229, 4237])
        self.assertEqual(rows[4237]["alpha_tag"], "Sheriff")

    def test_read_oserror_returns_cache(self):
        # First successful load, then patch _read to raise OSError
        self.ov.upsert(4229, {"alpha_tag": "Jackson PD"})
        cached = self.ov.load()
        self.assertEqual(cached[4229]["alpha_tag"], "Jackson PD")

        # Patch _read to raise OSError
        original_read = self.ov._read
        def raise_oserror():
            raise OSError("Simulated read error")
        self.ov._read = raise_oserror

        # Update mtime to force a re-read attempt
        os.utime(self.path, ns=(time.time_ns(), time.time_ns() + 1_000_000))

        # load() should return cached rows without updating mtime
        rows = self.ov.load()
        self.assertEqual(rows[4229]["alpha_tag"], "Jackson PD")


    HDR = "tgid,alpha_tag,description,category,tag,mode,confidence,notes\n"

    def _bump(self):
        os.utime(self.path, ns=(time.time_ns(), time.time_ns() + 1_000_000_000))

    def test_partial_parse_marks_unsafe_and_blocks_writes(self):
        Path(self.path).write_text(self.HDR + "4229,Jackson PD,,,,,,\n"
                                   "4237,\"" + "x" * 200_000 + "\",,,,,,\n4241,Lost,,,,,,\n")
        with patch("builtins.print") as pr:
            rows = self.ov.load()
        self.assertEqual(sorted(rows), [4229])                  # parsed rows still readable
        self.assertTrue(any("failed to parse" in str(c.args[0]) for c in pr.call_args_list))
        msg = "overrides file failed to parse — fix it by hand before saving"
        for fn in (lambda: self.ov.upsert(1, {"alpha_tag": "x"}),
                   lambda: self.ov.delete(4229),
                   lambda: self.ov.write_all({})):
            with self.assertRaises(ValueError) as cm:
                fn()
            self.assertEqual(str(cm.exception), msg)
        self.assertIn("4241,Lost", Path(self.path).read_text())   # file untouched
        Path(self.path).write_text(self.HDR + "4229,Jackson PD,,,,,,\n")
        self._bump()
        self.ov.upsert(1, {"alpha_tag": "x"})                    # clean again -> writable
        self.assertEqual(sorted(self.ov.load()), [1, 4229])

    def test_out_of_range_keys_skipped(self):
        Path(self.path).write_text(self.HDR + "0,Zero,,,,,,\n65535,Max,,,,,,\n65536,Over,,,,,,\n")
        self.assertEqual(sorted(self.ov.load()), [65535])
        rp = os.path.join(self.tmp.name, "rid.csv")
        Path(rp).write_text("rid,label,notes\n0,z,\n16777215,max,\n16777216,over,\n")
        self.assertEqual(sorted(to.OverrideFile(rp, to.RID_FIELDS).load()), [16777215])


class ValidateTest(unittest.TestCase):
    def test_clean(self):
        v = to.validate_tg({"alpha_tag": " Jackson PD ", "mode": "de", "confidence": 80,
                            "notes": None, "bogus": 1})
        self.assertEqual(v["alpha_tag"], "Jackson PD")
        self.assertEqual((v["mode"], v["confidence"], v["notes"]), ("DE", "80", ""))
        self.assertNotIn("bogus", v)

    def test_errors(self):
        for bad in ({"alpha_tag": ""}, {"alpha_tag": "x" * 33}, {"alpha_tag": "a", "mode": "Q"},
                    {"alpha_tag": "a", "confidence": "101"}, {"alpha_tag": "a", "confidence": "hi"},
                    {"alpha_tag": "a,\nb"}):
            with self.assertRaises(ValueError, msg=bad):
                to.validate_tg(bad)


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tsv = os.path.join(self.tmp.name, "tags.tsv")
        self.ov = to.OverrideFile(os.path.join(self.tmp.name, "ov.csv"), to.TG_FIELDS)

    def tearDown(self):
        self.tmp.cleanup()

    def test_splits_group(self):
        Path(self.tsv).write_text("# comment\n4229\tJackson PD (Police)\n"
                                  "4237\tSheriff / Law Disp (Police)\n4242\tFire Paging\n")
        self.assertEqual(to.migrate_tags_tsv(self.tsv, self.ov), 3)
        rows = self.ov.load()
        self.assertEqual(rows[4229]["alpha_tag"], "Jackson PD")
        self.assertEqual(rows[4229]["category"], "Police")
        self.assertEqual(rows[4229]["confidence"], "100")
        self.assertEqual(rows[4237]["alpha_tag"], "Sheriff / Law Disp")
        self.assertEqual(rows[4242]["category"], "")

    def test_skips_published_non_user_rows(self):
        Path(self.tsv).write_text("4229\tJackson PD\tuser\n4241\tCape TG?\tinferred\n4203\tX\trr\n")
        self.assertEqual(to.migrate_tags_tsv(self.tsv, self.ov), 1)
        self.assertEqual(list(self.ov.load()), [4229])

    def test_runs_once(self):
        Path(self.tsv).write_text("4229\tJackson PD (Police)\n")
        to.migrate_tags_tsv(self.tsv, self.ov)
        self.assertIsNone(to.migrate_tags_tsv(self.tsv, self.ov))

    def test_missing_tsv_creates_empty_file(self):
        self.assertEqual(to.migrate_tags_tsv(self.tsv, self.ov), 0)
        self.assertTrue(self.ov.exists())

    def test_non_utf8_tsv_does_not_raise(self):
        # Latin-1 encoded TSV should not raise; invalid bytes are replaced
        content = "4229\tCaf\xe9 (Police)\n4237\tSheriff\n"
        Path(self.tsv).write_bytes(content.encode("latin-1"))
        result = to.migrate_tags_tsv(self.tsv, self.ov)
        self.assertEqual(result, 2)
        rows = self.ov.load()
        self.assertEqual(sorted(rows), [4229, 4237])

    def test_empty_alpha_tsv_row_skipped(self):
        # Rows with only a category in parentheses (empty alpha) should be skipped
        Path(self.tsv).write_text("4229\tJackson PD (Police)\n"
                                  "4241\t(Police)\n"
                                  "4237\tSheriff\n")
        self.assertEqual(to.migrate_tags_tsv(self.tsv, self.ov), 2)
        rows = self.ov.load()
        self.assertEqual(sorted(rows), [4229, 4237])


if __name__ == "__main__":
    unittest.main()
