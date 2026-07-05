import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wxsat_live  # noqa: E402


class ParseDecodeProgressTest(unittest.TestCase):
    def _log(self, text):
        d = tempfile.mkdtemp()
        p = Path(d) / "capture.log"
        p.write_text(text)
        return p

    def test_scrapes_latest_progress_pct(self):
        log = self._log(
            "[12:00:00] (I) Progress 17.900000%\n"
            '{ "deframer_state": "NOSYNC", "viterbi_state": "NOSYNC", "viterbi_ber": 0.4 }\n'
            "[12:01:00] (I) Progress 63.600000%\n"
        )
        out = wxsat_live._parse_decode(log)
        self.assertEqual(out["decode_pct"], 63.6)

    def test_progress_and_sync_coexist(self):
        log = self._log(
            "[12:02:00] (I) Progress 42.000000%\n"
            '"deframer_state": "SYNCED"\n'
            '"viterbi_state": "SYNCED"\n'
        )
        out = wxsat_live._parse_decode(log)
        self.assertEqual(out["decode_pct"], 42.0)
        self.assertEqual(out["deframer"], "SYNC")
        self.assertEqual(out["viterbi"], "SYNCED")

    def test_no_progress_line_stays_none(self):
        out = wxsat_live._parse_decode(self._log('"deframer_state": "NOSYNC"\n'))
        self.assertIsNone(out["decode_pct"])

    def test_ignores_inf_and_nan_progress(self):
        # GOES-style live logs emit Progress inf%/nan%; offline decode gives real %.
        out = wxsat_live._parse_decode(self._log("Progress inf%\nProgress nan%\n"))
        self.assertIsNone(out["decode_pct"])

    def test_finds_progress_behind_large_trailing_output(self):
        # SatDump emits only a few Progress lines early, then lots of sync-state
        # JSON in the tail. A small tail-only read misses the Progress entirely.
        trailing = '{ "deframer_state": "NOSYNC", "viterbi_ber": 0.4 }\n' * 800  # ~40 KB
        out = wxsat_live._parse_decode(self._log(
            "(I) Progress 55.500000%, SNR : 0.0dB\n" + trailing))
        self.assertEqual(out["decode_pct"], 55.5)


class MaxElevTest(unittest.TestCase):
    def test_env_value_wins(self):
        self.assertEqual(wxsat_live._max_elev("41.66", [(0, 12.0)]), 41.7)

    def test_falls_back_to_arc(self):
        self.assertEqual(wxsat_live._max_elev("", [(0, 3.0), (1, 17.2), (2, 8.0)]), 17.2)

    def test_none_when_nothing_known(self):
        self.assertIsNone(wxsat_live._max_elev(None, []))

    def test_garbage_env_falls_back(self):
        self.assertEqual(wxsat_live._max_elev("n/a", [(0, 9.9)]), 9.9)


if __name__ == "__main__":
    unittest.main()
