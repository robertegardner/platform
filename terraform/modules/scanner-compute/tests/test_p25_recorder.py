"""p25_recorder: segmentation, tagging, clip lifecycle, forwarding. No ffmpeg needed
(a fake encoder), real UDP sockets on loopback for the forwarding test.
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_db  # noqa: E402
import p25_recorder as rec  # noqa: E402

FRAME = b"\x01\x00" * 160          # 320 bytes = 20 ms
DRAIN = (0).to_bytes(2, "little", signed=True)
DROP = (1).to_bytes(2, "little", signed=True)
TAG_A = {"tgid": "4237", "talkgroup": "Sheriff / Law Disp (Police)", "radio": "88039"}
TAG_B = {"tgid": "4229", "talkgroup": "Jackson PD (Police)", "radio": "87198"}


class Sink:
    def __init__(self):
        self.events = []

    def opened(self, c):
        self.events.append(("open", c.port, c.start))

    def frame(self, c, data):
        pass

    def closed(self, c):
        self.events.append(("close", c.port, c.start, c.nbytes, c.tag))


def feed_frames(seg, port, t0, n):
    for i in range(n):
        seg.feed(port, FRAME, t0 + i * 0.02)
    return t0 + (n - 1) * 0.02


class SegmenterTest(unittest.TestCase):
    def setUp(self):
        self.sink = Sink()
        self.seg = rec.Segmenter(self.sink, gap_sec=1.5)

    def closes(self):
        return [e for e in self.sink.events if e[0] == "close"]

    def test_drain_flag_closes_call(self):
        last = feed_frames(self.seg, 0, 100.0, 50)
        self.seg.feed(0, DRAIN, last + 0.01)
        self.assertEqual(len(self.closes()), 1)
        self.assertEqual(self.closes()[0][3], 50 * 320)

    def test_drop_flag_does_not_close(self):
        last = feed_frames(self.seg, 0, 100.0, 5)
        self.seg.feed(0, DROP, last + 0.01)
        self.assertEqual(self.closes(), [])

    def test_gap_closes_on_tick(self):
        last = feed_frames(self.seg, 0, 100.0, 10)
        self.seg.tick(last + 1.0)
        self.assertEqual(self.closes(), [])
        self.seg.tick(last + 1.6)
        self.assertEqual(len(self.closes()), 1)

    def test_slots_are_independent(self):
        feed_frames(self.seg, 0, 100.0, 5)
        last = feed_frames(self.seg, 1, 100.0, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertEqual([e[1] for e in self.closes()], [0])
        self.assertIn(1, self.seg.open)

    def test_tag_observed_after_open_names_call(self):
        feed_frames(self.seg, 0, 100.0, 5)
        self.seg.set_tag(TAG_A, 100.5)
        last = feed_frames(self.seg, 0, 100.1, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertEqual(self.closes()[0][4], TAG_A)

    def test_tag_observed_before_open_is_ignored(self):
        self.seg.set_tag(TAG_A, 99.0)                 # previous call's talkgroup
        last = feed_frames(self.seg, 0, 100.0, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertIsNone(self.closes()[0][4])

    def test_talkgroup_change_mid_call_splits(self):
        feed_frames(self.seg, 0, 100.0, 5)
        self.seg.set_tag(TAG_A, 100.2)
        feed_frames(self.seg, 0, 100.2, 5)
        self.seg.set_tag(TAG_B, 101.0)
        last = feed_frames(self.seg, 0, 101.0, 5)
        self.seg.feed(0, DRAIN, last)
        tags = [e[4] for e in self.closes()]
        self.assertEqual(tags, [TAG_A, TAG_B])

    def test_null_tag_between_calls_keeps_first_tag(self):
        feed_frames(self.seg, 0, 100.0, 5)
        self.seg.set_tag(TAG_A, 100.2)
        self.seg.set_tag(None, 100.4)
        last = feed_frames(self.seg, 0, 100.4, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertEqual(self.closes()[0][4], TAG_A)


class FakeEncoder:
    fail_write = False
    write_count = 0

    def __init__(self, path):
        self.path = path
        self.f = open(path, "wb")

    def write(self, data):
        FakeEncoder.write_count += 1
        if FakeEncoder.fail_write:
            raise BrokenPipeError("encoder died")
        self.f.write(data)

    def close(self):
        self.f.close()
        return True


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.conn = p25_db.connect(str(self.base / "a.db"))
        self.r = rec.Recorder(self.base, self.conn, encoder=FakeEncoder, min_sec=0.5)
        self.seg = rec.Segmenter(self.r, gap_sec=1.5)
        FakeEncoder.fail_write = False
        FakeEncoder.write_count = 0

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_kept_clip_is_renamed_and_indexed(self):
        feed_frames(self.seg, 0, 1_759_000_000.0, 50)          # 1.0 s
        self.seg.set_tag(TAG_A, 1_759_000_000.5)
        self.seg.feed(0, DRAIN, 1_759_000_001.1)
        calls = p25_db.calls_between(self.conn, 0, 2e9)
        self.assertEqual(len(calls), 1)
        c = calls[0]
        self.assertEqual((c["tgid"], c["talkgroup"], c["radio"]), (4237, TAG_A["talkgroup"], "88039"))
        self.assertAlmostEqual(c["duration"], 1.0)
        self.assertTrue(c["path"].endswith(".mp3") and os.path.exists(c["path"]))
        self.assertIn("/clips/2025-09-27/", c["path"])      # UTC date dir of 1_759_000_000
        self.assertEqual(list(self.base.rglob("*.part")), [])

    def test_short_call_discarded(self):
        feed_frames(self.seg, 0, 100.0, 10)                     # 0.2 s
        self.seg.feed(0, DRAIN, 100.3)
        self.assertEqual(p25_db.calls_between(self.conn, 0, 2e9), [])
        self.assertEqual(list(self.base.rglob("*.mp3*")), [])

    def test_encoder_failure_drops_clip_only(self):
        FakeEncoder.fail_write = True
        feed_frames(self.seg, 0, 100.0, 50)
        self.seg.feed(0, DRAIN, 101.1)
        self.assertEqual(p25_db.calls_between(self.conn, 0, 2e9), [])
        self.assertEqual(list(self.base.rglob("*.part")), [])

    def test_untagged_call_kept_with_null_tgid(self):
        feed_frames(self.seg, 0, 100.0, 50)
        self.seg.feed(0, DRAIN, 101.1)
        self.assertIsNone(p25_db.calls_between(self.conn, 0, 2e9)[0]["tgid"])

    def test_salvage_part_files(self):
        d = self.base / "clips" / "2026-10-02"
        d.mkdir(parents=True)
        (d / "120000-s0-0001.mp3.part").write_bytes(b"\xff" * 4000)   # 2 s at 16 kbps
        (d / "120001-s0-0002.mp3.part").write_bytes(b"\xff" * 100)    # 0.05 s -> drop
        self.assertEqual(rec.salvage(self.base, self.conn), 1)
        calls = p25_db.calls_between(self.conn, 0, 2e9)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["partial"], 1)
        self.assertAlmostEqual(calls[0]["duration"], 2.0)
        self.assertTrue((d / "120000-s0-0001.mp3").exists())
        self.assertEqual(list(self.base.rglob("*.part")), [])

    def test_encoder_write_not_retried_after_failure(self):
        """After first write failure, subsequent frames don't retry (guard prevents it)."""
        FakeEncoder.write_count = 0
        FakeEncoder.fail_write = True
        feed_frames(self.seg, 0, 100.0, 50)                     # 1.0 s, will fail on first write
        self.seg.feed(0, DRAIN, 101.1)
        self.assertEqual(FakeEncoder.write_count, 1)             # only one attempted write


class ForwardTest(unittest.TestCase):
    def test_every_datagram_forwarded_in_order_even_with_full_queue(self):
        ins = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        outs = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        for s in ins + outs:
            s.bind(("127.0.0.1", 0))
            s.settimeout(2)
        q = queue.Queue(maxsize=1)                  # recorder "stalled": queue full fast
        stop = threading.Event()
        fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        t = threading.Thread(target=rec.forward_loop,
                             args=(ins, fwd, [o.getsockname() for o in outs], q, stop),
                             daemon=True)
        t.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent = [bytes([i % 256]) * 320 for i in range(200)] + [DRAIN]
        for p in sent:
            tx.sendto(p, ins[0].getsockname())
        tx.sendto(b"B" * 320, ins[1].getsockname())
        got = [outs[0].recv(4096) for _ in sent]
        self.assertEqual(got, sent)
        self.assertEqual(outs[1].recv(4096), b"B" * 320)
        stop.set()
        t.join(2)


if __name__ == "__main__":
    unittest.main()
