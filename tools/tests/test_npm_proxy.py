"""Unit tests for tools/npm-proxy.py clone/open-host helpers (S-07)."""
import importlib.util
import os
import unittest

PATH = os.path.join(os.path.dirname(__file__), "..", "npm-proxy.py")
_spec = importlib.util.spec_from_file_location("npm_proxy", PATH)
npm_proxy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(npm_proxy)


class NpmProxyTest(unittest.TestCase):
    def test_clone_preserves_npmplus_auth_and_omits_legacy_access_list_id(self):
        src = {
            "id": 38,
            "domain_names": ["radio.rg2.io"],
            "forward_scheme": "http",
            "forward_host": "192.168.6.84",
            "forward_port": 8080,
            "certificate_id": 12,
            "ssl_forced": True,
            "access_list_id": 5,
            "npmplus_auth_request": "authentik",
            "npmplus_access_list_ids": [5],
            "npmplus_access_list_type": "custom",
            "meta": {"nginx_online": True},
            "locations": [],
        }
        p = npm_proxy.build_clone_payload(src, "fm.rg2.io", "192.168.6.84", 8092)
        self.assertEqual(p["domain_names"], ["fm.rg2.io"])
        self.assertEqual((p["forward_host"], p["forward_port"]), ("192.168.6.84", 8092))
        self.assertEqual(p["npmplus_auth_request"], "authentik")
        self.assertEqual(p["npmplus_access_list_ids"], [5])
        self.assertEqual(p["npmplus_access_list_type"], "custom")
        self.assertNotIn("access_list_id", p)
        self.assertNotIn("id", p)
        self.assertFalse(npm_proxy.is_host_open(p))

    def test_is_host_open_detects_missing_auth_or_acl(self):
        self.assertTrue(npm_proxy.is_host_open({}))
        self.assertTrue(npm_proxy.is_host_open({"npmplus_auth_request": "none", "npmplus_access_list_ids": [5]}))
        self.assertTrue(npm_proxy.is_host_open({"npmplus_auth_request": "authentik", "npmplus_access_list_ids": []}))
        self.assertFalse(npm_proxy.is_host_open({"npmplus_auth_request": "authentik", "npmplus_access_list_ids": [5]}))


if __name__ == "__main__":
    unittest.main()
