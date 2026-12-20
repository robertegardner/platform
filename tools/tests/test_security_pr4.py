"""PR 4 security regression tests (S-12, S-13, S-15, S-18)."""
import importlib.util
import pathlib
import ssl
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("npm_proxy_pr4", ROOT / "tools" / "npm-proxy.py")
npm_proxy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(npm_proxy)


class TlsContextTest(unittest.TestCase):
    def test_default_verifies_certificates(self):
        ctx = npm_proxy.build_ssl_context()
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_insecure_opt_in_disables_verification(self):
        ctx = npm_proxy.build_ssl_context(insecure=True)
        self.assertFalse(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)


class PiBurnHardeningTest(unittest.TestCase):
    def test_pi_burn_disables_patsub_replacement_and_protects_img(self):
        src = (ROOT / "tools" / "pi-burn" / "pi-burn.sh").read_text()
        self.assertIn("shopt -u patsub_replacement", src)
        self.assertIn('chmod 0600 "$IMG_OUT"', src)
        firstrun = (ROOT / "tools" / "pi-burn" / "firstrun.sh.tpl").read_text()
        self.assertIn("PasswordAuthentication no", firstrun)
        self.assertIn("KbdInteractiveAuthentication no", firstrun)
        self.assertIn("PermitRootLogin no", firstrun)

    def test_bash52_ampersand_preserved_in_substitution(self):
        r = subprocess.run(
            ["bash", "-c",
             "shopt -u patsub_replacement 2>/dev/null || true; "
             "out='k=@TOK@'; tok='$6$a&b&c'; out=${out//@TOK@/$tok}; printf '%s' \"$out\""],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(r.stdout, "k=$6$a&b&c")


class ProvisionerSecurityTest(unittest.TestCase):
    def test_pi_acquisition_chains_rm_with_trap(self):
        tf = (ROOT / "terraform" / "modules" / "pi-acquisition" / "main.tf").read_text()
        self.assertIn("chmod 0700 /tmp/provision-pi.sh && (trap 'rm -f /tmp/provision-pi.sh' EXIT; sudo /tmp/provision-pi.sh)", tf)

    def test_secret_provisioners_stage_in_root_dot_provision(self):
        for mod, fname in (
            ("distribution", "provision-icecast.sh"),
            ("radio-compute", "provision-radio.sh"),
            ("scanner-compute", "provision-scanner.sh"),
        ):
            tf = (ROOT / "terraform" / "modules" / mod / "main.tf").read_text()
            self.assertIn("install -d -m 0700 /root/.provision", tf, mod)
            self.assertIn(f"/root/.provision/{fname}", tf, mod)
            self.assertNotIn(f"/tmp/{fname}", tf, mod)

    def test_no_hackme_default_in_scanner_liquidsoap(self):
        tpl = (ROOT / "terraform" / "modules" / "scanner-compute" / "provision-scanner.sh.tpl").read_text()
        self.assertNotIn('default="hackme"', tpl)

    def test_sdr_streams_permissions_tightened(self):
        tpl = (ROOT / "terraform" / "modules" / "radio-compute" / "provision-radio.sh.tpl").read_text()
        self.assertIn("chmod 0770 /etc/sdr-streams", tpl)
        self.assertIn("chmod 0640 /etc/sdr-streams/tuner.env", tpl)

    def test_webcam_hardened_and_non_root(self):
        tpl = (ROOT / "terraform" / "modules" / "weather-compute" / "provision-weather-compute.sh.tpl").read_text()
        self.assertIn("User=www-data", tpl)
        self.assertIn('convert "jpeg:$T/s.jpeg"', tpl)
        self.assertIn("trap 'rm -rf \"$T\"' EXIT", tpl)


if __name__ == "__main__":
    unittest.main()
