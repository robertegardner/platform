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


if __name__ == "__main__":
    unittest.main()
