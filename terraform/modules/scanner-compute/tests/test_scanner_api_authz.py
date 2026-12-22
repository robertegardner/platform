"""scanner-api access-control guard (platform spec 2026-10-01-radio-authentik-access)."""
import os
import sys
import unittest
from email.message import Message

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import scanner_api as sa  # noqa: E402

NPM = "192.168.40.47"
GATEWAY = "192.168.6.84"


def _hdrs(**kw):
    m = Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


class AuthzTest(unittest.TestCase):
    def test_missing_real_ip_and_peer_fails_closed(self):
        self.assertTrue(sa.is_forbidden_write("POST", _hdrs()))
        self.assertFalse(sa.auth_context(_hdrs())["trusted"])

    def test_direct_lan_peer_is_trusted(self):
        self.assertFalse(sa.is_forbidden_write("POST", _hdrs(), "192.168.6.84"))

    def test_untrusted_vlan_peers_are_forbidden(self):
        for ip in ("192.168.5.20", "192.168.8.10", "192.168.11.5",
                   "192.168.40.49", "192.168.90.4"):
            self.assertTrue(sa.is_forbidden_write("POST", _hdrs(), ip), ip)

    def test_forged_headers_from_non_proxy_peer_ignored(self):
        forged = _hdrs(X_Real_IP="192.168.6.84", X_authentik_groups="homelab-admin")
        self.assertTrue(sa.is_forbidden_write("POST", forged, "192.168.5.20"))
        self.assertTrue(sa.is_forbidden_write("POST", forged, "203.0.113.9"))
        self.assertTrue(sa.is_forbidden_write("POST", forged, None))

    def test_empty_trusted_proxies_fails_closed(self):
        old = sa.TRUSTED_PROXIES
        sa.TRUSTED_PROXIES = ()
        try:
            forged = _hdrs(X_Real_IP="192.168.6.84", X_authentik_groups="homelab-admin")
            self.assertTrue(sa.is_forbidden_write("POST", forged, NPM))
        finally:
            sa.TRUSTED_PROXIES = old

    def test_gateway_proxy_headers_honored(self):
        family = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family")
        admin = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="homelab-admin")
        self.assertTrue(sa.is_forbidden_write("POST", family, GATEWAY))
        self.assertFalse(sa.is_forbidden_write("POST", admin, GATEWAY))

    def test_offlan_family_post_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family|users")
        self.assertTrue(sa.is_forbidden_write("POST", h, NPM))

    def test_offlan_admin_post_allowed(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family|homelab-admin")
        self.assertFalse(sa.is_forbidden_write("POST", h, NPM))

    def test_lan_ip_with_family_session_is_admin(self):
        h = _hdrs(X_Real_IP="192.168.6.84", X_authentik_groups="family")
        self.assertFalse(sa.is_forbidden_write("POST", h, NPM))

    def test_untrusted_vlan_via_npm_is_forbidden(self):
        for ip in ("192.168.5.20", "192.168.8.10", "192.168.11.5", "192.168.90.4"):
            h = _hdrs(X_Real_IP=ip, X_authentik_groups="family")
            self.assertTrue(sa.is_forbidden_write("POST", h, NPM), ip)

    def test_garbage_real_ip_is_untrusted(self):
        self.assertTrue(sa.is_forbidden_write("POST", _hdrs(X_Real_IP="unix:"), NPM))

    def test_ipv6_real_ip_parses(self):
        self.assertFalse(sa.auth_context(_hdrs(X_Real_IP="2001:db8::1"), NPM)["trusted"])

    def test_get_never_forbidden(self):
        self.assertFalse(sa.is_forbidden_write("GET", _hdrs(X_Real_IP="203.0.113.9"), NPM))

    def test_is_json_request(self):
        self.assertTrue(sa.is_json_request(_hdrs(Content_Type="application/json; charset=utf-8")))
        self.assertFalse(sa.is_json_request(_hdrs(Content_Type="application/x-www-form-urlencoded")))
        self.assertFalse(sa.is_json_request(_hdrs()))


    def test_both_npm_nodes_are_trusted_proxies_by_default(self):
        # Backends see NPM arrive from the node addresses, never the .49 VIP.
        for node in ("192.168.40.47", "192.168.40.48"):
            self.assertFalse(sa.is_forbidden_write(
                "POST", _hdrs(X_Real_IP="192.168.6.1"), node), node)

    def test_archive_proxy_accepts_csv_import(self):
        csv = _hdrs(Content_Type="text/csv; charset=utf-8")
        self.assertTrue(sa.is_allowed_post_type(csv, "/api/archive/talkgroups/import"))
        self.assertFalse(sa.is_allowed_post_type(csv, "/api/r2/mode"))
        form = _hdrs(Content_Type="application/x-www-form-urlencoded")
        self.assertFalse(sa.is_allowed_post_type(form, "/api/archive/talkgroups/import"))
        self.assertTrue(sa.is_allowed_post_type(
            _hdrs(Content_Type="application/json"), "/api/r2/mode"))


if __name__ == "__main__":
    unittest.main()
