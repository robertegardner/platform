"""live_filter: the shared live talkgroup filter (spec 2026-10-07).
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import live_filter as lf  # noqa: E402


class AllowsTest(unittest.TestCase):
    def test_default_play_with_mute_override(self):
        f = lf.Filter("play", {5: "mute"})
        self.assertFalse(f.allows(5))
        self.assertTrue(f.allows(6))

    def test_default_mute_with_play_override(self):
        f = lf.Filter("mute", {5: "play"})
        self.assertTrue(f.allows(5))
        self.assertFalse(f.allows(6))

    def test_untagged_follows_default(self):
        self.assertTrue(lf.Filter("play").allows(None))
        self.assertFalse(lf.Filter("mute").allows(None))

    def test_string_tgid_matches_int_key(self):
        self.assertFalse(lf.Filter("play", {4237: "mute"}).allows("4237"))

    def test_garbage_tgid_treated_as_untagged(self):
        self.assertFalse(lf.Filter("mute").allows("abc"))


class ValidateTest(unittest.TestCase):
    def test_round_trip(self):
        f = lf.validate({"default": "mute", "tg": {"4237": "play", "12": "mute"}})
        self.assertEqual(f.default, "mute")
        self.assertEqual(f.tg, {4237: "play", 12: "mute"})
        self.assertEqual(f.to_dict()["tg"], {"12": "mute", "4237": "play"})

    def test_rejects(self):
        bad = [None, [], {"default": "loud"}, {"tg": []}, {"tg": {"0": "play"}},
               {"tg": {"65536": "play"}}, {"tg": {"x": "play"}}, {"tg": {"5": "on"}},
               {"tg": {str(i): "play" for i in range(1, 2002)}}]
        for d in bad:
            with self.assertRaises(lf.FilterError, msg=repr(d)[:60]):
                lf.validate(d)

    def test_missing_fields_default(self):
        f = lf.validate({})
        self.assertEqual((f.default, f.tg), ("play", {}))


class FileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "live_filter.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_is_play_all(self):
        f = lf.load(self.path)
        self.assertEqual((f.default, f.tg), ("play", {}))

    def test_corrupt_file_is_play_all(self):
        self.path.write_text("{nope")
        self.assertTrue(lf.load(self.path).allows(1))

    def test_save_is_atomic_and_stamped(self):
        lf.save(self.path, lf.Filter("mute", {7: "play"}), now=123.0)
        d = json.loads(self.path.read_text())
        self.assertEqual(d, {"default": "mute", "tg": {"7": "play"}, "updated": 123.0})
        self.assertEqual(os.listdir(self.tmp.name), ["live_filter.json"])   # no temp left
        self.assertEqual(lf.load(self.path).tg, {7: "play"})


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "live_filter.json"
        self.t = [0.0]
        self.w = lf.Watcher(self.path, period=1.0, clock=lambda: self.t[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_reloads_after_change_and_period(self):
        self.assertTrue(self.w.current().allows(5))
        lf.save(self.path, lf.Filter("play", {5: "mute"}))
        self.assertTrue(self.w.current().allows(5))        # within period: cached
        self.t[0] = 1.5
        self.assertFalse(self.w.current().allows(5))

    def test_deleted_or_garbled_file_falls_back_to_play_all(self):
        lf.save(self.path, lf.Filter("mute"))
        self.t[0] = 1.0
        self.assertFalse(self.w.current().allows(5))
        self.path.write_text("garbage")
        self.t[0] = 2.0
        self.assertTrue(self.w.current().allows(5))
        self.path.unlink()
        self.t[0] = 3.0
        self.assertTrue(self.w.current().allows(5))


if __name__ == "__main__":
    unittest.main()
