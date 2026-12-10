"""Decision-logic tests for pi_source_watch.py (the poolpi source watchdog).

decide() is pure - (state, observation, now) -> (state, actions) - so every
failure mode is driven here as a sequence of 1-minute observations. The `ss`
fixtures are real poolpi output (2026-11-21), trimmed.
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pi_source_watch as w  # noqa: E402

CFG = dict(w.CFG, min_bytes=1_000_000, stalls_to_recover=2, listen_bad_to_recover=2,
           unit_bad_to_recover=3, absent_to_alert=2, absent_remind_runs=360,
           no_client_alert_runs=15, cooldown_sec=600, backoff_sec=3600,
           give_up_after=3, usb_reset=True, cpu_max_pct=50, cpu_bad_to_recover=5)
MB = 1_000_000


def obs(**kw):
    o = {"enabled": True, "active": "active", "serial": "NWR001", "usb": "001/004",
         "listening": True, "accept_q": (0, 100), "client": True, "bytes": 0,
         "cpu_usec": None}
    o.update(kw)
    return o


class Runner:
    """Feeds observations one minute apart and collects the actions."""

    def __init__(self):
        self.st, self.now, self.bytes, self.cpu = {}, 1_000_000.0, 0, 0

    def step(self, flow=None, cpu=None, **kw):
        if cpu is not None:             # percent of one core used this minute
            self.cpu += int(cpu / 100 * 60e6)
            kw.setdefault("cpu_usec", self.cpu)
        if flow is not None:            # bytes moved this minute
            self.bytes += flow
            kw.setdefault("bytes", self.bytes)
        self.now += 60
        self.st, actions = w.decide(self.st, obs(**kw), self.now, CFG,
                                    dev_id="nooelec-nwr", host="poolpi")
        return actions


def kinds(actions):
    return [a[0] for a in actions if a[0] != "log"]


def alerts(actions):
    return [a for a in actions if a[0] == "alert"]


class CpuTest(unittest.TestCase):
    """2026-11-27: leaked SoapySDRServer stream threads spun on recv()==0 and
    pinned poolpi for 3 days while the audio stayed healthy."""

    def test_normal_cpu_never_acts(self):
        r = Runner()
        for _ in range(30):
            self.assertEqual(kinds(r.step(flow=110 * MB, cpu=3)), [])

    def test_spinning_source_is_restarted_although_samples_flow(self):
        r = Runner()
        r.step(flow=110 * MB, cpu=3)                      # baseline
        for _ in range(4):
            self.assertEqual(kinds(r.step(flow=110 * MB, cpu=100)), [])
        a = r.step(flow=110 * MB, cpu=100)
        self.assertEqual(kinds(a), ["restart", "alert"])
        self.assertIn("of a core", a[-1][2])

    def test_a_short_burst_is_forgiven(self):
        r = Runner()
        r.step(flow=110 * MB, cpu=3)
        for _ in range(10):
            for pct in (100, 100, 100, 100, 3):
                self.assertEqual(kinds(r.step(flow=110 * MB, cpu=pct)), [])

    def test_spin_is_caught_with_no_client_connected(self):
        r = Runner()
        r.step(client=False, bytes=None, cpu=3)
        acts = [kinds(r.step(client=False, bytes=None, cpu=400)) for _ in range(5)]
        self.assertEqual(acts[-1], ["restart", "alert"])

    def test_counter_reset_by_a_restart_is_neutral(self):
        r = Runner()
        r.step(flow=110 * MB, cpu=3)
        for _ in range(5):
            r.step(flow=110 * MB, cpu=100)                # restarted here
        r.cpu = 0                                          # fresh cgroup counter
        for _ in range(20):
            self.assertNotIn("restart", kinds(r.step(flow=110 * MB, cpu=3)))

    def test_still_spinning_after_restart_waits_for_the_cooldown(self):
        r = Runner()
        r.step(flow=110 * MB, cpu=3)
        restarts = sum("restart" in kinds(r.step(flow=110 * MB, cpu=100))
                       for _ in range(14))
        self.assertEqual(restarts, 1)

    def test_unreadable_cpu_or_disabled_check_never_acts(self):
        r = Runner()
        for _ in range(10):
            self.assertEqual(kinds(r.step(flow=110 * MB)), [])
        r = Runner()
        with mock.patch.dict(CFG, cpu_max_pct=0):
            for _ in range(10):
                self.assertEqual(kinds(r.step(flow=110 * MB, cpu=400)), [])

    def test_unit_cpu_usec_reads_the_cgroup(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        os.makedirs(d + "/system.slice/x.service")
        with open(d + "/system.slice/x.service/cpu.stat", "w") as fh:
            fh.write("usage_usec 911132\nuser_usec 389302\nsystem_usec 521830\n")
        with mock.patch.object(w, "CGROUP_ROOT", d), mock.patch.object(
                w, "_run", return_value="ControlGroup=/system.slice/x.service\n"):
            self.assertEqual(w.unit_cpu_usec("x.service"), 911132)
        with mock.patch.object(w, "CGROUP_ROOT", d), mock.patch.object(
                w, "_run", return_value="ControlGroup=\n"):
            self.assertIsNone(w.unit_cpu_usec("x.service"))


class FlowTest(unittest.TestCase):
    def test_healthy_flow_never_acts(self):
        r = Runner()
        for _ in range(30):
            self.assertEqual(kinds(r.step(flow=110 * MB)), [])

    def test_one_slow_minute_is_not_a_wedge(self):
        r = Runner()
        r.step(flow=110 * MB)
        self.assertEqual(kinds(r.step(flow=10)), [])
        self.assertEqual(kinds(r.step(flow=110 * MB)), [])
        self.assertEqual(kinds(r.step(flow=10)), [])      # counter was reset

    def test_two_silent_minutes_run_the_usb_ladder_and_alert(self):
        r = Runner()
        r.step(flow=110 * MB)
        r.step(flow=0)
        a = r.step(flow=0)
        self.assertEqual(kinds(a), ["usb_recover", "alert"])
        self.assertEqual(alerts(a)[0][3], "high")
        self.assertIn("poolpi: nooelec-nwr", alerts(a)[0][1])

    def test_no_serial_means_restart_only(self):
        r = Runner()
        r.step(flow=110 * MB, serial="", usb=None)
        r.step(flow=0, serial="", usb=None)
        self.assertEqual(kinds(r.step(flow=0, serial="", usb=None)),
                         ["restart", "alert"])

    def test_client_reconnect_is_not_a_stall(self):
        # A new socket starts its byte counter from zero: lower than last time.
        r = Runner()
        r.step(flow=500 * MB)
        self.assertEqual(kinds(r.step(bytes=2 * MB)), [])
        self.assertEqual(r.st["stalls"], 0)

    def test_cooldown_blocks_a_second_recovery(self):
        r = Runner()
        r.step(flow=110 * MB)
        r.step(flow=0)
        self.assertIn("usb_recover", kinds(r.step(flow=0)))
        for _ in range(9):                                # 9 more silent minutes
            self.assertEqual(kinds(r.step(flow=0)), [])
        self.assertIn("usb_recover", kinds(r.step(flow=0)))   # 10 min later

    def test_gives_up_loudly_then_backs_off_to_hourly(self):
        r = Runner()
        r.step(flow=110 * MB)
        seen = []
        for minute in range(200):
            a = r.step(flow=0)
            if "usb_recover" in kinds(a):
                seen.append((minute, alerts(a)[0]))
        minutes = [m for m, _ in seen]
        self.assertEqual(minutes[:3], [1, 11, 21])
        self.assertEqual(seen[2][1][3], "urgent")
        self.assertIn("needs hands", seen[2][1][1])
        self.assertEqual(minutes[3] - minutes[2], 60)     # hourly from here
        self.assertEqual(minutes[4] - minutes[3], 60)

    def test_recovery_that_works_says_so_and_resets(self):
        r = Runner()
        r.step(flow=110 * MB)
        r.step(flow=0)
        r.step(flow=0)                                    # recovery 1
        r.bytes = 0
        r.step(flow=3 * MB)                               # new socket, flowing
        a = r.step(flow=110 * MB)
        self.assertEqual(kinds(a), ["alert"])
        self.assertIn("serving again", a[0][1])
        self.assertEqual(a[0][3], "default")
        self.assertEqual(r.st["recoveries"], 0)


class UnitStateTest(unittest.TestCase):
    def test_activating_is_a_stall_not_health(self):
        r = Runner()
        self.assertEqual(kinds(r.step(active="activating", client=False)), [])
        self.assertEqual(kinds(r.step(active="activating", client=False)), [])
        a = r.step(active="activating", client=False)
        self.assertEqual(kinds(a), ["restart", "alert"])
        self.assertIn("activating", a[0][1])

    def test_failed_unit_is_restarted(self):
        r = Runner()
        for _ in range(2):
            r.step(active="failed", client=False)
        self.assertIn("restart", kinds(r.step(active="failed", client=False)))

    def test_one_activating_sample_during_a_normal_restart_is_ignored(self):
        r = Runner()
        r.step(flow=110 * MB)
        self.assertEqual(kinds(r.step(active="activating", client=False)), [])
        self.assertEqual(kinds(r.step(flow=110 * MB)), [])
        self.assertEqual(r.st["unit_bad"], 0)

    def test_stopped_by_hand_stands_down_silently(self):
        r = Runner()
        r.step(flow=110 * MB)
        for _ in range(40):
            self.assertEqual(kinds(r.step(active="inactive", client=False)), [])
        self.assertEqual(r.st, {})

    def test_disabled_unit_stands_down_even_if_dongle_is_gone(self):
        r = Runner()
        for _ in range(40):
            self.assertEqual(kinds(r.step(enabled=False, usb=None, client=False,
                                          active="failed")), [])


class ListenerTest(unittest.TestCase):
    def test_full_accept_queue_restarts_without_usbreset(self):
        r = Runner()
        self.assertEqual(kinds(r.step(accept_q=(101, 100), client=False)), [])
        a = r.step(accept_q=(101, 100), client=False)
        self.assertEqual(kinds(a), ["restart", "alert"])
        self.assertIn("accept queue full", a[0][1])

    def test_active_but_not_listening_restarts(self):
        r = Runner()
        r.step(listening=False, accept_q=None, client=False)
        self.assertIn("restart", kinds(r.step(listening=False, accept_q=None,
                                              client=False)))

    def test_a_few_queued_connections_are_fine(self):
        r = Runner()
        for _ in range(5):
            self.assertEqual(kinds(r.step(flow=110 * MB, accept_q=(3, 100))), [])


class DongleTest(unittest.TestCase):
    def test_absent_dongle_alerts_once_and_never_bounces_the_source(self):
        r = Runner()
        r.step(flow=110 * MB)
        self.assertEqual(kinds(r.step(usb=None, flow=0)), [])   # 1 check: a blip
        a = r.step(usb=None, flow=0)
        self.assertEqual(kinds(a), ["alert"])
        self.assertEqual(a[-1][3], "urgent")
        self.assertIn("OFF the USB bus", a[-1][1])
        for _ in range(300):
            self.assertEqual(kinds(r.step(usb=None, flow=0)), [])

    def test_absent_dongle_reminds(self):
        r = Runner()
        got = [n for n in range(1, 800)
               if kinds(r.step(usb=None, client=False)) == ["alert"]]
        self.assertEqual(got, [2, 360, 720])

    def test_dongle_back_restarts_the_source_and_says_so(self):
        r = Runner()
        r.step(flow=110 * MB)
        for _ in range(5):
            r.step(usb=None, flow=0)
        a = r.step(usb="001/007", flow=0)
        self.assertEqual(kinds(a), ["alert", "restart", "alert"])
        self.assertIn("back on the USB bus", a[0][1])
        self.assertEqual(r.st["usb"], "001/007")

    def test_reenumeration_within_a_minute_restarts_the_source(self):
        r = Runner()
        r.step(flow=110 * MB)
        a = r.step(usb="001/009", flow=0)
        self.assertEqual(kinds(a), ["restart", "alert"])
        self.assertIn("re-enumerated", a[0][1])

    def test_flapping_dongle_is_held_to_the_cooldown(self):
        r = Runner()
        r.step(flow=110 * MB)
        n = 0
        for i in range(10):
            n += "restart" in kinds(r.step(usb=f"001/{10 + i:03d}", flow=110 * MB))
        self.assertEqual(n, 1)


class NoClientTest(unittest.TestCase):
    def test_no_client_alerts_once_at_15_min_and_never_restarts(self):
        r = Runner()
        got = {}
        for n in range(1, 120):
            a = r.step(client=False, bytes=None)
            if kinds(a):
                got[n] = a
        self.assertEqual(list(got), [15])
        self.assertEqual(kinds(got[15]), ["alert"])
        self.assertEqual(got[15][0][3], "default")

    def test_client_return_is_announced_only_if_it_was_alerted(self):
        r = Runner()
        for _ in range(5):
            r.step(client=False, bytes=None)
        self.assertEqual(kinds(r.step(flow=110 * MB)), [])
        for _ in range(20):
            r.step(client=False, bytes=None)
        r.bytes = 0
        a = r.step(flow=110 * MB)
        self.assertEqual(kinds(a), ["alert"])
        self.assertIn("client connected again", a[0][1])

    def test_can_be_switched_off(self):
        cfg = dict(CFG, no_client_alert_runs=0)
        st = {}
        for i in range(60):
            st, a = w.decide(st, obs(client=False, bytes=None), 1e6 + 60 * i, cfg)
            self.assertEqual(kinds(a), [])


SS_ESTAB = """\
Recv-Q Send-Q Local Address:Port  Peer Address:Port Process
0      0      192.168.6.63:45535  192.168.6.84:47040 users:(("SoapySDRServer",pid=3919033,fd=18))
\t cubic wscale:10,8 rto:204 bytes_sent:24 bytes_acked:24 segs_out:1
0      0      192.168.6.63:55006  192.168.6.84:47336 users:(("SoapySDRServer",pid=3919033,fd=9))
\t cubic wscale:10,8 bytes_sent:391 bytes_acked:391 bytes_received:22
96     0      192.168.6.63:45535  192.168.6.84:47028 users:(("SoapySDRServer",pid=3919033,fd=17))
\t cubic cwnd:194 bytes_sent:9207045568 bytes_retrans:4520736 bytes_acked:9202524832 bytes_received:431856
0      0      192.168.6.63:55132  192.168.6.99:40000 users:(("SoapySDRServer",pid=3918744,fd=7))
\t cubic bytes_sent:5000 bytes_acked:5000
0      0      192.168.6.63:22     192.168.6.5:50000
\t cubic bytes_acked:777
0      0      192.168.6.63:22     192.168.6.5:50002 users:(("sshd",pid=10,fd=4),("sshd",pid=11,fd=4))
\t cubic bytes_acked:1234
"""

SS_LISTEN = """\
LISTEN 0      100          0.0.0.0:55006      0.0.0.0:*
LISTEN 0      5            0.0.0.0:9109       0.0.0.0:*
LISTEN 101    100                *:55132            *:*
LISTEN 0      128             [::]:22            [::]:*
"""


class ParseTest(unittest.TestCase):
    def test_bytes_are_counted_by_pid_not_process_name(self):
        socks = w.parse_established(SS_ESTAB)
        # ours: three sockets; the distro catch-all server (other pid) is not ours
        self.assertEqual(w.client_bytes(socks, {3919033}),
                         (True, 24 + 391 + 9202524832))
        self.assertEqual(w.client_bytes(socks, {3918744}), (True, 5000))

    def test_ownerless_socket_does_not_inherit_the_previous_owner(self):
        socks = w.parse_established(SS_ESTAB)
        self.assertNotIn(777, [b for owners, b in socks if owners])
        self.assertEqual(w.client_bytes(socks, {11}), (True, 1234))

    def test_no_sockets_means_no_client(self):
        socks = w.parse_established(SS_ESTAB)
        self.assertEqual(w.client_bytes(socks, {42}), (False, None))
        self.assertEqual(w.client_bytes(socks, set()), (False, None))
        self.assertEqual(w.client_bytes(w.parse_established(""), {1}), (False, None))

    def test_listeners(self):
        ls = w.parse_listeners(SS_LISTEN)
        self.assertEqual(ls[55006], (0, 100))
        self.assertEqual(ls[55132], (101, 100))
        self.assertEqual(ls[22], (0, 128))
        self.assertNotIn(55007, ls)


class UsbTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        p = mock.patch.object(w, "SYSFS_USB", self.root)
        p.start()
        self.addCleanup(p.stop)
        self.add("1-1.1", "74600fb", 1, 3, "2c7c", "0801")     # the LTE modem
        self.add("1-1.3", "NWR001", 1, 4, "0bda", "2838")

    def add(self, name, serial, bus, dev, vid, pid):
        d = os.path.join(self.root, name)
        os.makedirs(d)
        for k, v in (("serial", serial), ("busnum", bus), ("devnum", dev),
                     ("idVendor", vid), ("idProduct", pid)):
            with open(os.path.join(d, k), "w") as fh:
                fh.write(f"{v}\n")

    def test_finds_the_dongle_by_serial(self):
        base, path, is_rtl = w.usb_device_for_serial("NWR001")
        self.assertEqual((os.path.basename(base), path, is_rtl),
                         ("1-1.3", "001/004", True))
        self.assertIsNone(w.usb_device_for_serial("GONE"))

    def test_usbreset_targets_only_the_dongle(self):
        with mock.patch.object(w.subprocess, "run") as run:
            self.assertTrue(w.usb_reset("NWR001"))
        run.assert_called_once()
        self.assertEqual(run.call_args[0][0], ["usbreset", "001/004"])

    def test_usbreset_refuses_a_non_rtl_device(self):
        # Even if an env file named the modem's serial, it is never reset.
        with mock.patch.object(w.subprocess, "run") as run:
            self.assertFalse(w.usb_reset("74600fb"))
            self.assertFalse(w.usb_reset("GONE"))
        run.assert_not_called()

    def test_usb_recover_stops_before_reset_and_starts_after(self):
        calls = []
        with mock.patch.object(w.subprocess, "run",
                               side_effect=lambda c, **k: calls.append(c)), \
                mock.patch.object(w.time, "sleep"):
            w.usb_recover("sdr-source@nooelec-nwr.service", "NWR001")
        flat = [" ".join(c) for c in calls]
        self.assertEqual(flat[0], "systemctl stop sdr-source@nooelec-nwr.service")
        self.assertEqual(flat[1:3], ["usbreset 001/004"] * 2)
        self.assertEqual(flat[-1], "systemctl start sdr-source@nooelec-nwr.service")

    def test_usb_reset_can_be_disabled(self):
        calls = []
        with mock.patch.object(w.subprocess, "run",
                               side_effect=lambda c, **k: calls.append(c)), \
                mock.patch.object(w.time, "sleep"), \
                mock.patch.dict(w.CFG, usb_reset=False):
            w.usb_recover("sdr-source@x.service", "NWR001")
        self.assertFalse([c for c in calls if c[0] == "usbreset"])


class PushTest(unittest.TestCase):
    def test_push_goes_to_the_self_hosted_topic(self):
        with mock.patch.object(w, "NTFY_URL", "https://ntfy.example"), \
                mock.patch.object(w, "CRIT_TOPIC", "sdr-critical"), \
                mock.patch.object(w.urllib.request, "urlopen") as uo:
            self.assertTrue(w.push("t", "b", "urgent"))
            req = uo.call_args[0][0]
            self.assertEqual(req.full_url, "https://ntfy.example/sdr-critical")
            self.assertEqual(req.get_header("Priority"), "urgent")

    def test_default_is_never_ntfy_sh(self):
        self.assertNotIn("ntfy.sh", w.NTFY_URL)
        self.assertIn("ntfy.bobgardner.org", w.NTFY_URL)

    def test_push_failure_never_raises(self):
        with mock.patch.object(w.urllib.request, "urlopen",
                               side_effect=OSError("down")):
            self.assertFalse(w.push("t", "b"))

    def test_empty_topic_is_journal_only(self):
        with mock.patch.object(w, "CRIT_TOPIC", ""), \
                mock.patch.object(w.urllib.request, "urlopen") as uo:
            self.assertFalse(w.push("t", "b"))
            uo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
