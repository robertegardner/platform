"""wx_alert stream-quality monitor: tell speech from static (2026-11-20, the
night /wx.mp3 was pure hiss for hours with every watchdog green)."""
import math
import os
import random
import struct
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wx_alert as wx  # noqa: E402


def frame(rms_db, rng):
    amp = 32768 * 10 ** (rms_db / 20)
    return struct.pack(f"<{wx.QUALITY_FRAME}h", *(
        max(-32768, min(32767, int(rng.gauss(0, amp)))) for _ in range(wx.QUALITY_FRAME)))


def window(level_fn, seed=1):
    rng = random.Random(seed)
    return [wx.frame_db(frame(level_fn(i, rng), rng)) for i in range(wx.QUALITY_WINDOW)]


class FrameLevelTest(unittest.TestCase):
    def test_full_scale_square_is_zero_db(self):
        self.assertAlmostEqual(wx.frame_db(struct.pack("<4h", 32767, -32767, 32767, -32767)),
                               0.0, places=2)

    def test_digital_silence_and_empty_hit_the_floor(self):
        self.assertEqual(wx.frame_db(b"\x00" * 1600), -100.0)
        self.assertEqual(wx.frame_db(b""), -100.0)

    def test_noise_level_is_measured(self):
        self.assertAlmostEqual(wx.frame_db(frame(-21, random.Random(2))), -21, delta=0.5)


class ClassifyTest(unittest.TestCase):
    def test_steady_hiss_is_static(self):
        state, med, spread = wx.classify_levels(window(lambda i, r: -21))
        self.assertEqual(state, "static")
        self.assertAlmostEqual(med, -21, delta=0.5)
        self.assertLess(spread, 1.0)

    def test_speech_rhythm_is_ok(self):
        # syllables and pauses: level wanders between about -42 and -22 dB
        state, _, spread = wx.classify_levels(
            window(lambda i, r: -32 + 10 * math.sin(i / 3.0) + r.uniform(-3, 3)))
        self.assertEqual(state, "ok")
        self.assertGreater(spread, 4.0)

    def test_dead_carrier_is_silent(self):
        self.assertEqual(wx.classify_levels([-100.0] * wx.QUALITY_WINDOW)[0], "silent")
        self.assertEqual(wx.classify_levels(window(lambda i, r: -70))[0], "silent")

    def test_ten_second_alert_tone_inside_speech_stays_ok(self):
        # the 1050 Hz warning tone is a flat 10 s; the rest of the window is speech
        def lvl(i, r):
            return -20 if i < 100 else -32 + 10 * math.sin(i / 3.0) + r.uniform(-3, 3)
        self.assertEqual(wx.classify_levels(window(lvl))[0], "ok")


class AlarmTest(unittest.TestCase):
    def mk(self):
        return wx.QualityAlarm(alarm_sec=300, recover_sec=120, remind_sec=3600)

    def test_alarms_once_after_the_hold_time(self):
        a = self.mk()
        events = [a.update("static", t) for t in range(0, 900, 10)]
        self.assertEqual(events.index("alarm"), 30)             # at t = 300 s
        self.assertEqual([e for e in events if e], ["alarm"])
        self.assertTrue(a.alarmed)

    def test_a_good_window_resets_a_pending_alarm(self):
        a = self.mk()
        for t in range(0, 290, 10):
            self.assertIsNone(a.update("static", t))
        self.assertIsNone(a.update("ok", 290))
        for t in range(300, 590, 10):
            self.assertIsNone(a.update("static", t))
        self.assertEqual(a.update("static", 600), "alarm")

    def test_recovery_needs_sustained_speech(self):
        a = self.mk()
        for t in range(0, 310, 10):
            a.update("static", t)
        self.assertIsNone(a.update("ok", 310))
        self.assertIsNone(a.update("static", 320))               # flap: stay alarmed
        self.assertTrue(a.alarmed)
        self.assertIsNone(a.update("ok", 330))
        self.assertIsNone(a.update("ok", 440))
        self.assertEqual(a.update("ok", 450), "recovered")
        self.assertFalse(a.alarmed)
        self.assertIsNone(a.update("ok", 460))

    def test_reminds_while_it_stays_bad(self):
        a = self.mk()
        events = [(t, a.update("silent", t)) for t in range(0, 8000, 10)]
        self.assertEqual([(t, e) for t, e in events if e],
                         [(300, "alarm"), (3900, "remind"), (7500, "remind")])

    def test_never_alarms_on_speech(self):
        a = self.mk()
        self.assertEqual({a.update("ok", t) for t in range(0, 5000, 10)}, {None})


class PushTest(unittest.TestCase):
    def test_pushes_go_to_the_self_hosted_ntfy_only(self):
        self.assertNotIn("ntfy.sh", wx.QUALITY_NTFY_URL)
        seen = []
        old_open, old_topics = wx.urllib.request.urlopen, wx.QUALITY_NTFY_TOPICS
        wx.urllib.request.urlopen = lambda req, timeout=0: seen.append(req)
        wx.QUALITY_NTFY_TOPICS = ["weather-cape", "sdr-critical"]
        try:
            wx.quality_event("alarm", "static", 1000, 1000 + 420)
            wx.quality_event("recovered", "ok", 0, 0)
        finally:
            wx.urllib.request.urlopen, wx.QUALITY_NTFY_TOPICS = old_open, old_topics
        self.assertEqual([r.full_url for r in seen], [
            "https://ntfy.bobgardner.org/weather-cape", "https://ntfy.bobgardner.org/sdr-critical",
            "https://ntfy.bobgardner.org/weather-cape", "https://ntfy.bobgardner.org/sdr-critical"])
        self.assertIn("static (no speech) for 7 min", seen[0].data.decode())
        self.assertIn("back", seen[2].get_header("Title"))


if __name__ == "__main__":
    unittest.main()
