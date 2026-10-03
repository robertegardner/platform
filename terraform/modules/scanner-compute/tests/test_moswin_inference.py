"""moswin_inference: TG prefix/suffix, RID blocks, mismatch."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import moswin_inference as mi  # noqa: E402


class TgTest(unittest.TestCase):
    def test_county_and_role(self):
        r = mi.infer_tg(4203)
        self.assertEqual(r["county"], "Cape Girardeau")
        self.assertEqual(r["alpha_tag"], "Cape Sher Disp?")
        self.assertEqual(r["confidence"], 40)
        self.assertEqual(r["tag"], "Law Dispatch")
        self.assertEqual(r["category"], "Cape Girardeau County")
        self.assertIn("(inferred)", r["description"])
        self.assertFalse(r["statewide"])

    def test_unknown_suffix_is_county_only(self):
        r = mi.infer_tg(4241)
        self.assertEqual((r["alpha_tag"], r["confidence"]), ("Cape TG?", 35))

    def test_five_digit_prefix(self):
        self.assertEqual(mi.infer_tg(26903)["county"], "Greene")

    def test_7203_is_ste_genevieve(self):
        # 7203 is prefix 72, which is only Ste. Genevieve (no real collision)
        r = mi.infer_tg(7203)
        self.assertEqual(r["county"], "Ste. Genevieve")
        self.assertEqual(r["confidence"], 40)
        self.assertEqual(set(mi.tg_counties(7203)), {"Ste. Genevieve"})

    def test_collision_with_mock(self):
        # Test multi-county collision behavior via mocking
        with mock.patch.dict(mi._TG, {72: ["Ste. Genevieve", "St. Louis City"]}):
            r = mi.infer_tg(7203)
            self.assertEqual(r["county"], "Ste. Genevieve/St. Louis City")
            self.assertEqual(r["confidence"], 25)
            self.assertEqual(set(mi.tg_counties(7203)), {"Ste. Genevieve", "St. Louis City"})

    def test_statewide(self):
        for t in (55, 57, 3412, 3525):
            r = mi.infer_tg(t)
            self.assertTrue(r["statewide"], t)
            self.assertEqual((r["alpha_tag"], r["confidence"], r["county"]),
                             ("Statewide/Reg ?", 30, None))
        self.assertIsNone(mi.infer_tg(0))

    def test_alpha_never_exceeds_16_and_keeps_question_mark(self):
        for t in list(range(4000, 7900, 7)) + list(range(24000, 31500, 37)):
            r = mi.infer_tg(t)
            self.assertLessEqual(len(r["alpha_tag"]), 16, t)
            self.assertTrue(r["alpha_tag"].endswith("?"), t)


class RidTest(unittest.TestCase):
    def test_blocks(self):
        self.assertEqual(mi.county_for_rid(88124), "Cape Girardeau")
        self.assertEqual(mi.county_for_rid(919996), "Cape Girardeau")
        self.assertEqual(mi.county_for_rid(99556), "Scott")
        self.assertEqual(mi.county_for_rid(6800), "Washington")
        self.assertIsNone(mi.county_for_rid(4998))

    def test_shared_block_joins_names(self):
        self.assertEqual(mi.county_for_rid(150), "Perry/Washington")       # 1xx
        self.assertEqual(mi.county_for_rid(1154123), "Miller/Morgan")       # 1154xxx

    def test_narrowest_block_wins(self):
        # 1036 literal (Callaway) vs 1036xxx (Wright) don't overlap; 919xxx beats nothing else
        self.assertEqual(mi.county_for_rid(1036), "Callaway")
        self.assertEqual(mi.county_for_rid(1036500), "Wright")


class MismatchTest(unittest.TestCase):
    def test_match_is_none(self):
        self.assertIsNone(mi.mismatch(4241, {88124: 59, 88094: 56}))

    def test_other_county_majority(self):
        m = mi.mismatch(4241, {99556: 30, 88124: 10})
        self.assertEqual((m["expected"], m["observed"]), ("Cape Girardeau", "Scott"))
        self.assertAlmostEqual(m["share"], 0.75)

    def test_needs_five_known_hits(self):
        self.assertIsNone(mi.mismatch(4241, {99556: 4}))

    def test_unknown_rids_ignored(self):
        self.assertIsNone(mi.mismatch(4241, {4998: 100, 88124: 5}))

    def test_statewide_exempt(self):
        self.assertIsNone(mi.mismatch(55, {99556: 50}))

    def test_collision_either_county_ok(self):
        # When a TG is a collision, RIDs from either county should not trigger a mismatch
        with mock.patch.dict(mi._TG, {72: ["Ste. Genevieve", "St. Louis City"]}):
            self.assertIsNone(mi.mismatch(7203, {82001: 20}))       # Ste. Genevieve RID


if __name__ == "__main__":
    unittest.main()
