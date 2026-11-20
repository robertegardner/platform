"""Tests for the orphaned-/dev/bus/usb check in indoor_sdr_watch.py.

Background (2026-09-06): an xhci unbind/rebind on the beelink HOST deletes and
recreates devtmpfs /dev/bus/usb; the privileged LXC's bind mount keeps the
dead inode, so sysfs still lists every dongle but no node can be opened.
NWR001 + DAVIS1 were dark 12 days with nothing on this box saying why.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import indoor_sdr_watch as w  # noqa: E402


class FakeTree:
    """A sysfs + /dev/bus/usb pair under a temp dir."""

    def __init__(self):
        self.root = tempfile.mkdtemp()
        self.sysfs = os.path.join(self.root, "sys")
        self.devroot = os.path.join(self.root, "dev", "bus", "usb")
        self.mountinfo = os.path.join(self.root, "mountinfo")
        os.makedirs(self.sysfs)
        os.makedirs(self.devroot)
        self.write_mountinfo(deleted=False)

    def add_device(self, name, serial, bus, dev, with_node=True):
        d = os.path.join(self.sysfs, name)
        os.makedirs(d)
        for k, v in (("serial", serial), ("busnum", bus), ("devnum", dev)):
            with open(os.path.join(d, k), "w") as fh:
                fh.write(f"{v}\n")
        if with_node:
            bdir = os.path.join(self.devroot, f"{int(bus):03d}")
            os.makedirs(bdir, exist_ok=True)
            open(os.path.join(bdir, f"{int(dev):03d}"), "w").close()

    def write_mountinfo(self, deleted):
        src = "/bus/usb//deleted" if deleted else "/bus/usb"
        with open(self.mountinfo, "w") as fh:
            fh.write("1467 1466 0:174 / /dev rw,relatime - tmpfs none rw\n")
            fh.write(f"1479 1467 0:7 {src} /dev/bus/usb rw,nosuid,relatime "
                     "shared:1438 master:2 - devtmpfs udev rw\n")

    def cleanup(self):
        shutil.rmtree(self.root)


class OrphanCheckTest(unittest.TestCase):
    def setUp(self):
        self.t = FakeTree()
        self.patches = [
            mock.patch.object(w, "SYSFS_USB", self.t.sysfs),
            mock.patch.object(w, "DEV_BUS_USB", self.t.devroot),
            mock.patch.object(w, "MOUNTINFO", self.t.mountinfo),
        ]
        for p in self.patches:
            p.start()
        self.serials = ["NWR001", "DAVIS1"]

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.t.cleanup()

    def test_healthy_when_every_sysfs_device_has_a_node(self):
        self.t.add_device("1-3", "NWR001", 1, 26)
        self.t.add_device("1-1", "DAVIS1", 1, 2)
        self.assertEqual(w.orphaned_usb_devices(self.serials), [])

    def test_orphaned_when_sysfs_lists_device_but_node_missing(self):
        self.t.add_device("1-3", "NWR001", 1, 26, with_node=False)
        self.t.add_device("1-1", "DAVIS1", 1, 2, with_node=False)
        got = w.orphaned_usb_devices(self.serials)
        self.assertEqual(sorted(s for s, _ in got), ["DAVIS1", "NWR001"])
        self.assertIn("001/026", [p for _, p in got])

    def test_unplugged_device_is_not_orphaned(self):
        # Not in sysfs at all = replug problem, a different alarm, not this one.
        self.t.add_device("1-1", "DAVIS1", 1, 2)
        self.assertEqual(w.orphaned_usb_devices(self.serials), [])

    def test_mount_is_dead_reads_mountinfo(self):
        self.assertFalse(w.usb_mount_is_dead())
        self.t.write_mountinfo(deleted=True)
        self.assertTrue(w.usb_mount_is_dead())


class AlertFlowTest(unittest.TestCase):
    """First detection pushes once, reminders every REMIND_RUNS, recovery once."""

    def setUp(self):
        self.pushes = []
        self.patches = [
            mock.patch.object(w, "push_crit",
                              lambda title, body, priority="high":
                              self.pushes.append((title, body, priority))),
            mock.patch.object(w, "REMIND_RUNS", 3),
            mock.patch.object(w, "usb_mount_is_dead", lambda: True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def run_check(self, state, orphans):
        with mock.patch.object(w, "orphaned_usb_devices", lambda serials: orphans):
            w.check_usb_nodes(state, ["NWR001"])
        return state

    def test_first_detection_pushes_and_marks_state(self):
        st = self.run_check({}, [("NWR001", "001/026")])
        self.assertEqual(len(self.pushes), 1)
        title, body, prio = self.pushes[0]
        self.assertIn("NWR001", body)
        self.assertIn("pct reboot", body)      # the fix, in the notification
        self.assertEqual(prio, "urgent")
        self.assertEqual(st["_usb_nodes"]["runs"], 1)

    def test_no_repeat_until_reminder_interval(self):
        st = self.run_check({}, [("NWR001", "001/026")])
        self.run_check(st, [("NWR001", "001/026")])
        self.assertEqual(len(self.pushes), 1)
        self.run_check(st, [("NWR001", "001/026")])   # run 3 -> reminder
        self.assertEqual(len(self.pushes), 2)
        self.assertIn("still", self.pushes[1][1])

    def test_recovery_pushes_once_and_clears(self):
        st = self.run_check({}, [("NWR001", "001/026")])
        self.run_check(st, [])
        self.assertEqual(len(self.pushes), 2)
        self.assertIn("recovered", self.pushes[1][0].lower())
        self.assertNotIn("_usb_nodes", st)
        self.run_check(st, [])                        # healthy -> silent
        self.assertEqual(len(self.pushes), 2)

    def test_healthy_from_the_start_is_silent(self):
        st = self.run_check({}, [])
        self.assertEqual(self.pushes, [])
        self.assertNotIn("_usb_nodes", st)


class PushTest(unittest.TestCase):
    def test_push_is_noop_without_url_or_topic(self):
        with mock.patch.object(w, "NTFY_URL", ""), \
             mock.patch("urllib.request.urlopen") as uo:
            self.assertFalse(w.push_crit("t", "b"))
            uo.assert_not_called()

    def test_push_posts_headers_to_topic(self):
        with mock.patch.object(w, "NTFY_URL", "https://ntfy.example"), \
             mock.patch.object(w, "CRIT_TOPIC", "sdr-critical"), \
             mock.patch("urllib.request.urlopen") as uo:
            uo.return_value.__enter__ = lambda s: s
            uo.return_value.__exit__ = lambda s, *a: False
            self.assertTrue(w.push_crit("Title", "Body", priority="urgent"))
            req = uo.call_args[0][0]
            self.assertEqual(req.full_url, "https://ntfy.example/sdr-critical")
            self.assertEqual(req.get_header("Title"), "Title")
            self.assertEqual(req.get_header("Priority"), "urgent")
            self.assertEqual(req.data, b"Body")

    def test_push_survives_non_latin1_text(self):
        # urllib encodes headers as latin-1; an em-dash in the Title must be
        # sanitized, not raise (bit the first live self-test, 2026-09-06).
        with mock.patch.object(w, "NTFY_URL", "https://ntfy.example"), \
             mock.patch.object(w, "CRIT_TOPIC", "sdr-critical"), \
             mock.patch("urllib.request.urlopen") as uo:
            uo.return_value.__enter__ = lambda s: s
            uo.return_value.__exit__ = lambda s, *a: False
            self.assertTrue(w.push_crit("host: dongles \u2014 reboot", "body \u2014 °"))
            req = uo.call_args[0][0]
            req.get_header("Title").encode("latin-1")   # must not raise
            self.assertEqual(req.data, "body \u2014 °".encode("utf-8"))  # body stays utf-8

    def test_push_swallows_network_errors(self):
        import urllib.error
        with mock.patch.object(w, "NTFY_URL", "https://ntfy.example"), \
             mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError("down")):
            self.assertFalse(w.push_crit("t", "b"))


if __name__ == "__main__":
    unittest.main()
