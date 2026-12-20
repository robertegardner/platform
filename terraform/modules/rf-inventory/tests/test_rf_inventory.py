import json
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import rf_inventory as rf  # noqa: E402

REG = os.path.join(os.path.dirname(__file__), "..", "..", "..", "registry")
SEED = os.path.join(REG, "rf_inventory.json")
DEVICES = os.path.join(REG, "devices.json")


def seed():
    with open(SEED) as fh:
        return json.load(fh)


def devices():
    with open(DEVICES) as fh:
        return json.load(fh)["devices"]


class RenderTest(unittest.TestCase):
    def test_svg_covers_every_node_and_edge(self):
        inv = seed()
        svg, w, h = rf.render_svg(inv)
        # one <g> group per node, one <path> wire per resolvable edge
        self.assertEqual(svg.count("<g "), len(inv["nodes"]))
        self.assertEqual(svg.count("<path "), len(inv["edges"]))
        self.assertGreater(w, 0)
        self.assertGreater(h, 0)

    def test_unknown_ref_does_not_crash(self):
        inv = seed()
        inv["nodes"].append({"id": "n-bad", "kind": "antenna", "ref_id": "nope", "x": 5, "y": 5})
        svg, _, _ = rf.render_svg(inv)
        self.assertIn("nope", svg)  # renders the ref id rather than throwing

    def test_empty_inventory(self):
        svg, w, h = rf.render_svg({"nodes": [], "edges": []})
        self.assertIn("empty", svg)

    def test_phone_html_is_self_contained(self):
        page = rf.render_phone_html(seed(), devices())
        self.assertTrue(page.startswith("<!doctype html>"))
        # no external network references (the only allowed http is the SVG xmlns)
        externals = [
            u for u in re.findall(r'https?://[^"\')\s]+', page)
            if "www.w3.org" not in u
        ]
        self.assertEqual(externals, [], f"unexpected external refs: {externals}")

    def test_svg_tags_edge_layers(self):
        svg, _, _ = rf.render_svg(seed())
        # the seed carries all three link layers after the USB/PoE rewiring
        for layer in ("rf", "usb", "power"):
            self.assertIn(f'data-layer="{layer}"', svg)
        # the new node kinds render as boxes with their kind label
        self.assertIn("USB-HUB", svg)
        self.assertIn("POE", svg)

    def test_phone_html_has_layer_toggle_and_summaries(self):
        page = rf.render_phone_html(seed(), devices())
        self.assertIn("Layers:", page)
        self.assertIn("PoE power budget", page)
        self.assertIn("USB bus load", page)
        # the toggle script keys off data-layer, present in the embedded svg
        self.assertIn('data-layer="power"', page)


class PowerTest(unittest.TestCase):
    def _inv(self, budget=10):
        return {
            "hosts": [{"id": "h", "draw_w": 4}],
            "lnas": [{"id": "l", "draw_w": 2}],
            "usb_hubs": [],
            "poe_sources": [{"id": "sw", "budget_w": budget}, {"id": "spl", "draw_w": 1}],
            "nodes": [
                {"id": "n-sw", "kind": "poe", "ref_id": "sw", "x": 0, "y": 0},
                {"id": "n-spl", "kind": "poe", "ref_id": "spl", "x": 1, "y": 0},
                {"id": "n-h", "kind": "host", "ref_id": "h", "x": 2, "y": 0},
                {"id": "n-l", "kind": "lna", "ref_id": "l", "x": 3, "y": 0},
            ],
            "edges": [
                {"from_node": "n-sw", "to_node": "n-spl", "link": "power"},
                {"from_node": "n-spl", "to_node": "n-l", "link": "power"},
                {"from_node": "n-sw", "to_node": "n-h", "link": "power"},
            ],
        }

    def test_multi_hop_rollup(self):
        # switch -> splitter(1) -> lna(2), and switch -> host(4)  == 7 W
        src = rf.compute_power(self._inv())["sources"]
        self.assertEqual(len(src), 1)
        self.assertEqual(src[0]["used_w"], 7.0)
        self.assertEqual(src[0]["pct"], 70)
        self.assertFalse(src[0]["over"])

    def test_over_budget_flag(self):
        src = rf.compute_power(self._inv(budget=5))["sources"]
        self.assertTrue(src[0]["over"])

    def test_splitter_without_budget_is_not_a_source(self):
        # only the node with budget_w is listed as a supplier
        src = rf.compute_power(self._inv())["sources"]
        self.assertEqual([s["id"] for s in src], ["n-sw"])

    def test_seed_power_excludes_staged(self):
        src = {s["id"]: s for s in rf.compute_power(seed())["sources"]}
        # The seed is a LIVING registry: assert invariants, not a wattage that
        # changes every time hardware moves (exact roll-ups are covered by the
        # synthetic fixtures above).
        self.assertIn("n-poe-goes-sw", src)
        for s in src.values():
            self.assertGreaterEqual(s["used_w"], 0)
            self.assertEqual(s["over"], s["used_w"] > s["budget_w"])
        # the staged attic PoE chain never appears in the live budget
        self.assertNotIn("n-st-poe-sw", src)


class UsbLoadTest(unittest.TestCase):
    def _inv(self, two=True):
        nodes = [
            {"id": "s1", "kind": "sdr", "ref_id": "a", "x": 0, "y": 0},
            {"id": "hub", "kind": "usb-hub", "ref_id": "hb", "x": 1, "y": 0},
            {"id": "host", "kind": "host", "ref_id": "h", "x": 2, "y": 0},
        ]
        edges = [
            {"from_node": "s1", "to_node": "hub", "to_port": "p1", "link": "usb"},
            {"from_node": "hub", "to_node": "host", "to_port": "bus1", "link": "usb"},
        ]
        if two:
            nodes.insert(1, {"id": "s2", "kind": "sdr", "ref_id": "b", "x": 0, "y": 1})
            edges.insert(1, {"from_node": "s2", "to_node": "hub", "to_port": "p2", "link": "usb"})
        return {
            "hosts": [{"id": "h", "name": "H"}], "usb_hubs": [{"id": "hb", "name": "hub"}],
            "lnas": [], "poe_sources": [], "nodes": nodes, "edges": edges,
        }

    def test_two_sdrs_on_one_bus_conflict(self):
        buses = rf.compute_usb_load(self._inv(two=True))["buses"]
        self.assertEqual(len(buses), 1)
        self.assertTrue(buses[0]["conflict"])
        self.assertEqual(sorted(buses[0]["sdrs"]), ["a", "b"])
        self.assertEqual(buses[0]["bus"], "bus1")

    def test_single_sdr_no_conflict(self):
        buses = rf.compute_usb_load(self._inv(two=False))["buses"]
        self.assertEqual(len(buses), 1)
        self.assertFalse(buses[0]["conflict"])

    def test_seed_conflict_flag_matches_sdr_count(self):
        # Living registry: which bus conflicts changes as dongles move, so pin
        # the rule (2+ SDRs on one bus = conflict), not a particular bus.
        buses = rf.compute_usb_load(seed())["buses"]
        self.assertTrue(buses)
        for b in buses:
            self.assertEqual(b["conflict"], len(b["sdrs"]) > 1, b)


class DriftTest(unittest.TestCase):
    def test_seed_has_no_drift(self):
        d = rf.compute_drift(seed(), devices())
        self.assertEqual(d["unplaced"], [])
        self.assertEqual(d["stale"], [])

    def test_unplaced_present_device(self):
        devs = {"newthing": {"present": True, "domain": "scanner", "role": "x"}}
        d = rf.compute_drift(seed(), devs)
        self.assertIn("newthing", d["unplaced"])

    def test_stale_when_device_absent(self):
        # a live (non-staged) sdr node pointing at a device not in devices.json
        inv = seed()
        inv["nodes"].append({"id": "n-ghost", "kind": "sdr", "ref_id": "ghost", "x": 1, "y": 1})
        d = rf.compute_drift(inv, devices())
        self.assertIn("ghost", d["stale"])

    def test_managed_or_paused_device_is_not_stale(self):
        inv = {"nodes": [{"id": "a", "kind": "sdr", "ref_id": "fleet"},
                         {"id": "b", "kind": "sdr", "ref_id": "resting"},
                         {"id": "c", "kind": "sdr", "ref_id": "gone"}]}
        devs = {"fleet": {"present": False, "managed_by": "sdr-fleet"},
                "resting": {"present": False, "paused": "antenna out"},
                "gone": {"present": False}}
        self.assertEqual(rf.compute_drift(inv, devs)["stale"], ["gone"])

    def test_staged_node_is_not_stale(self):
        inv = seed()
        inv["nodes"].append(
            {"id": "n-fut", "kind": "sdr", "ref_id": "future-dev", "x": 1, "y": 1, "staged": True}
        )
        d = rf.compute_drift(inv, devices())
        self.assertNotIn("future-dev", d["stale"])

    def test_weather_domain_not_unplaced(self):
        devs = {"davis-vantage": {"present": True, "domain": "weather", "role": "station"}}
        d = rf.compute_drift(seed(), devs)
        self.assertNotIn("davis-vantage", d["unplaced"])


class SaveValidateTest(unittest.TestCase):
    def test_save_bumps_version_and_stamps_date(self):
        inv = seed()
        before = inv.get("version", 0)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "rf_inventory.json")
            orig = rf.INVENTORY_PATH
            rf.INVENTORY_PATH = path
            try:
                ver = rf.save_inventory(inv)
                with open(path) as fh:
                    on_disk = json.load(fh)
            finally:
                rf.INVENTORY_PATH = orig
        self.assertEqual(ver, before + 1)
        self.assertEqual(on_disk["version"], before + 1)
        self.assertRegex(on_disk["updated"], r"^\d{4}-\d{2}-\d{2}$")

    def test_validate_accepts_seed(self):
        self.assertIsNone(rf.validate_inventory(seed()))

    def test_validate_rejects_missing_list(self):
        self.assertIsNotNone(rf.validate_inventory({"nodes": []}))

    def test_validate_rejects_bad_kind(self):
        inv = seed()
        inv["nodes"][0]["kind"] = "banana"
        self.assertIsNotNone(rf.validate_inventory(inv))

    def test_validate_rejects_duplicate_node_id(self):
        inv = seed()
        inv["nodes"].append(dict(inv["nodes"][0]))
        self.assertIsNotNone(rf.validate_inventory(inv))

    def test_validate_requires_new_libraries(self):
        inv = seed()
        del inv["usb_hubs"]
        self.assertIsNotNone(rf.validate_inventory(inv))

    def test_validate_accepts_new_kinds(self):
        inv = seed()
        inv["nodes"].append({"id": "n-new-hub", "kind": "usb-hub", "ref_id": "x", "x": 0, "y": 0})
        inv["nodes"].append({"id": "n-new-poe", "kind": "poe", "ref_id": "y", "x": 0, "y": 0})
        self.assertIsNone(rf.validate_inventory(inv))

    def test_validate_rejects_bad_link(self):
        inv = seed()
        inv["edges"][0]["link"] = "telepathy"
        self.assertIsNotNone(rf.validate_inventory(inv))



from email.message import Message  # noqa: E402


def _hdrs(**kw):
    """HTTPMessage-like (case-insensitive .get) from kwargs; '_' -> '-'."""
    m = Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


NPM = "192.168.40.49"


class AuthzTest(unittest.TestCase):
    def test_direct_lan_call_is_judged_by_peer_address(self):
        self.assertFalse(rf.is_forbidden_write("POST", _hdrs(), "192.168.6.50"))
        self.assertTrue(rf.is_forbidden_write("POST", _hdrs(), "203.0.113.9"))

    def test_no_real_ip_and_no_peer_fails_closed(self):
        self.assertTrue(rf.is_forbidden_write("POST", _hdrs()))

    def test_forged_headers_from_non_proxy_peer_ignored_by_default(self):
        forged = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="homelab-admin")
        self.assertTrue(rf.is_forbidden_write("POST", forged, "192.168.5.20"))
        self.assertTrue(rf.is_forbidden_write("POST", forged, "203.0.113.9"))
        self.assertTrue(rf.is_forbidden_write("POST", forged, None))
        self.assertFalse(rf.is_forbidden_write("POST", forged, NPM))

    def test_empty_trusted_proxies_fails_closed(self):
        old = rf.TRUSTED_PROXIES
        rf.TRUSTED_PROXIES = ()
        try:
            forged = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="homelab-admin")
            self.assertTrue(rf.is_forbidden_write("POST", forged, NPM))
        finally:
            rf.TRUSTED_PROXIES = old

    def test_json_content_type_required(self):
        self.assertTrue(rf.is_json_request(_hdrs(Content_Type="application/json")))
        self.assertFalse(rf.is_json_request(_hdrs(Content_Type="application/x-www-form-urlencoded")))
        self.assertFalse(rf.is_json_request(_hdrs()))

    def test_get_never_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family|users")
        self.assertFalse(rf.is_forbidden_write("GET", h, NPM))

    def test_offlan_family_post_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family|users")
        self.assertTrue(rf.is_forbidden_write("POST", h, NPM))

    def test_offlan_admin_post_allowed(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="rgardner",
                  X_authentik_groups="family|homelab-admin")
        self.assertFalse(rf.is_forbidden_write("POST", h, NPM))

    def test_offlan_no_identity_post_forbidden(self):
        # public carve-out path reached anonymously from the internet
        self.assertTrue(rf.is_forbidden_write("POST", _hdrs(X_Real_IP="203.0.113.9"), NPM))

    def test_lan_ip_with_family_session_is_admin(self):
        h = _hdrs(X_Real_IP="192.168.6.50", X_authentik_username="kid",
                  X_authentik_groups="family")
        self.assertFalse(rf.is_forbidden_write("PUT", h, NPM))
        self.assertTrue(rf.auth_context(h, NPM)["admin"])

    def test_tailnet_ip_trusted(self):
        self.assertTrue(rf.auth_context(_hdrs(X_Real_IP="100.64.0.7"), NPM)["trusted"])

    def test_garbage_real_ip_is_untrusted(self):
        for bad in ("unix:", "not-an-ip", "192.168.6"):
            self.assertFalse(rf.auth_context(_hdrs(X_Real_IP=bad), NPM)["trusted"], bad)
            self.assertTrue(rf.is_forbidden_write("POST", _hdrs(X_Real_IP=bad), NPM), bad)

    def test_ipv6_real_ip_parses(self):
        self.assertFalse(rf.auth_context(_hdrs(X_Real_IP="2001:db8::1"), NPM)["trusted"])

    def test_admin_substring_group_does_not_count(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="homelab-admins")
        self.assertTrue(rf.is_forbidden_write("DELETE", h, NPM))

    def test_context_shape(self):
        ctx = rf.auth_context(_hdrs(X_Real_IP="203.0.113.9", X_authentik_username="u",
                                    X_authentik_groups="a|b"), NPM)
        self.assertEqual(ctx, {"real_ip": "203.0.113.9", "user": "u", "groups": ["a", "b"],
                               "trusted": False, "admin": False})


if __name__ == "__main__":
    unittest.main()
