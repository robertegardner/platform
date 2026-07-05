import os
import sys
import types
import unittest
from unittest import mock

# wxsat_scheduler -> wxsat_predict imports pyorbital at module load; it is not
# needed for record_outcome. Stub it so the test runs without the dep.
_po = sys.modules.setdefault("pyorbital", types.ModuleType("pyorbital"))
_po_orb = sys.modules.setdefault("pyorbital.orbital", types.ModuleType("pyorbital.orbital"))
_po_orb.Orbital = object
_po.orbital = _po_orb

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wxsat_scheduler as sched  # noqa: E402


def _pass(**kw):
    p = {"satellite": "METEOR-M2 4", "norad": 59051, "aos_unix": 1000,
         "los_unix": 1600, "max_elev": 89, "duration_min": 10,
         "aos_iso": "2026-07-05T18:34Z"}
    p.update(kw)
    return p


class RecordOutcomeNotifyTest(unittest.TestCase):
    def setUp(self):
        mock.patch.object(sched, "_load_index", return_value=[]).start()
        mock.patch.object(sched, "_save_index").start()
        self.notify = mock.patch.object(sched.wxsat_notify, "notify").start()
        self.addCleanup(mock.patch.stopall)

    def test_failed_low_pass_is_silent(self):
        # sub-threshold passes reliably NOSYNC here -> no noise
        sched.record_outcome(_pass(max_elev=11), "failed",
                             reason="no image", outdir="20260705T000000Z")
        self.notify.assert_not_called()

    def test_failed_high_pass_alerts(self):
        # a >=30deg pass that failed SHOULD have worked -> surface it
        sched.record_outcome(_pass(max_elev=45), "failed",
                             reason="Pi capture: dongle wedged",
                             outdir="20260705T000000Z")
        self.notify.assert_called_once()
        kwargs = self.notify.call_args.kwargs
        self.assertEqual(kwargs.get("tags"), "warning")
        self.assertEqual(kwargs.get("priority"), "high")
        self.assertIsNone(kwargs.get("attach"))
        message = self.notify.call_args.args[2]
        self.assertIn("45deg", message)
        message.encode("ascii")  # no attach here, but stay consistent

    def test_failed_at_threshold_30_alerts(self):
        sched.record_outcome(_pass(max_elev=30), "failed", reason="x",
                             outdir="20260705T000000Z")
        self.notify.assert_called_once()

    def test_would_capture_is_silent(self):
        sched.record_outcome(_pass(), "would_capture")
        self.notify.assert_not_called()

    def test_image_outcome_notifies_with_attachment(self):
        rel = "20260705T183400Z/IMAGES/MSU-MR-123.png"
        sched.record_outcome(_pass(), "image", image=rel, thumb=rel,
                             outdir="20260705T183400Z")
        self.notify.assert_called_once()
        kwargs = self.notify.call_args.kwargs
        self.assertEqual(kwargs.get("attach"), str(sched.WXSAT_DIR / rel))
        self.assertEqual(kwargs.get("priority"), "default")
        self.assertEqual(kwargs.get("tags"), "satellite")

    def test_image_message_is_ascii(self):
        # message rides in an HTTP header when attached -> keep it ASCII
        sched.record_outcome(_pass(), "image", image="d/IMAGES/x.png", outdir="d")
        message = self.notify.call_args.args[2]
        message.encode("ascii")  # must not raise


if __name__ == "__main__":
    unittest.main()
