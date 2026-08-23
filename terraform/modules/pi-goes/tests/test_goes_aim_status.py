import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import goes_aim  # noqa: E402


class SdrOnBusTest(unittest.TestCase):
    def _sysfs(self, serials):
        """Build a fake /sys/bus/usb/devices tree; returns its root."""
        root = tempfile.mkdtemp()
        for i, s in enumerate(serials):
            d = os.path.join(root, f"1-1.{i}")
            os.makedirs(d)
            with open(os.path.join(d, "serial"), "w") as f:
                f.write(s + "\n")
        # a device with no serial attribute (hubs look like this)
        os.makedirs(os.path.join(root, "usb1"))
        return root

    def test_present_serial_found(self):
        root = self._sysfs(["47360874", "0000001"])
        self.assertTrue(goes_aim.sdr_on_bus("47360874", sysfs_root=root))

    def test_absent_serial_not_found(self):
        root = self._sysfs(["0000001"])
        self.assertFalse(goes_aim.sdr_on_bus("47360874", sysfs_root=root))

    def test_missing_sysfs_root_is_not_present(self):
        self.assertFalse(goes_aim.sdr_on_bus("47360874", sysfs_root="/nonexistent-sysfs"))


class ClassifyReceiverTest(unittest.TestCase):
    def test_satdump_ok_is_decoding(self):
        self.assertEqual(goes_aim.classify_receiver({"ok": True}, sdr_present=True), "decoding")

    def test_satdump_down_dongle_present_is_receiver_down(self):
        self.assertEqual(
            goes_aim.classify_receiver({"ok": False, "error": "refused"}, sdr_present=True),
            "receiver-down",
        )

    def test_satdump_down_dongle_absent_is_no_sdr(self):
        self.assertEqual(
            goes_aim.classify_receiver({"ok": False, "error": "refused"}, sdr_present=False),
            "no-sdr",
        )


if __name__ == "__main__":
    unittest.main()
