import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wxsat_sync  # noqa: E402


class LedgerTest(unittest.TestCase):
    """The processed-captures ledger lives OUTSIDE the pass dirs, so manually
    deleting a failed pass (products, decode.done and all) must NOT look like
    'never seen this capture' — the Pi retains sources for 72 h and every
    deleted pass used to resurrect (re-pull + re-decode) on the next tick."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._dir = wxsat_sync.WXSAT_DIR
        self._ledger = wxsat_sync.LEDGER_PATH
        wxsat_sync.WXSAT_DIR = self.tmp
        wxsat_sync.LEDGER_PATH = self.tmp / "decode.ledger"

    def tearDown(self):
        wxsat_sync.WXSAT_DIR = self._dir
        wxsat_sync.LEDGER_PATH = self._ledger

    def _local_done(self, name):
        d = self.tmp / name
        d.mkdir()
        (d / "decode.done").touch()

    def test_read_missing_ledger_is_empty(self):
        self.assertEqual(wxsat_sync.read_ledger(), set())

    def test_roundtrip(self):
        wxsat_sync.write_ledger({"b", "a"})
        self.assertEqual(wxsat_sync.read_ledger(), {"a", "b"})

    def test_deleted_pass_dir_does_not_resurrect(self):
        # THE bug: name is on the Pi, ledger remembers it, local dir deleted.
        wxsat_sync.write_ledger({"20260704T183333Z"})
        todo, ledger = wxsat_sync.select_todo(
            ["20260704T183333Z"], wxsat_sync.read_ledger())
        self.assertEqual(todo, [])
        self.assertEqual(ledger, {"20260704T183333Z"})

    def test_heals_from_local_decode_done(self):
        # Migration: dirs finished under the old marker-only scheme join the
        # ledger without re-decoding.
        self._local_done("20260705T020604Z")
        todo, ledger = wxsat_sync.select_todo(["20260705T020604Z"], set())
        self.assertEqual(todo, [])
        self.assertEqual(ledger, {"20260705T020604Z"})

    def test_prunes_names_gone_from_pi(self):
        # Once the Pi's own 72 h prune drops a capture, the ledger forgets it
        # too (bounded growth).
        todo, ledger = wxsat_sync.select_todo(["new1"], {"ancient"})
        self.assertEqual(todo, ["new1"])
        self.assertEqual(ledger, set())

    def test_new_capture_is_todo(self):
        self._local_done("olddone")
        todo, ledger = wxsat_sync.select_todo(["olddone", "fresh"], set())
        self.assertEqual(todo, ["fresh"])
        self.assertEqual(ledger, {"olddone"})


class MaxElevEnvTest(unittest.TestCase):
    def test_decode_env_carries_max_elev(self):
        env = wxsat_sync.decode_env({"max_elev": 41.7, "samplerate": 250000})
        self.assertEqual(env["WXSAT_MAXEL"], "41.7")

    def test_decode_env_blank_when_unknown(self):
        env = wxsat_sync.decode_env({})
        self.assertEqual(env["WXSAT_MAXEL"], "")


if __name__ == "__main__":
    unittest.main()
