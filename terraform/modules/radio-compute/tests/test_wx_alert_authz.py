"""wx_alert access-control guard (spec 2026-10-01-radio-authentik-access)."""
import os
import sys
import unittest
from email.message import Message

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wx_alert as wx  # noqa: E402


def _hdrs(**kw):
    m = Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


NPM = "192.168.40.47"


class AuthzTest(unittest.TestCase):
    def test_direct_lan_call_is_judged_by_peer_address(self):
        self.assertFalse(wx.is_forbidden_write("POST", _hdrs(), "192.168.6.50"))
        self.assertTrue(wx.is_forbidden_write("POST", _hdrs(), "203.0.113.9"))

    def test_no_real_ip_and_no_peer_fails_closed(self):
        self.assertTrue(wx.is_forbidden_write("POST", _hdrs()))

    def test_trusted_proxies_ignores_forged_headers_from_other_peers(self):
        forged = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="homelab-admin")
        self.assertTrue(wx.is_forbidden_write("POST", forged, "203.0.113.9"))
        self.assertTrue(wx.is_forbidden_write("POST", forged, "192.168.5.20"))
        self.assertTrue(wx.is_forbidden_write("POST", forged, None))
        self.assertFalse(wx.is_forbidden_write("POST", forged, NPM))
        offlan = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family")
        self.assertTrue(wx.is_forbidden_write("POST", offlan, NPM))

    def test_empty_trusted_proxies_fails_closed(self):
        old = wx.TRUSTED_PROXIES
        wx.TRUSTED_PROXIES = ()
        try:
            forged = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="homelab-admin")
            self.assertTrue(wx.is_forbidden_write("POST", forged, NPM))
        finally:
            wx.TRUSTED_PROXIES = old

    def test_json_content_type_required(self):
        self.assertTrue(wx.is_json_request(_hdrs(Content_Type="application/json; charset=utf-8")))
        self.assertFalse(wx.is_json_request(_hdrs(Content_Type="text/plain")))
        self.assertFalse(wx.is_json_request(_hdrs()))

    def test_offlan_family_post_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family")
        self.assertTrue(wx.is_forbidden_write("POST", h, NPM))

    def test_offlan_admin_post_allowed(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="homelab-admin")
        self.assertFalse(wx.is_forbidden_write("POST", h, NPM))

    def test_anonymous_offlan_post_forbidden(self):
        # /api/alert is a public carve-out — an anonymous POST must not slip through
        self.assertTrue(wx.is_forbidden_write("POST", _hdrs(X_Real_IP="203.0.113.9"), NPM))

    def test_lan_ip_with_family_session_is_admin(self):
        h = _hdrs(X_Real_IP="192.168.6.20", X_authentik_groups="family")
        self.assertFalse(wx.is_forbidden_write("POST", h, NPM))

    def test_untrusted_vlans_are_not_lan(self):
        for ip in ("192.168.5.33", "192.168.8.10", "192.168.90.4", "192.168.40.49"):
            self.assertTrue(wx.is_forbidden_write("POST", _hdrs(X_Real_IP=ip), NPM), ip)

    def test_garbage_real_ip_is_untrusted(self):
        self.assertTrue(wx.is_forbidden_write("POST", _hdrs(X_Real_IP="unix:"), NPM))

    def test_ipv6_real_ip_parses(self):
        self.assertFalse(wx.auth_context(_hdrs(X_Real_IP="2001:db8::1"), NPM)["trusted"])


if __name__ == "__main__":
    unittest.main()
