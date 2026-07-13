import importlib.util, os, unittest
_p = os.path.join(os.path.dirname(__file__), "unifi_ipam.py")
_s = importlib.util.spec_from_file_location("unifi_ipam", _p)
mod = importlib.util.module_from_spec(_s); _s.loader.exec_module(mod)
evaluate_conflict = mod.evaluate_conflict
network_id_for_ip = mod.network_id_for_ip
build_reservation = mod.build_reservation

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
        uid, body = build_reservation(users, "bc:24:11:a7:03:4a", "192.168.6.96", "srv")
        self.assertEqual(uid, "u1")
        self.assertEqual(body, {"use_fixedip": True, "fixed_ip": "192.168.6.96", "network_id": "srv"})

    def test_build_reservation_missing(self):
        with self.assertRaises(KeyError):
            build_reservation([], "no:such:mac", "192.168.6.96", "srv")

if __name__ == "__main__":
    unittest.main()
