"""Registry validation (tools/validate_registry.py) + template checks."""
import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import check_templates as ct  # noqa: E402
import validate_registry as vr  # noqa: E402


def dev(**kw):
    d = {"present": True, "domain": "radio", "role": "fm"}
    d.update(kw)
    return d


class DevicesTest(unittest.TestCase):
    def test_real_repo_is_clean(self):
        errs, files = vr.validate()
        self.assertEqual(errs, [])
        self.assertIn("devices.json", files)

    def test_present_must_be_boolean(self):
        errs = vr.check_devices({"devices": {"a": dev(present="yes")}})
        self.assertEqual(len(errs), 1)

    def test_port_clash_on_same_host_only(self):
        clash = {"a": dev(host="h1", port=1234), "b": dev(host="h1", port=1234)}
        self.assertTrue(any("already used" in e for e in vr.check_devices({"devices": clash})))
        ok = {"a": dev(host="h1", port=1234), "b": dev(host="h2", port=1234)}
        self.assertEqual(vr.check_devices({"devices": ok}), [])

    def test_absent_devices_do_not_clash(self):
        seats = {"a": dev(host="h1", port=1234, serial="AIS001"),
                 "b": dev(present=False, host="h1", port=1234, serial="AIS001")}
        self.assertEqual(vr.check_devices({"devices": seats}), [])

    def test_one_dongle_cannot_be_present_twice(self):
        seats = {"a": dev(host="h1", serial="AIS001"), "b": dev(host="h2", serial="AIS001")}
        self.assertTrue(any("serial" in e for e in vr.check_devices({"devices": seats})))

    def test_paused_or_managed_device_must_not_be_present(self):
        for key in ("paused", "managed_by"):
            errs = vr.check_devices({"devices": {"a": dev(**{key: "x"})}})
            self.assertTrue(any("contradictory" in e for e in errs), key)

    def test_retired_device_must_not_be_present_or_paused(self):
        errs = vr.check_devices({"devices": {"a": dev(retired="gone")}})
        self.assertTrue(any("'retired' are contradictory" in e for e in errs))
        errs = vr.check_devices({"devices": {"a": dev(present=False, retired="x", paused="y")}})
        self.assertTrue(any("'retired' and 'paused'" in e for e in errs))
        self.assertEqual(vr.check_devices({"devices": {"a": dev(present=False, retired="x")}}), [])

    def test_unknown_wire_format(self):
        errs = vr.check_devices({"devices": {"a": dev(wire_format="CF32")}})
        self.assertTrue(any("wire_format" in e for e in errs))


class DecommissionedStateTest(unittest.TestCase):
    """Pins what the committed registries say about Meteor (decommissioned
    2026-11-17) and AIS (paused, not running). Root main.tf builds every module's
    device set from `present`, so these are what keep an apply from laying the
    units back down."""

    @classmethod
    def setUpClass(cls):
        import json
        cls.devices = json.loads((vr.REGISTRY / "devices.json").read_text())["devices"]
        cls.inv = json.loads((vr.REGISTRY / "rf_inventory.json").read_text())

    def test_meteor_seat_is_retired(self):
        d = self.devices["nooelec-wx"]
        self.assertIs(d["present"], False)
        self.assertIn("DECOMMISSIONED", d["retired"])
        self.assertNotIn("paused", d)

    def test_wxsat_domain_renders_nothing(self):
        # Empty wxsat domain = pi-wxsat's `provision` is count 0 and its `retire`
        # (stop + disable) applies; radio-compute skips its wxsat block.
        live = [k for k, d in self.devices.items() if d["present"] and d["domain"] == "wxsat"]
        self.assertEqual(live, [])

    def test_no_present_device_on_a_meteor_or_ais_role(self):
        live = [k for k, d in self.devices.items()
                if d["present"] and d["role"] in ("meteor-lrpt", "ais")]
        self.assertEqual(live, [])

    def test_ais_attic_seat_is_paused_not_retired(self):
        d = self.devices["rtl-v4-ais-attic"]
        self.assertIs(d["present"], False)
        self.assertTrue(d["paused"])
        self.assertNotIn("retired", d)

    def test_poolpi_still_serves_the_weather_radio(self):
        d = self.devices["nooelec-nwr"]
        self.assertIs(d["present"], True)
        self.assertEqual((d["host"], d["port"]), ("poolpi.srvr", 55006))

    def test_meteor_chain_is_not_drawn_live(self):
        nodes = {n["id"]: n for n in self.inv["nodes"]}
        for nid in ("n-ant-vdipole", "n-lna-noaa", "n-sdr-meteor"):
            self.assertTrue(nodes[nid].get("staged"), nid)
        # the unplugged dongle is wired to no host
        usb = [e["id"] for e in self.inv["edges"]
               if e["from_node"] == "n-sdr-meteor" and e.get("link") == "usb"]
        self.assertEqual(usb, [])

    def test_poolpi_note_no_longer_denies_the_watchdog(self):
        host = next(h for h in self.inv["hosts"] if h["id"] == "host-poolpi")
        self.assertNotIn("No dongle-wedge watchdog", host["notes"])
        self.assertIn("sdr-source-watch", host["notes"])


class AuthTest(unittest.TestCase):
    BASE = {"lan_cidrs": ["192.168.6.0/24", "100.64.0.0/10"],
            "groups": {"listen": [], "admin": []},
            "hosts": {"a.example": {"npm_id": 1, "access": "listen"}}}

    def auth(self, **kw):
        d = {k: (dict(v) if isinstance(v, dict) else list(v)) for k, v in self.BASE.items()}
        d.update(kw)
        return d

    def test_baseline_ok(self):
        self.assertEqual(vr.check_auth(self.auth()), [])

    def test_supernet_is_rejected(self):
        errs = vr.check_auth(self.auth(lan_cidrs=["192.168.0.0/16"]))
        self.assertTrue(any("wider than a /24" in e for e in errs))

    def test_host_bits_and_garbage_rejected(self):
        self.assertTrue(vr.check_auth(self.auth(lan_cidrs=["192.168.6.1/24"])))
        self.assertTrue(vr.check_auth(self.auth(lan_cidrs=["lan"])))

    def test_duplicate_npm_id_and_unknown_access(self):
        hosts = {"a": {"npm_id": 1, "access": "listen"}, "b": {"npm_id": 1, "access": "root"}}
        errs = vr.check_auth(self.auth(hosts=hosts))
        self.assertTrue(any("duplicates" in e for e in errs))
        self.assertTrue(any("not a defined group" in e for e in errs))

    def test_bare_slash_public_path_rejected(self):
        hosts = {"a": {"npm_id": 1, "access": "listen", "public_paths": ["/"]}}
        self.assertTrue(any("public" in e for e in vr.check_auth(self.auth(hosts=hosts))))

    def test_app_default_must_match(self):
        same = 'DEFAULT_TRUSTED_CIDRS = (\n "192.168.6.0/24,"\n "100.64.0.0/10,127.0.0.0/8")'
        self.assertEqual(vr.check_auth(self.auth(), {"app.py": same}), [])
        drift = 'DEFAULT_TRUSTED_CIDRS = ("192.168.6.0/24,192.168.5.0/24,100.64.0.0/10")'
        errs = vr.check_auth(self.auth(), {"app.py": drift})
        self.assertTrue(any("out of step" in e and "192.168.5.0/24" in e for e in errs))


class OtherRegistriesTest(unittest.TestCase):
    def test_hosts_duplicate_ip(self):
        hosts = {"a": {"fqdn": "a.srvr", "net": {"ip": "192.168.6.60/24"}},
                 "b": {"fqdn": "b.srvr", "net": {"ip": "192.168.6.60/24"}}}
        self.assertTrue(any("duplicates" in e for e in vr.check_hosts({"hosts": hosts})))

    def test_rf_inventory_dangling_edge_and_unknown_device(self):
        reg = {"nodes": [{"id": "n1", "kind": "sdr", "ref_id": "ghost"}],
               "edges": [{"id": "e1", "from_node": "n1", "to_node": "n2"}]}
        errs = vr.check_rf_inventory(reg, {"dx-r2": {}})
        self.assertTrue(any("unknown device" in e for e in errs))
        self.assertTrue(any("missing node" in e for e in errs))

    def test_rf_inventory_retired_device_must_not_be_drawn_live(self):
        devices = {"gone": {"present": False, "retired": "decommissioned"}}
        live = {"nodes": [{"id": "n1", "kind": "sdr", "ref_id": "gone"}], "edges": []}
        self.assertTrue(any("retired device" in e
                            for e in vr.check_rf_inventory(live, devices)))
        staged = {"nodes": [{"id": "n1", "kind": "sdr", "ref_id": "gone", "staged": True}],
                  "edges": []}
        self.assertEqual(vr.check_rf_inventory(staged, devices), [])

    def test_invalid_json_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "devices.json").write_text("{not json")
            errs, _ = vr.validate(d)
            self.assertTrue(any("invalid JSON" in e for e in errs))


class TemplateCheckTest(unittest.TestCase):
    def check(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d, "provision-x.sh.tpl")
            p.write_text(text)
            return ct.check(p)

    def test_real_templates_are_clean(self):
        errs = []
        for p in sorted((ct.ROOT / "terraform" / "modules").glob("*/*.sh.tpl")):
            errs += ct.check(p)
        self.assertEqual(errs, [])

    def test_escaped_shell_variable_and_directives_pass(self):
        self.assertEqual(self.check(
            'set -e\n%{ if on ~}\necho "$${HOME:-x} ${ip}"\n%{ endif ~}\n'), [])

    def test_unescaped_shell_variable_flagged(self):
        errs = self.check('echo "${HOME}"\n')
        self.assertTrue(any("unescaped shell variable" in e for e in errs))

    def test_syntax_error_flagged(self):
        errs = self.check("if true; then\n  echo hi\n")
        self.assertTrue(any("bash -n failed" in e for e in errs))

    def test_unknown_template_var_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "main.tf").write_text(
                'locals {\n  s = templatefile("${path.module}/provision-x.sh.tpl", {\n'
                '    ip = var.ip\n  })\n}\n')
            p = pathlib.Path(d, "provision-x.sh.tpl")
            p.write_text('echo "${ip} ${nope}"\n')
            errs = ct.check(p)
            self.assertEqual(len(errs), 1)
            self.assertIn("${nope}", errs[0])


class FollowNodeTest(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "tf_follow_node", os.path.join(os.path.dirname(__file__), "..", "tf-follow-node.py"))
        self.fn = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.fn)

    def state(self, node):
        return {"resources": [
            {"module": "module.radio_compute", "mode": "managed",
             "type": "proxmox_virtual_environment_container", "name": "radio_compute",
             "instances": [{"attributes": {"vm_id": 902, "node_name": node}}]},
            {"mode": "managed", "type": "null_resource", "name": "x",
             "instances": [{"attributes": {"vm_id": 902, "node_name": "elsewhere"}}]}]}

    def test_migrated_container_is_reported(self):
        got = self.fn.moved(self.state("thebeast"), {902: "proxmox"})
        self.assertEqual([(g[1], g[2], g[3]) for g in got], [(902, "thebeast", "proxmox")])
        self.assertIn("module.radio_compute", got[0][0])

    def test_in_place_and_not_yet_created_are_left_alone(self):
        self.assertEqual(self.fn.moved(self.state("proxmox"), {902: "proxmox"}), [])
        self.assertEqual(self.fn.moved(self.state("thebeast"), {}), [])


if __name__ == "__main__":
    unittest.main()
