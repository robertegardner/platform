import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import dashboard  # noqa: E402


def healthy_domains():
    return {
        "distribution": {"state": "ok", "mounts": [
            {"name": "/wx.mp3"}, {"name": "/fm.mp3"}, {"name": "/ems.mp3"}]},
        "radio": {"state": "ok", "headline": "100.7 KGMO"},
        "scanner": {"state": "ok", "modes": [
            {"name": "P25", "active": True}, {"name": "ATC", "active": False}]},
        "ais": {"state": "ok", "headline": "2 vessels in view",
                "metrics": [{"label": "msg/min", "value": "62"}]},
        "satellite": {"state": "ok", "detail": "12m ago · 40 GB free"},
        "adsb": {"state": "ok", "headline": "31 aircraft"},
    }


class BuildFleetTest(unittest.TestCase):
    def setUp(self):
        dashboard._FLEET_SINCE.clear()

    def rows_by_name(self, tile):
        return {r["name"]: r for r in tile["rows"]}

    def test_all_healthy(self):
        t = dashboard.build_fleet(healthy_domains(), now=1000)
        self.assertEqual(t["state"], "ok")
        self.assertEqual(t["headline"], f"{len(t['rows'])}/{len(t['rows'])} receivers healthy")
        self.assertEqual(t["detail"], "all receivers healthy")
        self.assertTrue(all(r["state"] == "ok" for r in t["rows"]))

    def test_wx_mount_missing_is_a_red_nwr_row(self):
        d = healthy_domains()
        d["distribution"]["mounts"] = [{"name": "/fm.mp3"}, {"name": "/ems.mp3"}]
        t = dashboard.build_fleet(d, now=1000)
        rows = self.rows_by_name(t)
        self.assertEqual(rows["NWR001"]["state"], "down")
        self.assertIn("/wx.mp3 off air", rows["NWR001"]["detail"])
        self.assertEqual(t["state"], "down")
        self.assertIn("NWR001", t["detail"])

    def test_icecast_down_blames_no_receiver(self):
        d = healthy_domains()
        d["distribution"] = {"state": "down", "mounts": []}
        t = dashboard.build_fleet(d, now=1000)
        rows = self.rows_by_name(t)
        self.assertEqual(rows["NWR001"]["state"], "unknown")
        self.assertEqual(rows["dx-R2"]["state"], "unknown")
        # unknown degrades the tile to warn, never to down
        self.assertEqual(t["state"], "warn")

    def test_dark_duration_accumulates(self):
        d = healthy_domains()
        d["distribution"]["mounts"] = [{"name": "/fm.mp3"}]
        dashboard.build_fleet(d, now=1000)
        t = dashboard.build_fleet(d, now=1000 + 7200)
        rows = self.rows_by_name(t)
        self.assertIn("dark 2h", rows["NWR001"]["detail"])
        # recovery clears the clock
        t = dashboard.build_fleet(healthy_domains(), now=1000 + 7300)
        self.assertNotIn("NWR001", dashboard._FLEET_SINCE)

    def test_ais_zero_rate_warns_stall(self):
        d = healthy_domains()
        d["ais"]["metrics"] = [{"label": "msg/min", "value": "0"}]
        t = dashboard.build_fleet(d, now=1000)
        rows = self.rows_by_name(t)
        self.assertEqual(rows["AIS001"]["state"], "warn")
        self.assertIn("stall", rows["AIS001"]["detail"])
        self.assertEqual(t["state"], "warn")

    def test_backend_down_rows(self):
        d = healthy_domains()
        d["scanner"] = {"state": "down", "detail": "unreachable"}
        d["adsb"] = {"state": "down"}
        d["satellite"] = {"state": "down", "detail": "archive empty"}
        t = dashboard.build_fleet(d, now=1000)
        rows = self.rows_by_name(t)
        for name in ("Airspy R2", "RTL 1090+978", "GOES XTR"):
            self.assertEqual(rows[name]["state"], "down", name)
        self.assertEqual(t["state"], "down")

    def test_active_mode_shown_for_discone(self):
        t = dashboard.build_fleet(healthy_domains(), now=1000)
        rows = self.rows_by_name(t)
        self.assertEqual(rows["Airspy R2"]["detail"], "mode: P25")

    def test_decommissioned_meteor_has_no_row_tile_or_poller(self):
        # Meteor LRPT was decommissioned 2026-11-17 and its dongle unplugged: a
        # receiver row that could only ever say "ok" (and a tile predicting
        # passes nothing will capture) must not come back.
        t = dashboard.build_fleet(healthy_domains(), now=1000)
        self.assertFalse([r for r in t["rows"] if "Meteor" in r["role"] or "SmarTee" in r["name"]])
        self.assertNotIn("meteor", dashboard.POLLERS)
        self.assertNotIn("meteor", dashboard.PAGE.lower())

    def test_missing_domains_never_raise(self):
        t = dashboard.build_fleet({}, now=1000)
        self.assertTrue(t["rows"])
        self.assertIn(t["state"], ("warn", "down"))


if __name__ == "__main__":
    unittest.main()
