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


class AuthzTest(unittest.TestCase):
    def test_direct_lan_call_without_real_ip_is_trusted(self):
        self.assertFalse(wx.is_forbidden_write("POST", _hdrs()))

    def test_offlan_family_post_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family")
        self.assertTrue(wx.is_forbidden_write("POST", h))

    def test_offlan_admin_post_allowed(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="homelab-admin")
        self.assertFalse(wx.is_forbidden_write("POST", h))

    def test_anonymous_offlan_post_forbidden(self):
        # /api/alert is a public carve-out — an anonymous POST must not slip through
        self.assertTrue(wx.is_forbidden_write("POST", _hdrs(X_Real_IP="203.0.113.9")))

    def test_lan_ip_with_family_session_is_admin(self):
        h = _hdrs(X_Real_IP="192.168.1.20", X_authentik_groups="family")
        self.assertFalse(wx.is_forbidden_write("POST", h))

    def test_garbage_real_ip_is_untrusted(self):
        self.assertTrue(wx.is_forbidden_write("POST", _hdrs(X_Real_IP="unix:")))

    def test_ipv6_real_ip_parses(self):
        self.assertFalse(wx.auth_context(_hdrs(X_Real_IP="2001:db8::1"))["trusted"])


if __name__ == "__main__":
    unittest.main()
