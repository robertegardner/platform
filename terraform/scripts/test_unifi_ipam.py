import importlib.util, os, unittest
_p = os.path.join(os.path.dirname(__file__), "unifi_ipam.py")
_s = importlib.util.spec_from_file_location("unifi_ipam", _p)
mod = importlib.util.module_from_spec(_s); _s.loader.exec_module(mod)
evaluate_conflict = mod.evaluate_conflict
network_id_for_ip = mod.network_id_for_ip
build_reservation = mod.build_reservation
_retry_wait = mod._retry_wait
_session_fresh = mod._session_fresh
_session_path = mod._session_path

NOW = 1_800_000_000
DAY = 86400

class TestEvaluateConflict(unittest.TestCase):
    def test_free_ip_no_users(self):
        c, owner, _ = evaluate_conflict([], "192.168.6.96", "wx-page", NOW)
        self.assertFalse(c); self.assertEqual(owner, "")

    def test_reserved_by_other(self):
        users = [{"mac": "aa", "hostname": "authentik-vm", "use_fixedip": True, "fixed_ip": "192.168.6.95"}]
        c, owner, _ = evaluate_conflict(users, "192.168.6.95", "wx-page", NOW)
        self.assertTrue(c); self.assertEqual(owner, "authentik-vm")

    def test_reserved_by_self_excluded(self):
        users = [{"mac": "aa", "hostname": "authentik-vm", "use_fixedip": True, "fixed_ip": "192.168.6.95"}]
        c, _, _ = evaluate_conflict(users, "192.168.6.95", "AUTHENTIK-VM", NOW)  # case-insensitive
        self.assertFalse(c)

    def test_active_by_other_recent(self):
        users = [{"mac": "bb", "hostname": "phone", "last_ip": "192.168.6.96", "last_seen": NOW - 5 * DAY}]
        c, owner, _ = evaluate_conflict(users, "192.168.6.96", "wx-page", NOW)
        self.assertTrue(c); self.assertEqual(owner, "phone")

    def test_active_by_other_stale_ignored(self):
        users = [{"mac": "bb", "hostname": "Pixel", "last_ip": "192.168.6.92", "last_seen": NOW - 72 * DAY}]
        c, _, _ = evaluate_conflict(users, "192.168.6.92", "rf-inventory", NOW)
        self.assertFalse(c)

    def test_active_by_self_excluded(self):
        users = [{"mac": "cc", "hostname": "wx-page", "last_ip": "192.168.6.96", "last_seen": NOW - 1 * DAY}]
        c, _, _ = evaluate_conflict(users, "192.168.6.96", "wx-page", NOW)
        self.assertFalse(c)

    def test_reservation_beats_stale_lastip(self):
        users = [{"mac": "aa", "hostname": "authentik-vm", "use_fixedip": True, "fixed_ip": "192.168.6.95",
                  "last_ip": "192.168.6.95", "last_seen": NOW - 500 * DAY}]
        c, owner, _ = evaluate_conflict(users, "192.168.6.95", "wx-page", NOW)
        self.assertTrue(c); self.assertEqual(owner, "authentik-vm")

    def test_reserved_by_other_hostname_missing_returns_mac(self):
        users = [{"mac": "bc:24:11:de:ad:00", "use_fixedip": True, "fixed_ip": "192.168.6.95"}]
        c, owner, _ = evaluate_conflict(users, "192.168.6.95", "wx-page", NOW)
        self.assertTrue(c)
        self.assertEqual(owner, "bc:24:11:de:ad:00")

    def test_reserved_by_self_via_name_no_hostname(self):
        # The real bug: an LXC reservation with NO DHCP hostname, self-identified by
        # the UniFi `name` alias that reserve-on-create sets. Must self-exclude.
        users = [{"mac": "cc", "name": "adguard-primary", "use_fixedip": True, "fixed_ip": "192.168.6.52"}]
        c, _, _ = evaluate_conflict(users, "192.168.6.52", "adguard-primary", NOW)
        self.assertFalse(c)

    def test_conflict_owner_prefers_name(self):
        users = [{"mac": "dd", "name": "service-manager", "hostname": "host-x", "use_fixedip": True, "fixed_ip": "192.168.6.56"}]
        c, owner, _ = evaluate_conflict(users, "192.168.6.56", "wx-page", NOW)
        self.assertTrue(c); self.assertEqual(owner, "service-manager")

    def test_identityless_client_not_treated_as_self(self):
        # self_host non-empty, candidate has neither name nor hostname -> NOT self -> real conflict
        users = [{"mac": "ee", "use_fixedip": True, "fixed_ip": "192.168.6.52"}]
        c, owner, _ = evaluate_conflict(users, "192.168.6.52", "adguard-primary", NOW)
        self.assertTrue(c); self.assertEqual(owner, "ee")

class TestHelpers(unittest.TestCase):
    NETS = [
        {"_id": "srv", "ip_subnet": "192.168.6.1/24"},
        {"_id": "iot", "ip_subnet": "192.168.5.1/24"},
    ]
    def test_network_id_match(self):
        self.assertEqual(network_id_for_ip(self.NETS, "192.168.6.96"), "srv")
        self.assertEqual(network_id_for_ip(self.NETS, "192.168.5.81"), "iot")
        self.assertEqual(network_id_for_ip(self.NETS, "10.0.0.1"), "")

    def test_build_reservation(self):
        users = [{"_id": "u1", "mac": "bc:24:11:a7:03:4a"}]
        uid, body = build_reservation(users, "bc:24:11:a7:03:4a", "192.168.6.96", "srv", "wx-page")
        self.assertEqual(uid, "u1")
        self.assertEqual(body, {"use_fixedip": True, "fixed_ip": "192.168.6.96", "network_id": "srv", "name": "wx-page"})

    def test_build_reservation_missing(self):
        with self.assertRaises(KeyError):
            build_reservation([], "no:such:mac", "192.168.6.96", "srv", "wx-page")


class TestRetryWait(unittest.TestCase):
    def test_exponential_backoff(self):
        self.assertEqual(_retry_wait(0, 0, 0), 1)
        self.assertEqual(_retry_wait(1, 0, 0), 2)
        self.assertEqual(_retry_wait(2, 0, 0), 4)

    def test_backoff_capped_at_8(self):
        self.assertEqual(_retry_wait(5, 0, 0), 8)
        self.assertEqual(_retry_wait(10, 0, 0), 8)

    def test_retry_after_honored(self):
        self.assertEqual(_retry_wait(0, 30, 0), 30)  # server's Retry-After wins over backoff

    def test_jitter_added(self):
        self.assertEqual(_retry_wait(1, 0, 0.5), 2.5)


class TestSessionCache(unittest.TestCase):
    def test_session_fresh(self):
        self.assertTrue(_session_fresh(1000, 1000))          # same instant
        self.assertTrue(_session_fresh(1000, 1000 + 299))    # within 5m TTL
        self.assertFalse(_session_fresh(1000, 1000 + 301))   # expired
        self.assertFalse(_session_fresh(1000, 999))          # clock skew / future stamp

    def test_session_path_deterministic_and_per_user(self):
        a = _session_path("https://10.0.0.1", "u1")
        self.assertEqual(a, _session_path("https://10.0.0.1", "u1"))
        self.assertNotEqual(a, _session_path("https://10.0.0.1", "u2"))
        self.assertNotEqual(a, _session_path("https://10.0.0.2", "u1"))

    def test_save_load_roundtrip(self):
        os.environ.update({"UNIFI_USER": "tuser", "UNIFI_PASS": "tpass", "UNIFI_HOST": "https://10.9.9.9"})
        c1 = mod.UnifiClient()
        c1._set_token_cookie("aaa.bbb.ccc")
        c1.csrf = "csrf-123"
        c1._save_session()
        try:
            c2 = mod.UnifiClient()
            self.assertTrue(c2._load_session())
            self.assertEqual(c2.csrf, "csrf-123")
            self.assertEqual(c2._token_from_jar(), "aaa.bbb.ccc")
        finally:
            c1._forget_session()

    def test_load_missing_returns_false(self):
        os.environ.update({"UNIFI_USER": "nope", "UNIFI_PASS": "x", "UNIFI_HOST": "https://10.9.9.8"})
        c = mod.UnifiClient()
        c._forget_session()  # ensure absent
        self.assertFalse(c._load_session())

if __name__ == "__main__":
    unittest.main()
