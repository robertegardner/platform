"""p25_archive core: transcriber, prune, coverage, continuous lookup, incidents.
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402

NOW = 1_759_400_000.0          # fixed "now" (epoch, UTC)


def utc(ts, fmt):
    return datetime.fromtimestamp(ts, timezone.utc).strftime(fmt)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "clips").mkdir()
        (self.base / "continuous").mkdir()
        self.conn = p25_db.connect(str(self.base / "a.db"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def clip(self, start, dur=3.0, size=6000, tgid=4237, tg="Sheriff / Law Disp (Police)"):
        d = self.base / "clips" / utc(start, "%Y-%m-%d")
        d.mkdir(exist_ok=True)
        p = d / f"{utc(start, '%H%M%S')}-s0-{int(start) % 10000:04d}.mp3"
        p.write_bytes(b"\xff" * size)
        return p25_db.insert_call(self.conn, start, start + dur, dur, tgid, tg, "88039", str(p))

    def cont(self, start, seconds=3600):
        p = self.base / "continuous" / utc(start, "%Y-%m-%d_%H%M%S.mp3")
        p.write_bytes(b"\xff" * int(seconds * pa.CONT_BYTES_PER_SEC))
        return p


class WhisperTest(unittest.TestCase):
    def test_http_503_is_down(self):
        with mock.patch('p25_archive.urllib.request.urlopen') as m:
            m.side_effect = urllib.error.HTTPError("url", 503, "msg", {}, None)
            status, text = pa.whisper_transcribe(b"pcm", url="http://x", token="t")
            self.assertEqual(status, "down")
            self.assertIsNone(text)

    def test_http_429_is_down(self):
        with mock.patch('p25_archive.urllib.request.urlopen') as m:
            m.side_effect = urllib.error.HTTPError("url", 429, "msg", {}, None)
            status, text = pa.whisper_transcribe(b"pcm", url="http://x", token="t")
            self.assertEqual(status, "down")
            self.assertIsNone(text)

    def test_http_400_is_bad(self):
        with mock.patch('p25_archive.urllib.request.urlopen') as m:
            m.side_effect = urllib.error.HTTPError("url", 400, "msg", {}, None)
            status, text = pa.whisper_transcribe(b"pcm", url="http://x", token="t")
            self.assertEqual(status, "bad")
            self.assertIsNone(text)

    def test_urlerror_is_down(self):
        with mock.patch('p25_archive.urllib.request.urlopen') as m:
            m.side_effect = urllib.error.URLError("timeout")
            status, text = pa.whisper_transcribe(b"pcm", url="http://x", token="t")
            self.assertEqual(status, "down")
            self.assertIsNone(text)

    def test_success_with_json_body(self):
        with mock.patch('p25_archive.urllib.request.urlopen') as m:
            mock_response = mock.MagicMock()
            mock_response.__enter__.return_value = mock_response
            m.return_value = mock_response
            import io
            mock_response.__enter__.return_value.read.return_value = b'{"text": " hi "}'
            with mock.patch('p25_archive.json.load') as json_load:
                json_load.return_value = {"text": " hi "}
                status, text = pa.whisper_transcribe(b"pcm", url="http://x", token="t")
                self.assertEqual(status, "ok")
                self.assertEqual(text, "hi")


class TranscribeLoopTest(unittest.TestCase):
    def test_db_open_failure_is_retried_not_fatal(self):
        """M-c: a DB open failure at startup retries instead of killing the thread."""
        import threading
        calls = {"make": 0, "run": 0}
        stop = threading.Event()

        class T:
            def run_once(self):
                calls["run"] += 1
                stop.set()
                return 0

        def make():
            calls["make"] += 1
            if calls["make"] < 3:
                raise OSError("unable to open database file")
            return T()

        th = threading.Thread(target=pa.transcribe_loop,
                              args=(None, stop), kwargs={"make": make, "retry_sec": 0.01},
                              daemon=True)
        th.start()
        th.join(5)
        self.assertFalse(th.is_alive())
        self.assertEqual(calls["make"], 3)
        self.assertEqual(calls["run"], 1)


class TranscriberTest(Base):
    def make(self, results, now=NOW):
        self.sent = []
        it = iter(results)

        def whisper(pcm):
            self.sent.append(pcm)
            return next(it)
        self.jsonl = self.base / "xs"
        return pa.Transcriber(self.conn, whisper=whisper, decode=lambda p: b"pcm",
                              jsonl_dir=self.jsonl, now=lambda: now)

    def test_newest_first_and_stores_text(self):
        a = self.clip(NOW - 100); b = self.clip(NOW - 50)
        t = self.make([("ok", "newer"), ("ok", "older")])
        self.assertEqual(t.run_once(), 2)
        self.assertEqual(p25_db.get_call(self.conn, b)["transcript"], "newer")
        self.assertEqual(p25_db.get_call(self.conn, a)["transcript"], "older")

    def test_down_trips_breaker_and_stops_batch(self):
        self.clip(NOW - 100); self.clip(NOW - 50)
        t = self.make([("down", None)])
        self.assertEqual(t.run_once(), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(t.run_once(), 0)          # still inside cooldown: no call
        self.assertEqual(len(self.sent), 1)

    def test_bad_clip_gives_up_after_max_attempts(self):
        bad = self.clip(NOW - 50)
        good = self.clip(NOW - 100)
        t = self.make([("bad", None), ("ok", "fine")] + [("bad", None), ("bad", None)])
        t.run_once()                                # bad attempt 1, good transcribed
        self.assertEqual(p25_db.get_call(self.conn, good)["transcript"], "fine")
        t.run_once(); t.run_once()                  # attempts 2, 3
        self.assertEqual(p25_db.untranscribed(self.conn, 10, pa.MAX_ATTEMPTS, 1.0), [])
        self.assertIsNone(p25_db.get_call(self.conn, bad)["transcript"])

    def test_empty_text_is_stored_not_retried(self):
        a = self.clip(NOW - 50)
        t = self.make([("ok", "")])
        t.run_once()
        self.assertEqual(p25_db.get_call(self.conn, a)["transcript"], "")
        self.assertEqual(t.run_once(), 0)

    def test_short_calls_marked_without_whisper(self):
        s = self.clip(NOW - 50, dur=0.6)
        t = self.make([])
        t.run_once()
        self.assertEqual(p25_db.get_call(self.conn, s)["transcript"], "")
        self.assertEqual(self.sent, [])

    def test_fresh_call_appends_jsonl_backfill_does_not(self):
        fresh = self.clip(NOW - 60)
        old = self.clip(NOW - 7200)
        t = self.make([("ok", "fresh words"), ("ok", "old words")])
        t.run_once()
        lines = [json.loads(x) for x in
                 (self.jsonl / f"{utc(NOW - 60, '%Y-%m-%d')}.jsonl").read_text().splitlines()]
        self.assertEqual([x["text"] for x in lines], ["fresh words"])
        self.assertEqual(lines[0]["call_id"], fresh)
        self.assertEqual(lines[0]["source"], "call")
        self.assertEqual(lines[0]["ts"], utc(NOW - 60, "%Y-%m-%dT%H:%M:%S"))
        self.assertEqual(p25_db.get_call(self.conn, old)["transcript"], "old words")


class PruneTest(Base):
    def test_age_out_clips_and_continuous(self):
        old = self.clip(NOW - 8 * 86400); new = self.clip(NOW - 3600)
        oc = self.cont(NOW - 50 * 3600); nc = self.cont(NOW - 2 * 3600)
        pa.prune(self.conn, self.base, NOW, 7, 48, 10 ** 12)
        self.assertIsNone(p25_db.get_call(self.conn, old))
        self.assertIsNotNone(p25_db.get_call(self.conn, new))
        self.assertFalse(oc.exists())
        self.assertTrue(nc.exists())

    def test_size_cap_drops_oldest_clips_first(self):
        a = self.clip(NOW - 3000, size=1000); b = self.clip(NOW - 2000, size=1000)
        c = self.clip(NOW - 1000, size=1000)
        pa.prune(self.conn, self.base, NOW, 7, 48, 2500)
        self.assertIsNone(p25_db.get_call(self.conn, a))
        self.assertIsNotNone(p25_db.get_call(self.conn, b))
        self.assertIsNotNone(p25_db.get_call(self.conn, c))

    def test_size_cap_never_deletes_newest_continuous(self):
        old = self.cont(NOW - 7200, 3600); cur = self.cont(NOW - 600, 600)
        pa.prune(self.conn, self.base, NOW, 7, 48, 1000)
        self.assertFalse(old.exists())
        self.assertTrue(cur.exists())

    def test_incidents_untouched(self):
        a = self.clip(NOW - 8 * 86400 + 60)
        iid = pa.create_incident(self.conn, self.base, "x", "", NOW - 8 * 86400, NOW - 8 * 86400 + 600, NOW - 8 * 86400 + 700)
        pa.prune(self.conn, self.base, NOW, 7, 48, 1)
        self.assertIsNone(p25_db.get_call(self.conn, a))
        inc = pa.read_incident(self.base, iid)
        self.assertEqual(len(inc["calls"]), 1)
        self.assertTrue((self.base / "incidents" / str(iid) / "clips" / inc["calls"][0]["clip"]).exists())


class ContinuousTest(Base):
    def test_continuous_at_picks_segment_containing_ts(self):
        h = NOW - (NOW % 3600) - 3600                 # top of the previous hour
        self.cont(h, 1200)                            # restarted 20 min in ->
        second = self.cont(h + 1300, 2300)            # new file, earlier part kept
        r = pa.continuous_at(self.base, h + 2000)
        self.assertEqual(r["url"], f"/api/archive/continuous/{second.name}")
        self.assertAlmostEqual(r["offset_sec"], 700)
        r = pa.continuous_at(self.base, h + 600)
        self.assertAlmostEqual(r["offset_sec"], 600)
        self.assertIsNone(pa.continuous_at(self.base, h + 1250))   # the gap

    def test_coverage_merges_and_bands(self):
        self.clip(NOW - 1000, dur=5); self.clip(NOW - 980, dur=5); self.clip(NOW - 100, dur=5)
        self.cont(NOW - 3600, 3600)
        hist = self.base / "hist.jsonl"
        hist.write_text("\n".join(json.dumps(x) for x in [
            {"ts": NOW - 5000, "mode": "p25"}, {"ts": NOW - 800, "mode": "atc"},
            {"ts": NOW - 300, "mode": "p25"}]) + "\nnot json\n")
        cov = pa.coverage(self.conn, self.base, NOW - 1200, NOW, hist, NOW)
        self.assertEqual(cov["calls"], [[NOW - 1000, NOW - 975], [NOW - 100, NOW - 95]])
        self.assertEqual(cov["modes"], [[NOW - 800, NOW - 300, "atc"]])
        self.assertEqual(len(cov["continuous"]), 1)

    def test_mode_band_open_ended_runs_to_now(self):
        hist = self.base / "hist.jsonl"
        hist.write_text(json.dumps({"ts": NOW - 100, "mode": "vdl2"}) + "\n")
        self.assertEqual(pa.mode_bands(hist, NOW - 1000, NOW, NOW), [[NOW - 100, NOW, "vdl2"]])


class IncidentTest(Base):
    def test_create_snapshot_and_delete(self):
        a = self.clip(NOW - 500)
        p25_db.set_transcript(self.conn, a, "engine 3")
        self.cont(NOW - 3600, 3600)
        iid = pa.create_incident(self.conn, self.base, "Fire", "note", NOW - 600, NOW - 400, NOW)
        inc = pa.read_incident(self.base, iid)
        self.assertEqual((inc["name"], inc["note"]), ("Fire", "note"))
        self.assertEqual(inc["calls"][0]["transcript"], "engine 3")
        self.assertNotIn("path", inc["calls"][0])
        self.assertEqual(len(inc["continuous"]), 1)
        pa.delete_incident(self.conn, self.base, iid)
        self.assertIsNone(pa.read_incident(self.base, iid))
        self.assertFalse((self.base / "incidents" / str(iid)).exists())

    def test_copy_failure_cleans_up_incident(self):
        a = self.clip(NOW - 500)
        self.cont(NOW - 3600, 3600)
        with mock.patch('p25_archive.shutil.copy2') as mock_copy:
            mock_copy.side_effect = OSError("copy failed")
            with self.assertRaises(OSError):
                pa.create_incident(self.conn, self.base, "Fire", "note", NOW - 600, NOW - 400, NOW)
        # Verify no incidents were created or DB row remains
        incidents_dir = self.base / "incidents"
        if incidents_dir.exists():
            self.assertEqual(len(list(incidents_dir.glob("*"))), 0)


class TalkgroupTest(unittest.TestCase):
    def test_categories_from_trailing_parens(self):
        with tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False) as f:
            f.write("4229\tJackson PD (Police)\n4242\tFire Paging (Fire)\n9999\tNo Category\nbad line\n")
        try:
            tg = pa.load_talkgroups(Path(f.name))
        finally:
            os.unlink(f.name)
        self.assertEqual(tg["4229"], {"name": "Jackson PD (Police)", "category": "police"})
        self.assertEqual(tg["4242"]["category"], "fire")
        self.assertEqual(tg["9999"]["category"], "other")
        self.assertEqual(len(tg), 3)


class TgTickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "tags.tsv").write_text("")
        self.cfg = pa.Cfg(base, str(base / "a.db"), base / "h.jsonl", base / "tags.tsv",
                          base / "p.html", events=base / "ev.jsonl")
        pa.tg_bootstrap(self.cfg)
        self.conn = p25_db.connect(self.cfg.db_path, init=False)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_first_heard_publishes_and_logs(self):
        p25_db.insert_call(self.conn, 100.0, 102.0, 2.0, 4241, "TG 4241", "88124", "/x.mp3")
        with mock.patch.object(pa, "log") as lg:
            pa.tg_tick(self.cfg, self.conn, {}, 200.0)
        self.assertIn("4241\tCape TG?\tinferred", self.cfg.tags.read_text())
        self.assertTrue(any("first heard 4241" in c.args[0] for c in lg.call_args_list))

    def test_mismatch_logged_once(self):
        for i in range(6):
            p25_db.insert_call(self.conn, 100.0 + i, 101.0 + i, 1.0, 4241, "TG", "99556", "/x")
        state = {}
        with mock.patch.object(pa, "log") as lg:
            pa.tg_tick(self.cfg, self.conn, state, 200.0)
            pa.tg_tick(self.cfg, self.conn, state, 230.0)
        msgs = [c.args[0] for c in lg.call_args_list if "mismatch" in c.args[0]]
        self.assertEqual(len(msgs), 1)
        self.assertIn("Scott", msgs[0])

    def _hand_edit(self, path, text):
        Path(path).write_text(text)
        t = time.time_ns() + 2_000_000_000
        os.utime(path, ns=(t, t))

    def test_hand_edited_overrides_republish(self):
        state = {}
        pa.tg_tick(self.cfg, self.conn, state, 200.0)
        self._hand_edit(self.cfg.tg_over.path,
                        "tgid,alpha_tag,description,category,tag,mode,confidence,notes\n"
                        "4229,Hand Edited PD,,,,,,\n")
        with mock.patch.object(pa, "log"):
            pa.tg_tick(self.cfg, self.conn, state, 230.0)
        self.assertIn("4229\tHand Edited PD\tuser", self.cfg.tags.read_text())
        with mock.patch.object(pa.tg_store.TgStore, "after_change") as ac:
            pa.tg_tick(self.cfg, self.conn, state, 260.0)          # unchanged -> no republish
            ac.assert_not_called()
            self._hand_edit(self.cfg.rid_over.path, "rid,label,notes\n88124,Engine 1,\n")
            pa.tg_tick(self.cfg, self.conn, state, 290.0)
            self.assertEqual(ac.call_count, 1)

    def test_rr_sync_skipped_without_key(self):
        with mock.patch.object(pa.rr_import, "fetch_moswin") as f:
            pa.tg_tick(self.cfg, self.conn, {}, 200.0)
        f.assert_not_called()

    def _rr(self, now, fetch):
        with mock.patch.object(pa.rr_import, "client_from_env", return_value=object()), \
                mock.patch.object(pa.rr_import, "fetch_moswin", fetch), \
                mock.patch.object(pa, "log"):
            pa.tg_tick(self.cfg, self.conn, self.state, now)

    def _meta(self, k):
        return pa.tg_store.get_meta(self.conn, k)

    def test_rr_success_stamps_and_waits_a_week(self):
        self.state = {}
        f = mock.Mock(return_value=[])
        self._rr(1e9, f)
        self.assertEqual(float(self._meta("rr_last_sync_ts")), 1e9)
        self._rr(1e9 + 3600, f)
        self.assertEqual(f.call_count, 1)

    def test_rr_tick_uses_cfg_zip_and_sid(self):
        self.state = {}
        self.cfg.rr_zip, self.cfg.rr_sid = "63755", "4321"
        f = mock.Mock(return_value=[])
        self._rr(1e9, f)
        self.assertEqual(f.call_args.args[2:], ("63755", "4321"))

    def test_cfg_rr_defaults(self):
        self.assertEqual((self.cfg.rr_zip, self.cfg.rr_sid), ("63701", None))

    def _failure(self, exc):
        self.state = {}
        f = mock.Mock(side_effect=exc)
        self._rr(1e9, f)
        self.assertIsNone(self._meta("rr_last_sync_ts"))
        self.assertEqual(json.loads(self._meta("rr_last_error"))["ts"], 1e9)
        self._rr(1e9 + 3600, f)
        self.assertEqual(f.call_count, 1)
        self._rr(1e9 + 7 * 3600, f)
        self.assertEqual(f.call_count, 2)

    def test_rr_failure_rrerror_backs_off(self):
        self._failure(pa.rr_import.RRError("boom"))

    def test_rr_failure_unexpected_backs_off(self):
        self._failure(ValueError("odd"))

    def test_make_server_survives_bootstrap_failure(self):
        with mock.patch.object(pa.tg_store, "init", side_effect=RuntimeError("locked")), \
                mock.patch.object(pa, "log") as lg:
            srv = pa.make_server(self.cfg, "127.0.0.1", 0)
        self.assertTrue(any("bootstrap failed" in c.args[0] for c in lg.call_args_list))
        import threading
        import urllib.request
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/api/archive/calls"
            with urllib.request.urlopen(url, timeout=5) as r:
                self.assertEqual(r.status, 200)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
