"""p25_recorder: segmentation, tagging, clip lifecycle, forwarding. No ffmpeg needed
(a fake encoder), real UDP sockets on loopback for the forwarding test.
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import json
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
        # change at start+4 s: past RELABEL_SEC (2.5), so a genuine mid-call change
        feed_frames(self.seg, 0, 100.0, 10)
        self.seg.set_tag(TAG_A, 100.2)
        feed_frames(self.seg, 0, 100.2, 190)          # contiguous to ~104.0
        self.seg.set_tag(TAG_B, 104.0)
        last = feed_frames(self.seg, 0, 104.0, 5)
        self.seg.feed(0, DRAIN, last)
        tags = [e[4] for e in self.closes()]
        self.assertEqual(tags, [TAG_A, TAG_B])

    def test_early_talkgroup_change_relabels_not_splits(self):
        # scanner-api still reported the previous call's tgid (A) at start+0.3;
        # the real one (B) arrives at start+1.2 -> one call, tagged B.
        feed_frames(self.seg, 0, 100.0, 15)
        self.seg.set_tag(TAG_A, 100.3)
        feed_frames(self.seg, 0, 100.3, 45)
        self.seg.set_tag(TAG_B, 101.2)
        last = feed_frames(self.seg, 0, 101.2, 20)
        self.seg.feed(0, DRAIN, last)
        opens = [e for e in self.sink.events if e[0] == "open"]
        self.assertEqual(len(opens), 1)
        self.assertEqual([e[4] for e in self.closes()], [TAG_B])

    def test_null_tag_between_calls_keeps_first_tag(self):
        feed_frames(self.seg, 0, 100.0, 5)
        self.seg.set_tag(TAG_A, 100.2)
        self.seg.set_tag(None, 100.4)
        last = feed_frames(self.seg, 0, 100.4, 5)
        self.seg.feed(0, DRAIN, last)
        self.assertEqual(self.closes()[0][4], TAG_A)


class RecordLoopTest(unittest.TestCase):
    def test_backlog_after_stall_is_not_gapped_per_frame(self):
        """Frames received 20 ms apart but processed long after (recorder stall):
        gaps must be timed off item timestamps -> exactly one open/close."""
        sink = Sink()
        seg = rec.Segmenter(sink, gap_sec=1.5)
        q = queue.Queue()
        t0 = time.time() - 30.0                     # received 30 s ago
        for i in range(100):
            q.put(("pcm", 0, FRAME, t0 + i * 0.02))
        stop = threading.Event()
        stop.set()                                  # drain the backlog, then exit
        rec.record_loop(q, seg, stop)
        self.assertEqual(len([e for e in sink.events if e[0] == "open"]), 1)
        closes = [e for e in sink.events if e[0] == "close"]
        self.assertEqual(len(closes), 1)
        self.assertEqual(closes[0][3], 100 * 320)

    def test_archive_unavailable_drains_then_recovers(self):
        sink = Sink()
        attempts = []

        def make_seg():
            attempts.append(1)
            if len(attempts) < 2:
                raise OSError("disk full")
            return rec.Segmenter(sink, gap_sec=1.5)

        q = queue.Queue()
        stop = threading.Event()
        t = threading.Thread(target=rec.record_loop,
                             args=(q, None, stop, make_seg, 0.2), daemon=True)
        t.start()
        q.put(("pcm", 0, FRAME, time.time()))       # archive down: dropped
        deadline = time.time() + 3
        while len(attempts) < 2 and time.time() < deadline:
            time.sleep(0.05)
        self.assertGreaterEqual(len(attempts), 2)
        now = time.time()
        for i in range(50):
            q.put(("pcm", 0, FRAME, now + i * 0.02))
        q.put(("pcm", 0, DRAIN, now + 1.0))
        time.sleep(0.5)
        stop.set()
        t.join(3)
        closes = [e for e in sink.events if e[0] == "close"]
        self.assertEqual(len(closes), 1)
        self.assertEqual(closes[0][3], 50 * 320)    # the pre-recovery frame was dropped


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


class ServeTest(unittest.TestCase):
    def test_forwarding_works_when_db_cannot_open(self):
        """C1: an unopenable archive/DB must not stop or delay live forwarding."""
        ins = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        outs = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        for s in ins + outs:
            s.bind(("127.0.0.1", 0))
            s.settimeout(2)
        tmp = tempfile.TemporaryDirectory()
        blocker = Path(tmp.name) / "file"
        blocker.write_text("x")                     # a FILE where the archive dir goes
        bad_db = str(Path(tmp.name) / "nodir" / "sub" / "a.db")
        stop = threading.Event()
        fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        t = threading.Thread(
            target=rec.serve,
            args=(ins, fwd, [o.getsockname() for o in outs], stop),
            kwargs={"make_seg": lambda: rec.open_archive(
                        blocker / "archive", lambda: p25_db.connect(bad_db)),
                    "retry_sec": 0.1, "tags": False},
            daemon=True)
        t.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent = [bytes([i % 256]) * 320 for i in range(100)] + [DRAIN]
        for p in sent:
            tx.sendto(p, ins[0].getsockname())
        tx.sendto(b"B" * 320, ins[1].getsockname())
        got = [outs[0].recv(4096) for _ in sent]
        self.assertEqual(got, sent)
        self.assertEqual(outs[1].recv(4096), b"B" * 320)
        stop.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        tmp.cleanup()

    def test_open_archive_raises_on_bad_db(self):
        tmp = tempfile.TemporaryDirectory()

        def boom():
            raise RuntimeError("database is locked")

        with self.assertRaises(RuntimeError):
            rec.open_archive(tmp.name, boom)
        tmp.cleanup()


class DelayTapTest(unittest.TestCase):
    """/ems-filtered.mp3: frames wait `delay`, then pass only if the call's
    talkgroup is allowed AT EMIT TIME. TAG_A=4237 allowed, TAG_B=4229 not."""

    def setUp(self):
        self.sent = []
        self.allow = {4237}
        self.untagged = True
        self.tap = rec.DelayTap(lambda p, d: self.sent.append((p, d)), self.allows, delay=2.0)
        self.seg = rec.Segmenter(self.tap, gap_sec=1.5)

    def allows(self, tgid):
        return self.untagged if tgid is None else tgid in self.allow

    def frames(self):
        return [p for p, d in self.sent if len(d) == 320]

    def call(self, tag, n=100, tag_at=1.0, port=0, t0=100.0):
        for i in range(n):
            t = t0 + i * 0.02
            self.seg.feed(port, FRAME, t)               # feed first: tags only apply to OPEN calls
            if tag is not None and abs(t - (t0 + tag_at)) < 0.005:
                self.seg.set_tag(tag, t)
        self.seg.feed(port, DRAIN, t0 + n * 0.02)

    def test_muted_call_dropped_whole_including_pre_tag_frames(self):
        self.call(TAG_B)
        self.tap.pump(120.0)
        self.assertEqual(self.sent, [])

    def test_allowed_call_passes_whole_then_drain(self):
        self.call(TAG_A)
        self.tap.pump(120.0)
        self.assertEqual(len(self.frames()), 100)
        self.assertEqual(self.sent[-1], (0, rec.DRAIN))

    def test_frames_held_for_delay(self):
        self.call(TAG_A, n=10, tag_at=0.0)
        self.tap.pump(101.99)
        self.assertEqual(self.sent, [])
        self.tap.pump(102.05)                           # due = recv + 2.0 -> frames 0..2
        self.assertEqual(len(self.frames()), 3)

    def test_untagged_follows_default(self):
        self.call(None)
        self.tap.pump(120.0)
        self.assertEqual(len(self.frames()), 100)
        self.sent.clear()
        self.untagged = False
        self.call(None, t0=200.0)
        self.tap.pump(220.0)
        self.assertEqual(self.sent, [])

    def test_string_tgid_from_status_matches(self):
        self.call({"tgid": "4237", "talkgroup": "x", "radio": "1"})
        self.tap.pump(120.0)
        self.assertEqual(len(self.frames()), 100)

    def test_mid_call_talkgroup_change_flips_at_split(self):
        for i in range(300):
            t = 100.0 + i * 0.02
            if i == 25:
                self.seg.set_tag(TAG_A, t)
            if i == 160:                                # 3.2 s in: past RELABEL_SEC -> split
                self.seg.set_tag(TAG_B, t)
            self.seg.feed(0, FRAME, t)
        self.seg.feed(0, DRAIN, 106.0)
        self.tap.pump(130.0)
        self.assertEqual(len(self.frames()), 160)
        self.assertEqual([d for p, d in self.sent].count(rec.DRAIN), 1)

    def test_filter_edit_applies_at_emit_time(self):
        self.untagged = False                           # prove it is the TAG that passes
        self.call(TAG_A, tag_at=0.0)
        self.tap.pump(102.51)                          # frames received <= 100.5 out
        n = len(self.frames())
        self.assertEqual(n, 26)
        self.allow.clear()
        self.tap.pump(130.0)
        self.assertEqual(len(self.frames()), n)
        self.assertEqual(self.sent[-1], (0, rec.DRAIN))  # started, so it is ended cleanly

    def test_slots_go_to_their_own_port(self):
        self.seg.set_tag(TAG_A, 100.0)
        for i in range(10):
            self.seg.feed(0, FRAME, 100.0 + i * 0.02)
            self.seg.feed(1, FRAME, 100.0 + i * 0.02)
        self.tap.pump(120.0)
        self.assertEqual(sorted(set(self.frames())), [0, 1])


class FilteredForwardTest(unittest.TestCase):
    def test_full_filter_queue_never_blocks_live_forwarding(self):
        ins = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        outs = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        for s in ins + outs:
            s.bind(("127.0.0.1", 0))
            s.settimeout(2)
        q, fq = queue.Queue(maxsize=1), queue.Queue(maxsize=1)   # both "stuck"
        stop = threading.Event()
        fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        t = threading.Thread(target=rec.forward_loop,
                             args=(ins, fwd, [o.getsockname() for o in outs], q, stop),
                             kwargs={"fq": fq}, daemon=True)
        t.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent = [bytes([i % 256]) * 320 for i in range(200)] + [DRAIN]
        for p in sent:
            tx.sendto(p, ins[0].getsockname())
        self.assertEqual([outs[0].recv(4096) for _ in sent], sent)
        stop.set()
        t.join(2)

    def _serve(self, filt):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "live_filter.json"
        path.write_text(json.dumps(filt))
        ins = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        outs = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(4)]
        for s in ins + outs:
            s.bind(("127.0.0.1", 0))
            s.settimeout(2)
        stop = threading.Event()

        def no_archive():
            raise RuntimeError("no archive in this test")

        t = threading.Thread(
            target=rec.serve,
            args=(ins, socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                  [o.getsockname() for o in outs[:2]], stop),
            kwargs={"make_seg": no_archive, "retry_sec": 60, "tags": False,
                    "filt_addrs": [o.getsockname() for o in outs[2:]],
                    "filt_path": str(path), "filt_delay": 0.1},
            daemon=True)
        t.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent = [FRAME] * 20 + [DRAIN]
        for p in sent:
            tx.sendto(p, ins[0].getsockname())
        live = [outs[0].recv(4096) for _ in sent]
        return tmp, stop, t, outs[2], live, sent

    def test_serve_publishes_untagged_audio_when_default_play(self):
        tmp, stop, t, fout, live, sent = self._serve({"default": "play", "tg": {}})
        self.assertEqual(live, sent)
        self.assertEqual([fout.recv(4096) for _ in sent], sent)
        stop.set()
        t.join(5)
        tmp.cleanup()

    def test_serve_filtered_output_silent_when_default_mute(self):
        tmp, stop, t, fout, live, sent = self._serve({"default": "mute", "tg": {}})
        self.assertEqual(live, sent)                    # live never filtered
        fout.settimeout(1.0)
        with self.assertRaises(socket.timeout):
            fout.recv(4096)
        stop.set()
        t.join(5)
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
