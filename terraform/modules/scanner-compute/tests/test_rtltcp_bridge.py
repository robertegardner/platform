"""Stall-detection tests for rtltcp_bridge.serve() — fake SoapySDR, no hardware.

Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)
"""
import os
import socket
import sys
import time
import types
import unittest
from pathlib import Path

# Stub SoapySDR before import (codeserver has no Soapy bindings).
_soapy = types.ModuleType("SoapySDR")
_soapy.SOAPY_SDR_CS16 = "CS16"
_soapy.SOAPY_SDR_RX = 0
sys.modules["SoapySDR"] = _soapy
os.environ["RTLTCP_STALL_SEC"] = "0.3"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rtltcp_bridge as bridge  # noqa: E402


class SR:
    def __init__(self, ret):
        self.ret = ret


class FakeDev:
    """readStream replays `script` (a list of rets, last one repeats)."""

    def __init__(self, script, delay=0.0):
        self.script = list(script)
        self.delay = delay
        self.deactivated = False

    def setupStream(self, *a):
        return "st"

    def activateStream(self, st):
        pass

    def readStream(self, st, bufs, n, timeoutUs=0):
        if self.delay:
            time.sleep(self.delay)
        ret = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return SR(min(ret, n))

    def deactivateStream(self, st):
        self.deactivated = True

    def closeStream(self, st):
        pass

    def setFrequency(self, *a):
        pass


class StallTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = socket.socketpair()
        self.b.setblocking(False)

    def tearDown(self):
        self.a.close()
        self.b.close()

    def drain(self):
        try:
            while self.b.recv(1 << 20):
                pass
        except BlockingIOError:
            pass

    def test_error_spin_raises_stall(self):
        # The 2026-09-29 shape: ret=-2 forever after the remote reset.
        dev = FakeDev([-2])
        t0 = time.monotonic()
        with self.assertRaises(bridge.StreamStalled):
            bridge.serve(dev, self.a)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertFalse(dev.deactivated, "must not RPC teardown to a dead remote")

    def test_stream_error_is_fatal_at_once(self):
        # Calling readStream again after -2 is what wedges SoapyRemote in C,
        # so the very first STREAM_ERROR must end the session.
        calls = []
        dev = FakeDev([-2])
        orig = dev.readStream
        dev.readStream = lambda *a, **k: (calls.append(1), orig(*a, **k))[1]
        with self.assertRaises(bridge.StreamStalled) as cm:
            bridge.serve(dev, self.a)
        self.assertEqual(len(calls), 1)
        self.assertIn("STREAM_ERROR", str(cm.exception))

    def test_silent_timeouts_raise_stall(self):
        # Half-open remote: readStream just times out (-1) every call.
        dev = FakeDev([-1], delay=0.05)
        with self.assertRaises(bridge.StreamStalled):
            bridge.serve(dev, self.a)

    def test_samples_then_death_raises_stall(self):
        dev = FakeDev([1000] * 5 + [-2])
        with self.assertRaises(bridge.StreamStalled):
            bridge.serve(dev, self.a)
        self.drain()

    def test_overflow_blips_do_not_stall(self):
        # Occasional -4 (overflow) between good reads is normal — keep serving
        # until the client goes away.
        dev = FakeDev([1000, -4] * 200 + [1000], delay=0.002)
        t0 = time.monotonic()

        def hangup():
            time.sleep(0.8)
            self.b.close()

        import threading
        threading.Thread(target=hangup, daemon=True).start()
        try:
            bridge.serve(dev, self.a)
        except bridge.StreamStalled:
            self.fail("healthy stream with overflow blips was declared stalled")
        except OSError:
            pass  # client hung up mid-send — that's the normal exit path
        self.assertGreater(time.monotonic() - t0, 0.6)


class HealthTests(unittest.TestCase):
    """Out-of-band layer: covers readStream wedging inside C (2026-10-02 repro:
    SoapyRemote spun on recv()==0 and never returned to Python)."""

    def test_idle_without_client_is_ok(self):
        h = {"serving": False, "last_good": 0.0}
        self.assertEqual(bridge.health_verdict(1e6, h, 15), "ok")

    def test_fresh_samples_ok(self):
        h = {"serving": True, "last_good": 100.0}
        self.assertEqual(bridge.health_verdict(110.0, h, 15), "ok")

    def test_stale_while_serving_is_stalled(self):
        h = {"serving": True, "last_good": 100.0}
        self.assertEqual(bridge.health_verdict(116.0, h, 15), "stalled")

    def test_serve_tracks_health(self):
        a, b = socket.socketpair()
        try:
            with self.assertRaises(bridge.StreamStalled):
                bridge.serve(FakeDev([1000] * 3 + [-2]), a)
            self.assertFalse(bridge._health["serving"], "cleared on exit")
            self.assertGreater(bridge._health["last_good"], time.monotonic() - 5)
        finally:
            a.close(); b.close()

    def test_sd_notify_abstract_socket(self):
        name = f"\0rtltcp-test-{os.getpid()}"
        rx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        rx.bind(name)
        rx.settimeout(2)
        os.environ["NOTIFY_SOCKET"] = "@" + name[1:]
        try:
            bridge.sd_notify("WATCHDOG=1")
            self.assertEqual(rx.recv(64), b"WATCHDOG=1")
        finally:
            del os.environ["NOTIFY_SOCKET"]
            rx.close()


if __name__ == "__main__":
    unittest.main()
