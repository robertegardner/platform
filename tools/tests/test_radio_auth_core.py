import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import radio_auth_core as core  # noqa: E402

REGISTRY = os.path.join(os.path.dirname(__file__), "..", "..", "terraform", "registry", "auth.json")

TEMPLATE = {"authorization_flow": "flow-a", "invalidation_flow": "flow-i",
            "property_mappings": ["m1", "m2"], "access_token_validity": "hours=24",
            "certificate": None}


def live_host(**over):
    h = {"id": 60, "domain_names": ["goes.rg2.io"], "forward_scheme": "http",
         "forward_host": "192.168.6.85", "forward_port": 8095,
         "npmplus_auth_request": "none", "npmplus_access_list_ids": [],
         "npmplus_access_list_type": "public", "locations": []}
    h.update(over)
    return h


GOES = {"npm_id": 60, "access": "listen",
        "public_paths": ["/api/goes/latest", "/api/goes/image/"]}


class RegistryTest(unittest.TestCase):
    def test_real_registry_loads(self):
        reg = core.load_registry(REGISTRY)
        self.assertEqual(len(reg["hosts"]), 12)  # p25.rg2.io retired in PR 6
        self.assertEqual(reg["hosts"]["scanner.rg2.io"]["access"], "admin")

    def test_bad_access_rejected(self):
        bad = {"lan_cidrs": ["192.168.0.0/16"], "acl_name": "x", "groups": {"listen": ["f"], "admin": ["a"]},
               "outposts": ["o"], "template_provider": "t", "app_group": "g",
               "hosts": {"x.rg2.io": {"npm_id": 1, "access": "root"}}}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(bad, fh)
        with self.assertRaises(ValueError):
            core.load_registry(fh.name)

    def test_bad_cidr_rejected(self):
        reg = json.load(open(REGISTRY))
        reg["lan_cidrs"] = ["192.168.0.0/33"]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(reg, fh)
        with self.assertRaises(ValueError):
            core.load_registry(fh.name)


class AuthentikPayloadTest(unittest.TestCase):
    def test_names(self):
        self.assertEqual(core.app_slug("radio.rg2.io"), "radio-radio")
        self.assertEqual(core.provider_name("ems.rg2.io"), "radio-auth: ems.rg2.io")

    def test_provider_payload(self):
        p = core.provider_payload("ems.rg2.io", TEMPLATE)
        self.assertEqual(p["mode"], "forward_single")
        self.assertEqual(p["external_host"], "https://ems.rg2.io")
        self.assertTrue(p["intercept_header_auth"])
        self.assertEqual(p["authorization_flow"], "flow-a")
        self.assertEqual(p["invalidation_flow"], "flow-i")
        self.assertEqual(p["property_mappings"], ["m1", "m2"])
        self.assertEqual(p["name"], "radio-auth: ems.rg2.io")

    def test_app_payload(self):
        a = core.app_payload("ems.rg2.io", 91)
        self.assertEqual(a, {"name": "Radio · ems.rg2.io", "slug": "radio-ems",
                             "provider": 91, "group": "Radio Platform",
                             "policy_engine_mode": "any",
                             "meta_launch_url": "https://ems.rg2.io/"})

    def test_binding_groups(self):
        groups = {"listen": ["family", "homelab-admin"], "admin": ["homelab-admin"]}
        self.assertEqual(core.binding_groups({"access": "listen"}, groups), ["family", "homelab-admin"])
        self.assertEqual(core.binding_groups({"access": "admin"}, groups), ["homelab-admin"])

    def test_outpost_union_preserves_order(self):
        self.assertEqual(core.outpost_union([78, 77, 75], [91, 77]), [78, 77, 75, 91])
        self.assertEqual(core.outpost_union([78, 77], [77]), [78, 77])


class NpmPatchTest(unittest.TestCase):
    def test_acl_payload(self):
        p = core.acl_payload("radio-lan", ["192.168.0.0/16", "100.64.0.0/10"], [])
        self.assertTrue(p["satisfy_any"])
        self.assertFalse(p["pass_auth"])
        self.assertEqual(p["items"], [])
        self.assertEqual(p["clients"], [{"address": "192.168.0.0/16", "directive": "allow"},
                                        {"address": "100.64.0.0/10", "directive": "allow"}])

    def test_acl_payload_exclude_denies_first(self):
        p = core.acl_payload("radio-lan", ["192.168.0.0/16"], ["192.168.6.10"])
        self.assertEqual(p["clients"][0], {"address": "192.168.6.10", "directive": "deny"})

    def test_enable_patch_sets_auth_acl_and_locations(self):
        p = core.npm_enable_patch(live_host(), GOES, 5)
        self.assertEqual(p["npmplus_auth_request"], "authentik")
        self.assertEqual(p["npmplus_access_list_ids"], [5])
        self.assertEqual(p["npmplus_access_list_type"], "custom")
        self.assertNotIn("access_list_id", p)
        self.assertEqual([l["path"] for l in p["locations"]], ["/api/goes/latest", "/api/goes/image/"])
        for loc in p["locations"]:
            self.assertEqual(loc["npmplus_auth_request"], "none")
            self.assertEqual(loc["npmplus_access_list_type"], "public")

    def test_public_location_copies_forward_target(self):
        h = live_host(forward_host="radio.srvr", forward_port=8081, forward_scheme="https")
        loc = core.npm_enable_patch(h, GOES, 5)["locations"][0]
        self.assertEqual((loc["forward_scheme"], loc["forward_host"], loc["forward_port"]),
                         ("https", "radio.srvr", 8081))

    def test_npm_patch_none_when_converged(self):
        first = core.npm_enable_patch(live_host(), GOES, 5)
        converged = live_host(**first)
        self.assertIsNone(core.npm_enable_patch(converged, GOES, 5))

    def test_enable_keeps_foreign_locations(self):
        foreign = {"path": "/healthz", "forward_scheme": "http", "forward_host": "x",
                   "forward_port": 1, "npmplus_auth_request": "none",
                   "npmplus_access_list_ids": [], "npmplus_access_list_type": "public"}
        p = core.npm_enable_patch(live_host(locations=[foreign]), GOES, 5)
        self.assertEqual(p["locations"][0], foreign)
        self.assertEqual(len(p["locations"]), 3)

    def test_enable_handles_null_locations(self):
        p = core.npm_enable_patch(live_host(locations=None), {"npm_id": 60, "access": "listen"}, 5)
        self.assertEqual(p["locations"], [])

    def test_disable_patch_keeps_foreign_locations(self):
        foreign = {"path": "/healthz", "forward_scheme": "http", "forward_host": "x",
                   "forward_port": 1, "npmplus_auth_request": "none",
                   "npmplus_access_list_ids": [], "npmplus_access_list_type": "public"}
        enabled = live_host(**core.npm_enable_patch(live_host(locations=[foreign]), GOES, 5))
        p = core.npm_disable_patch(enabled, GOES)
        self.assertEqual(p["npmplus_auth_request"], "none")
        self.assertEqual(p["npmplus_access_list_ids"], [])
        self.assertEqual(p["npmplus_access_list_type"], "public")
        self.assertEqual(p["locations"], [foreign])

    def test_disable_none_when_already_open(self):
        self.assertIsNone(core.npm_disable_patch(live_host(), GOES))


class ReviewFixesTest(unittest.TestCase):
    # final-review #2: NPM must strip client-forged X-authentik-* and X-Real-IP on every host
    def test_with_strip_appends_once_and_keeps_existing(self):
        out = core.with_strip("client_max_body_size 0;")
        self.assertTrue(out.startswith("client_max_body_size 0;"))
        self.assertIn("more_clear_input_headers 'X-authentik-*';", out)
        self.assertIn("more_clear_input_headers 'X-Real-IP';", out)
        self.assertEqual(core.with_strip(out), out)

    def test_with_strip_upgrades_legacy_block_without_duplicating(self):
        legacy = "# radio-auth: strip client-forged identity headers\nmore_clear_input_headers 'X-authentik-*';\n"
        upgraded = core.with_strip(legacy)
        self.assertEqual(upgraded.count(core.STRIP_MARK), 1)
        self.assertIn("more_clear_input_headers 'X-authentik-*';", upgraded)
        self.assertIn("more_clear_input_headers 'X-Real-IP';", upgraded)
        self.assertEqual(core.with_strip(upgraded), upgraded)

    def test_no_forwarded_trust_added_once(self):
        out = core.with_no_forwarded_trust("client_max_body_size 0;")
        self.assertTrue(out.startswith("client_max_body_size 0;"))
        self.assertEqual(out.count("set_real_ip_from 127.0.0.1;"), 1)
        self.assertEqual(core.with_no_forwarded_trust(out), out)
        self.assertIn("set_real_ip_from 127.0.0.1;", core.with_no_forwarded_trust(None))

    def test_no_forwarded_trust_keeps_a_hosts_own_list(self):
        own = "set_real_ip_from 192.168.6.7/32;\n"
        self.assertEqual(core.with_no_forwarded_trust(own), own)
        commented = "# set_real_ip_from 10.0.0.0/8;\n"
        self.assertIn("set_real_ip_from 127.0.0.1;",
                      core.with_no_forwarded_trust(commented))

    def test_host_config_carries_strip_and_no_trust_and_converges(self):
        cfg = core.host_config({"advanced_config": ""}, None)
        self.assertIn(core.STRIP_REALIP_LINE, cfg)
        self.assertIn("set_real_ip_from 127.0.0.1;", cfg)
        self.assertEqual(core.host_config({"advanced_config": cfg}, None), cfg)

    def test_with_strip_handles_empty_and_none(self):
        self.assertIn("more_clear_input_headers", core.with_strip(""))
        self.assertIn("more_clear_input_headers", core.with_strip(None))

    def test_enable_patch_carries_strip(self):
        p = core.npm_enable_patch(live_host(), GOES, 5)
        self.assertIn("more_clear_input_headers", p["advanced_config"])

    def test_enable_not_converged_without_strip(self):
        first = core.npm_enable_patch(live_host(), GOES, 5)
        stale = live_host(**{k: v for k, v in first.items() if k != "advanced_config"})
        self.assertIsNotNone(core.npm_enable_patch(stale, GOES, 5))

    def test_harden_patch_for_open_host(self):
        p = core.npm_harden_patch(live_host())
        self.assertEqual(set(p), {"advanced_config"})
        self.assertIsNone(core.npm_harden_patch(live_host(**p)))

    def test_disable_keeps_strip(self):
        enabled = live_host(**core.npm_enable_patch(live_host(), GOES, 5))
        self.assertNotIn("advanced_config", core.npm_disable_patch(enabled, GOES))

    # final-review #4: never trust a list filter blindly
    def test_pick_exact(self):
        res = [{"name": "radio-auth: rf.rg2.io"}, {"name": "radio-auth: wx.rg2.io"}]
        self.assertEqual(core.pick_exact(res, "name", "RADIO-AUTH: WX.rg2.io"), res[1])
        self.assertIsNone(core.pick_exact(res, "name", "radio-auth: ems.rg2.io"))
        self.assertIsNone(core.pick_exact([], "name", "x"))

    # final-review #5: bindings converge both ways, only for managed groups
    def test_binding_changes_add_and_remove(self):
        have = {"family": "b1", "homelab-admin": "b2", "jellyfin": "b3"}
        add, remove = core.binding_changes(have, ["homelab-admin"], {"family", "homelab-admin"})
        self.assertEqual(add, [])
        self.assertEqual(remove, ["b1"])

    def test_binding_changes_adds_missing_in_order(self):
        add, remove = core.binding_changes({}, ["family", "homelab-admin"], {"family", "homelab-admin"})
        self.assertEqual(add, ["family", "homelab-admin"])
        self.assertEqual(remove, [])


class AndroidSigninTest(unittest.TestCase):
    def test_registry_has_federation_and_client(self):
        reg = core.load_registry(REGISTRY)
        self.assertEqual(reg["federate"], ["radio-android"])
        self.assertEqual(reg["oauth_clients"]["radio-android"]["access"], "listen")

    def test_federate_must_name_an_oauth_client(self):
        reg = json.load(open(REGISTRY))
        reg["federate"] = ["nope"]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump(reg, fh)
        with self.assertRaises(ValueError):
            core.load_registry(fh.name)

    def test_provider_patch_always_sends_mode(self):
        self.assertEqual(core.provider_patch({"jwt_federation_providers": [94]}),
                         {"jwt_federation_providers": [94], "mode": "forward_single"})

    def test_federation_union_keeps_foreign(self):
        self.assertEqual(core.outpost_union([12, 94], [94]), [12, 94])
        self.assertEqual(core.outpost_union([12], [94]), [12, 94])

    def test_oauth_client_patch_sets_missing_grants(self):
        want = {"grant_types": ["authorization_code", "refresh_token"]}
        self.assertEqual(core.oauth_client_patch({"grant_types": []}, want),
                         {"grant_types": ["authorization_code", "refresh_token"]})

    def test_oauth_client_patch_none_when_converged_in_any_order(self):
        want = {"grant_types": ["authorization_code", "refresh_token"]}
        self.assertIsNone(core.oauth_client_patch(
            {"grant_types": ["refresh_token", "authorization_code"]}, want))


RADIO = {"npm_id": 38, "access": "listen",
         "proxy_paths": {"/fm.mp3": "http://192.168.6.82:8000"}}


class ProxyPathTest(unittest.TestCase):
    """proxy_paths: a gated location forwarded to ANOTHER backend (same-origin
    stream for radio.rg2.io - a crossorigin=anonymous <audio> sends no cookie
    to icecast.rg2.io, so off-LAN it got the Authentik 302)."""

    def test_real_registry_radio_proxies_fm(self):
        reg = core.load_registry(REGISTRY)
        self.assertEqual(reg["hosts"]["radio.rg2.io"]["proxy_paths"],
                         {"/fm.mp3": "http://192.168.6.82:8000"})

    def test_enable_adds_gated_proxy_location(self):
        p = core.npm_enable_patch(live_host(), RADIO, 5)
        self.assertEqual(p["locations"], [{
            "path": "/fm.mp3", "forward_scheme": "http", "forward_host": "192.168.6.82",
            "forward_port": 8000, "npmplus_auth_request": "authentik",
            "npmplus_access_list_ids": [5], "npmplus_access_list_type": "custom"}])

    def test_host_with_proxied_stream_is_unbuffered(self):
        """NPM's proxy buffering delivers /fm.mp3 in ~2 s blocks; the page stutters."""
        p = core.npm_enable_patch(live_host(), RADIO, 5)
        self.assertIn("\nproxy_buffering off;\n", p["advanced_config"])
        self.assertIn(core.STRIP_MARK, p["advanced_config"])
        self.assertIn("proxy_buffering off;",
                      core.npm_harden_patch(live_host(), RADIO)["advanced_config"])

    def test_enabled_but_buffered_host_is_repatched(self):
        """A host enabled before this rule must not read as converged."""
        first = core.npm_enable_patch(live_host(), RADIO, 5)
        first["advanced_config"] = core.with_strip("")
        again = core.npm_enable_patch(live_host(**first), RADIO, 5)
        self.assertIn("proxy_buffering off;", again["advanced_config"])

    def test_hand_set_unbuffered_lines_are_left_alone(self):
        hand = "proxy_buffering off; proxy_request_buffering off;".replace("; ", ";\n") + "\n"
        self.assertEqual(core.with_unbuffered(hand), hand)
        self.assertEqual(core.with_unbuffered("# proxy_buffering off;\n").count("proxy_buffering off;"), 2)
        one_line = "proxy_buffering off; proxy_request_buffering off;\n"
        self.assertEqual(core.with_unbuffered(one_line), one_line)
        self.assertEqual(core.with_unbuffered("proxy_buffering on;\n"), "proxy_buffering on;\n")

    def test_host_without_proxy_paths_is_not_touched(self):
        self.assertNotIn("proxy_buffering", core.npm_enable_patch(live_host(), GOES, 5)["advanced_config"])
        self.assertNotIn("proxy_buffering", core.npm_harden_patch(live_host(), GOES)["advanced_config"])

    def test_proxy_converges(self):
        first = core.npm_enable_patch(live_host(), RADIO, 5)
        self.assertIsNone(core.npm_enable_patch(live_host(**first), RADIO, 5))

    def test_proxy_reconverges_on_acl_change(self):
        first = core.npm_enable_patch(live_host(), RADIO, 5)
        p = core.npm_enable_patch(live_host(**first), RADIO, 6)
        self.assertEqual(p["locations"][0]["npmplus_access_list_ids"], [6])

    def test_proxy_and_public_paths_coexist(self):
        entry = dict(GOES, proxy_paths={"/fm.mp3": "https://ice:8443"})
        p = core.npm_enable_patch(live_host(), entry, 5)
        self.assertEqual([l["path"] for l in p["locations"]],
                         ["/api/goes/latest", "/api/goes/image/", "/fm.mp3"])
        fm = p["locations"][2]
        self.assertEqual((fm["forward_scheme"], fm["forward_host"], fm["forward_port"]),
                         ("https", "ice", 8443))

    def test_disable_keeps_proxy_path_open(self):
        enabled = live_host(**core.npm_enable_patch(live_host(), RADIO, 5))
        p = core.npm_disable_patch(enabled, RADIO)
        self.assertEqual(len(p["locations"]), 1)
        self.assertEqual(p["locations"][0]["forward_host"], "192.168.6.82")
        self.assertEqual(p["locations"][0]["npmplus_auth_request"], "none")
        self.assertEqual(p["locations"][0]["npmplus_access_list_type"], "public")

    def test_bad_proxy_paths_rejected(self):
        for bad in ({"fm.mp3": "http://h:1"}, {"/fm.mp3": "h:1"},
                    {"/fm.mp3": "http://h"}, {"/fm.mp3": "ftp://h:1"}):
            reg = json.load(open(REGISTRY))
            reg["hosts"]["radio.rg2.io"]["proxy_paths"] = bad
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump(reg, fh)
            with self.assertRaises(ValueError, msg=str(bad)):
                core.load_registry(fh.name)


if __name__ == "__main__":
    unittest.main()
