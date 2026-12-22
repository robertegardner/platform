"""sdr-tuner access-control guard (platform spec 2026-10-01-radio-authentik-access)."""
import ipaddress
import sys
import unittest
from email.message import Message
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import authz  # noqa: E402

NPM = "192.168.40.47"


def _hdrs(**kw):
    m = Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


class AuthzTest(unittest.TestCase):
    def test_missing_real_ip_and_peer_fails_closed(self):
        self.assertTrue(authz.is_forbidden_write("POST", _hdrs()))
        self.assertFalse(authz.auth_context(_hdrs())["trusted"])

    def test_direct_lan_peer_is_trusted(self):
        self.assertFalse(authz.is_forbidden_write("POST", _hdrs(), "192.168.6.50"))

    def test_untrusted_vlan_peers_are_forbidden(self):
        for ip in ("192.168.5.20", "192.168.8.10", "192.168.11.5",
                   "192.168.40.49", "192.168.90.4"):
            self.assertTrue(authz.is_forbidden_write("POST", _hdrs(), ip), ip)

    def test_forged_headers_from_non_proxy_peer_ignored(self):
        forged = _hdrs(X_Real_IP="192.168.6.50", X_authentik_username="root",
                       X_authentik_groups="homelab-admin")
        self.assertTrue(authz.is_forbidden_write("POST", forged, "192.168.5.20"))
        self.assertTrue(authz.is_forbidden_write("POST", forged, "203.0.113.9"))
        self.assertTrue(authz.is_forbidden_write("POST", forged, None))

    def test_empty_trusted_proxies_fails_closed(self):
        old = authz.TRUSTED_PROXIES
        authz.TRUSTED_PROXIES = ()
        try:
            forged = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="homelab-admin")
            self.assertTrue(authz.is_forbidden_write("POST", forged, NPM))
        finally:
            authz.TRUSTED_PROXIES = old

    def test_offlan_family_post_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family|users")
        self.assertTrue(authz.is_forbidden_write("POST", h, NPM))

    def test_offlan_family_put_and_delete_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family")
        self.assertTrue(authz.is_forbidden_write("PUT", h, NPM))
        self.assertTrue(authz.is_forbidden_write("delete", h, NPM))

    def test_offlan_admin_post_allowed(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family|homelab-admin")
        self.assertFalse(authz.is_forbidden_write("POST", h, NPM))

    def test_lan_ip_with_family_session_is_admin(self):
        h = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="family")
        self.assertFalse(authz.is_forbidden_write("POST", h, NPM))

    def test_untrusted_vlan_via_npm_with_family_is_forbidden(self):
        for ip in ("192.168.5.20", "192.168.8.10", "192.168.11.5", "192.168.90.4"):
            h = _hdrs(X_Real_IP=ip, X_authentik_groups="family")
            self.assertTrue(authz.is_forbidden_write("POST", h, NPM), ip)

    def test_garbage_real_ip_is_untrusted(self):
        self.assertTrue(authz.is_forbidden_write("POST", _hdrs(X_Real_IP="unix:"), NPM))

    def test_ipv6_real_ip_parses(self):
        self.assertFalse(authz.auth_context(_hdrs(X_Real_IP="2001:db8::1"), NPM)["trusted"])

    def test_get_never_forbidden(self):
        self.assertFalse(authz.is_forbidden_write("GET", _hdrs(X_Real_IP="203.0.113.9"), NPM))

    def test_default_trusted_proxies_contains_npm_and_loopback(self):
        nets = set(authz.TRUSTED_PROXIES)
        # NPMplus is an HA pair: backends see the nodes, never the .49 VIP.
        self.assertIn(ipaddress.ip_network("192.168.40.47/32"), nets)
        self.assertIn(ipaddress.ip_network("192.168.40.48/32"), nets)
        self.assertIn(ipaddress.ip_network("192.168.40.49/32"), nets)
        self.assertIn(ipaddress.ip_network("127.0.0.1/32"), nets)


if __name__ == "__main__":
    unittest.main()
