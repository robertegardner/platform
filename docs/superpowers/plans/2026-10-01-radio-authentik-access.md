# Radio Authentik Access Control Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Gate the 12 radio `*.rg2.io` hosts behind Authentik. Off-LAN, the
`family` group can listen and view, and only `homelab-admin` can make mutating
calls. LAN and tailnet stay fully trusted, and the weather.bobgardner.org embeds
stay public.

**Architecture:** NPMplus-native Authentik forward-auth, using the embedded
outpost at 192.168.6.95:9443, plus a per-host `radio-lan` access list
(`satisfy any`) for the LAN bypass and `auth_request: none` locations for public
paths. The setup is driven by `terraform/registry/auth.json` through an
idempotent reconciler, `tools/radio-auth.py`. Each write-capable app gets a small
guard keyed on NPM's unspoofable `X-Real-IP` plus `X-authentik-groups`, and a
`GET /api/whoami` probe.

**Tech Stack:** stdlib Python 3 (unittest, urllib, ipaddress); Flask (radio
`app.py` only); NPMplus REST API; Authentik API v3.

**Spec:** `docs/superpowers/specs/2026-10-01-radio-authentik-access-design.md`

## Global Constraints

- Admin group: `homelab-admin`. Listen group: `family`. Group header delimiter: `|`.
- Write methods: `POST`, `PUT`, `PATCH`, `DELETE`. Forbidden-write response: `403 {"ok": false, "error": "admin required"}`.
- Trusted CIDRs default: `192.168.0.0/16,100.64.0.0/10,127.0.0.0/8`, overridable with the `TRUSTED_CIDRS` env var (comma-separated).
- An absent `X-Real-IP` header means a direct LAN call (not via NPM) and is trusted.
- Authentik API base from codeserver: `https://authentik-vm.srvr:9443/api/v3` (self-signed; `auth.rg2.io` 404s from inside). Token: `~/.config/radio-auth.env` (`AUTHENTIK_TOKEN=`). NPM creds: `~/.config/npm-proxy.env`.
- New providers must go into **both** outposts: `authentik Embedded Outpost` and `NPM Forward`. Outpost updates only append.
- NPMplus PUT must **never** send `access_list_id` (400s). Use `npmplus_access_list_ids` + `npmplus_access_list_type: "custom"`.
- `radio-auth.py` only touches hosts listed in the registry, and only these fields on them: `npmplus_auth_request`, `npmplus_access_list_ids`, `npmplus_access_list_type`, and locations whose path is in that host's `public_paths`.
- Never `terraform fmt -recursive`. Never commit secrets. HCL has no semicolons.
- After editing a deployed Python service: `systemctl restart <unit>` (never `enable --now`).
- Commit trailer: `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`

## Review Focus

1. **A LAN browser holding an Authentik session POSTs a control call.** It must still be allowed, because `X-Real-IP` is LAN and wins over a `family`-only group header. The test lives in each guard task (`test_lan_ip_with_family_session_is_admin`).
2. **Malformed or odd `X-Real-IP`** (`unix:`, an IPv6 literal, garbage). Garbage and `unix:` must be **untrusted**, not crash. IPv6 must parse. Test: `test_garbage_real_ip_is_untrusted`, `test_ipv6_real_ip_parses`.
3. **Re-running `apply` on a converged system** must produce no writes. In particular it must not duplicate group bindings or public-path locations, or reorder outpost providers. Tests: `test_npm_patch_none_when_converged`, `test_outpost_union_preserves_order`.
4. **A public-path location must copy the host's live forward target**, including a hostname like `radio.srvr`, not just IPs, so the carve-out reaches the same backend. Test: `test_public_location_copies_forward_target`.
5. **`disable` must remove only tool-owned locations.** Hand-made locations on the same host survive. Test: `test_disable_patch_keeps_foreign_locations`.

---

## File Structure

**platform repo** (worktree `~/projects/platform-radio-auth`, branch `feat/radio-authentik-access`)
- Create `terraform/registry/auth.json`: hosts, groups, CIDRs, outposts (the source of truth).
- Create `tools/radio_auth_core.py`: pure functions (payload builders, diff). No I/O.
- Create `tools/radio-auth.py`: CLI plus HTTP clients for Authentik and NPMplus. Imports the core module.
- Create `tools/tests/test_radio_auth_core.py`.
- Modify `terraform/modules/rf-inventory/rf_inventory.py`: guard + whoami.
- Modify `terraform/modules/rf-inventory/tests/test_rf_inventory.py`: guard tests.
- Modify `terraform/modules/radio-compute/wx_alert.py`: guard + whoami.
- Create `terraform/modules/radio-compute/tests/test_wx_alert_authz.py`.
- Modify `CLAUDE.md` (NPM proxy map) and `docs/deployment_notes.md` in the final task.

**radio repo** (`~/projects/radio`, new branch `feat/authentik-write-guard` off `main`)
- Create `files/opt/sdr-tuner/authz.py`: the guard (pure).
- Modify `files/opt/sdr-tuner/app.py`: a before_request guard registered before `_wxsat_upstream_proxy`, plus `/api/whoami`.
- Modify `deploy.sh`: install `authz.py` (rack list + Pi list).
- Create `tests/test_authz.py`.

**scanner repo** (`~/projects/scanner`, new branch `feat/authentik-write-guard` off `main`)
- Modify `v2/scanner_api.py`: guard + whoami.
- Create `v2/tests/test_authz.py`.

---

### Task 1: Write guard + whoami in rf-inventory (platform)

**Files:**
- Modify: `terraform/modules/rf-inventory/rf_inventory.py` (imports near line 17; `do_GET` at ~639; `do_POST` at ~669)
- Test: `terraform/modules/rf-inventory/tests/test_rf_inventory.py` (append a class)

**Interfaces:**
- Produces: `rf_inventory.auth_context(headers) -> dict` with keys `real_ip: str, user: str, groups: list[str], trusted: bool, admin: bool`; `rf_inventory.is_forbidden_write(method: str, headers) -> bool`. Here `headers` is any mapping with a case-insensitive `.get` (an `email.message.Message` / `http.client.HTTPMessage`). The same names and semantics are reused in Tasks 2, 5 and 6.

- [ ] **Step 1: Write the failing tests** (append to `tests/test_rf_inventory.py`)

```python
from email.message import Message


def _hdrs(**kw):
    """HTTPMessage-like (case-insensitive .get) from kwargs; '_' -> '-'."""
    m = Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


class AuthzTest(unittest.TestCase):
    def test_direct_lan_call_without_real_ip_is_trusted(self):
        self.assertFalse(rf.is_forbidden_write("POST", _hdrs()))

    def test_get_never_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family|users")
        self.assertFalse(rf.is_forbidden_write("GET", h))

    def test_offlan_family_post_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family|users")
        self.assertTrue(rf.is_forbidden_write("POST", h))

    def test_offlan_admin_post_allowed(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="rgardner",
                  X_authentik_groups="family|homelab-admin")
        self.assertFalse(rf.is_forbidden_write("POST", h))

    def test_offlan_no_identity_post_forbidden(self):
        # public carve-out path reached anonymously from the internet
        self.assertTrue(rf.is_forbidden_write("POST", _hdrs(X_Real_IP="203.0.113.9")))

    def test_lan_ip_with_family_session_is_admin(self):
        h = _hdrs(X_Real_IP="192.168.6.50", X_authentik_username="kid",
                  X_authentik_groups="family")
        self.assertFalse(rf.is_forbidden_write("PUT", h))
        self.assertTrue(rf.auth_context(h)["admin"])

    def test_tailnet_ip_trusted(self):
        self.assertTrue(rf.auth_context(_hdrs(X_Real_IP="100.64.0.7"))["trusted"])

    def test_garbage_real_ip_is_untrusted(self):
        for bad in ("unix:", "not-an-ip", "192.168.6"):
            self.assertFalse(rf.auth_context(_hdrs(X_Real_IP=bad))["trusted"], bad)
            self.assertTrue(rf.is_forbidden_write("POST", _hdrs(X_Real_IP=bad)), bad)

    def test_ipv6_real_ip_parses(self):
        self.assertFalse(rf.auth_context(_hdrs(X_Real_IP="2001:db8::1"))["trusted"])

    def test_admin_substring_group_does_not_count(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="homelab-admins")
        self.assertTrue(rf.is_forbidden_write("DELETE", h))

    def test_context_shape(self):
        ctx = rf.auth_context(_hdrs(X_Real_IP="203.0.113.9", X_authentik_username="u",
                                    X_authentik_groups="a|b"))
        self.assertEqual(ctx, {"real_ip": "203.0.113.9", "user": "u", "groups": ["a", "b"],
                               "trusted": False, "admin": False})
```

- [ ] **Step 2: Run, expect FAIL**

Run: `cd ~/projects/platform-radio-auth/terraform/modules/rf-inventory && python3 -m unittest tests.test_rf_inventory.AuthzTest -v`
Expected: `AttributeError: module 'rf_inventory' has no attribute 'is_forbidden_write'`

- [ ] **Step 3: Implement**

Add `import ipaddress` to the imports block (keep it alphabetical). Then add this after the module's top-level constants, before the `Handler` class:

```python
# ---- access control (spec 2026-10-01-radio-authentik-access) ----------------
# NPMplus always sets X-Real-IP to the true client ($remote_addr) and, for
# off-LAN requests, forwards Authentik's X-authentik-* identity. LAN/tailnet
# (and direct calls that never touched NPM — no X-Real-IP) are fully trusted;
# off-LAN writes need ADMIN_GROUP.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS",
                            "192.168.0.0/16,100.64.0.0/10,127.0.0.0/8").split(",")
    if c.strip())


def _ip_trusted(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_NETS)


def auth_context(headers):
    real_ip = (headers.get("X-Real-IP") or "").strip()
    user = headers.get("X-authentik-username") or ""
    groups = [g for g in (headers.get("X-authentik-groups") or "").split("|") if g]
    trusted = (not real_ip) or _ip_trusted(real_ip)
    return {"real_ip": real_ip, "user": user, "groups": groups,
            "trusted": trusted, "admin": trusted or ADMIN_GROUP in groups}


def is_forbidden_write(method, headers):
    return method.upper() in WRITE_METHODS and not auth_context(headers)["admin"]
```

In `do_POST`, add this as the first statements (before `route = ...`):

```python
        if is_forbidden_write("POST", self.headers):
            return self._send(403, {"ok": False, "error": "admin required"})
```

In `do_GET`, add this immediately after `route = self.path.split("?", 1)[0]` and before the `try:`:

```python
        if route == "/api/whoami":
            return self._send(200, auth_context(self.headers))
```

- [ ] **Step 4: Run the whole rf-inventory suite, expect PASS**

Run: `cd ~/projects/platform-radio-auth/terraform/modules/rf-inventory && python3 -m unittest discover -s tests -v 2>&1 | tail -5`
Expected: `OK` (the 14 existing tests + 11 new).

- [ ] **Step 5: Commit**

```bash
cd ~/projects/platform-radio-auth
git add terraform/modules/rf-inventory/rf_inventory.py terraform/modules/rf-inventory/tests/test_rf_inventory.py
git commit -m "rf-inventory: off-LAN write guard (homelab-admin) + /api/whoami

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Write guard + whoami in wx_alert (platform)

**Files:**
- Modify: `terraform/modules/radio-compute/wx_alert.py` (imports lines 27-30; `Handler._json` ~580; `do_GET` ~591; `do_POST` ~610)
- Test: `terraform/modules/radio-compute/tests/test_wx_alert_authz.py`

**Interfaces:**
- Produces: `wx_alert.auth_context(headers) -> dict` and `wx_alert.is_forbidden_write(method, headers) -> bool`, with the same semantics as Task 1.

- [ ] **Step 1: Write the failing tests**

```python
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
```

- [ ] **Step 2: Run, expect FAIL**

Run: `cd ~/projects/platform-radio-auth/terraform/modules/radio-compute && python3 -m unittest tests.test_wx_alert_authz -v`
Expected: `AttributeError: module 'wx_alert' has no attribute 'is_forbidden_write'`. If instead the import itself fails on a module-level side effect, stop and report it; do not restructure wx_alert.

- [ ] **Step 3: Implement**

Add `import ipaddress` to the imports. Add this block before `class Handler`:

```python
# ---- access control (spec 2026-10-01-radio-authentik-access) ----------------
# NPMplus always sets X-Real-IP to the true client ($remote_addr) and, for
# off-LAN requests, forwards Authentik's X-authentik-* identity. LAN/tailnet
# (and direct calls that never touched NPM — no X-Real-IP) are fully trusted;
# off-LAN writes need ADMIN_GROUP.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS",
                            "192.168.0.0/16,100.64.0.0/10,127.0.0.0/8").split(",")
    if c.strip())


def _ip_trusted(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_NETS)


def auth_context(headers):
    real_ip = (headers.get("X-Real-IP") or "").strip()
    user = headers.get("X-authentik-username") or ""
    groups = [g for g in (headers.get("X-authentik-groups") or "").split("|") if g]
    trusted = (not real_ip) or _ip_trusted(real_ip)
    return {"real_ip": real_ip, "user": user, "groups": groups,
            "trusted": trusted, "admin": trusted or ADMIN_GROUP in groups}


def is_forbidden_write(method, headers):
    return method.upper() in WRITE_METHODS and not auth_context(headers)["admin"]
```

In `do_POST`, the first statement:

```python
        if is_forbidden_write("POST", self.headers):
            return self._json(403, {"ok": False, "error": "admin required"})
```

In `do_GET`, the first statement:

```python
        if self.path.split("?", 1)[0] == "/api/whoami":
            return self._json(200, auth_context(self.headers))
```

- [ ] **Step 4: Run, expect PASS**

Run: `cd ~/projects/platform-radio-auth/terraform/modules/radio-compute && python3 -m unittest tests.test_wx_alert_authz -v && python3 -c "import ast,sys;ast.parse(open('wx_alert.py').read())"`
Expected: `OK`.

- [ ] **Step 5: Commit**

```bash
cd ~/projects/platform-radio-auth
git add terraform/modules/radio-compute/wx_alert.py terraform/modules/radio-compute/tests/test_wx_alert_authz.py
git commit -m "wx-alert: off-LAN write guard (homelab-admin) + /api/whoami

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: Registry + pure reconciler core (platform)

**Files:**
- Create: `terraform/registry/auth.json`
- Create: `tools/radio_auth_core.py`
- Test: `tools/tests/test_radio_auth_core.py`

**Interfaces:**
- Consumes: none.
- Produces (all pure, used by Task 4):
  - `load_registry(path: str) -> dict`, which validates and raises `ValueError` on a bad entry.
  - `app_slug(host: str) -> str`, e.g. `"radio.rg2.io" -> "radio-radio"`.
  - `provider_name(host: str) -> str`, e.g. `"radio-auth: radio.rg2.io"`.
  - `provider_payload(host: str, template: dict) -> dict`.
  - `app_payload(host: str, provider_pk: int) -> dict`.
  - `binding_groups(entry: dict, groups_cfg: dict) -> list[str]`.
  - `outpost_union(current: list[int], needed: list[int]) -> list[int]`.
  - `acl_payload(name: str, cidrs: list[str], exclude: list[str]) -> dict`.
  - `npm_enable_patch(live: dict, entry: dict, acl_id: int) -> dict | None`, which returns None when already converged.
  - `npm_disable_patch(live: dict, entry: dict) -> dict | None`.

- [ ] **Step 1: Create the registry** `terraform/registry/auth.json`

```json
{
  "_doc": "Radio-app Authentik access (spec docs/superpowers/specs/2026-10-01-radio-authentik-access-design.md). Applied by tools/radio-auth.py. access: listen = family+homelab-admin, admin = homelab-admin only.",
  "lan_cidrs": ["192.168.0.0/16", "100.64.0.0/10"],
  "acl_name": "radio-lan",
  "groups": { "listen": ["family", "homelab-admin"], "admin": ["homelab-admin"] },
  "outposts": ["authentik Embedded Outpost", "NPM Forward"],
  "template_provider": "Provider for perktrack",
  "app_group": "Radio Platform",
  "hosts": {
    "rf.rg2.io":      { "npm_id": 68, "access": "listen" },
    "goes.rg2.io":    { "npm_id": 60, "access": "listen", "public_paths": ["/api/goes/latest", "/api/goes/image/"] },
    "home.rg2.io":    { "npm_id": 62, "access": "listen" },
    "ais.rg2.io":     { "npm_id": 65, "access": "listen" },
    "acars.rg2.io":   { "npm_id": 64, "access": "listen" },
    "adsb.rg2.io":    { "npm_id": 61, "access": "listen" },
    "p25.rg2.io":     { "npm_id": 46, "access": "listen" },
    "scanner.rg2.io": { "npm_id": 45, "access": "admin" },
    "radio.rg2.io":   { "npm_id": 38, "access": "listen" },
    "ems.rg2.io":     { "npm_id": 44, "access": "listen" },
    "wx.rg2.io":      { "npm_id": 47, "access": "listen", "public_paths": ["/api/alert"] },
    "icecast.rg2.io": { "npm_id": 39, "access": "listen", "public_paths": ["/wx.mp3"] }
  }
}
```

- [ ] **Step 2: Write the failing tests** `tools/tests/test_radio_auth_core.py`

```python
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
        self.assertEqual(len(reg["hosts"]), 12)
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


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run, expect FAIL**

Run: `cd ~/projects/platform-radio-auth && python3 -m unittest discover -s tools/tests -v 2>&1 | tail -3`
Expected: `ModuleNotFoundError: No module named 'radio_auth_core'`

- [ ] **Step 4: Implement** `tools/radio_auth_core.py`

```python
"""Pure core of radio-auth.py — payload builders + convergence diffs.

No I/O except load_registry(). Spec:
docs/superpowers/specs/2026-10-01-radio-authentik-access-design.md
"""
import ipaddress
import json

ACCESS_LEVELS = ("listen", "admin")
TEMPLATE_KEYS = ("authorization_flow", "invalidation_flow", "property_mappings",
                 "access_token_validity")
# Fields of an NPMplus location this tool writes for a public carve-out.
LOCATION_KEYS = ("path", "forward_scheme", "forward_host", "forward_port",
                 "npmplus_auth_request", "npmplus_access_list_ids",
                 "npmplus_access_list_type")


def load_registry(path):
    with open(path) as fh:
        reg = json.load(fh)
    for key in ("lan_cidrs", "acl_name", "groups", "outposts", "template_provider",
                "app_group", "hosts"):
        if key not in reg:
            raise ValueError(f"registry missing {key!r}")
    for cidr in reg["lan_cidrs"]:
        try:
            ipaddress.ip_network(cidr)
        except ValueError as e:
            raise ValueError(f"bad lan_cidr {cidr!r}: {e}") from e
    for host, entry in reg["hosts"].items():
        if entry.get("access") not in ACCESS_LEVELS:
            raise ValueError(f"{host}: access must be one of {ACCESS_LEVELS}")
        if not isinstance(entry.get("npm_id"), int):
            raise ValueError(f"{host}: npm_id must be an int")
        for p in entry.get("public_paths", []):
            if not p.startswith("/"):
                raise ValueError(f"{host}: public path {p!r} must start with /")
    return reg


def app_slug(host):
    return "radio-" + host.split(".", 1)[0]


def provider_name(host):
    return f"radio-auth: {host}"


def provider_payload(host, template):
    p = {k: template[k] for k in TEMPLATE_KEYS}
    p.update({"name": provider_name(host), "mode": "forward_single",
              "external_host": f"https://{host}", "intercept_header_auth": True})
    return p


def app_payload(host, provider_pk):
    return {"name": f"Radio · {host}", "slug": app_slug(host), "provider": provider_pk,
            "group": "Radio Platform", "policy_engine_mode": "any",
            "meta_launch_url": f"https://{host}/"}


def binding_groups(entry, groups_cfg):
    return list(groups_cfg[entry["access"]])


def outpost_union(current, needed):
    return list(current) + [pk for pk in needed if pk not in current]


def acl_payload(name, cidrs, exclude):
    clients = [{"address": ip, "directive": "deny"} for ip in exclude]
    clients += [{"address": c, "directive": "allow"} for c in cidrs]
    return {"name": name, "satisfy_any": True, "pass_auth": False,
            "items": [], "clients": clients}


def _public_location(live, path):
    return {"path": path, "forward_scheme": live["forward_scheme"],
            "forward_host": live["forward_host"], "forward_port": live["forward_port"],
            "npmplus_auth_request": "none", "npmplus_access_list_ids": [],
            "npmplus_access_list_type": "public"}


def _strip(loc):
    return {k: loc.get(k) for k in LOCATION_KEYS}


def npm_enable_patch(live, entry, acl_id):
    public = entry.get("public_paths", [])
    existing = live.get("locations") or []
    foreign = [loc for loc in existing if loc.get("path") not in public]
    locations = foreign + [_public_location(live, p) for p in public]
    patch = {"npmplus_auth_request": "authentik", "npmplus_access_list_ids": [acl_id],
             "npmplus_access_list_type": "custom", "locations": locations}
    converged = (live.get("npmplus_auth_request") == "authentik"
                 and live.get("npmplus_access_list_ids") == [acl_id]
                 and live.get("npmplus_access_list_type") == "custom"
                 and [_strip(l) for l in existing] == [_strip(l) for l in locations])
    return None if converged else patch


def npm_disable_patch(live, entry):
    public = entry.get("public_paths", [])
    existing = live.get("locations") or []
    locations = [loc for loc in existing if loc.get("path") not in public]
    if (live.get("npmplus_auth_request") == "none"
            and not live.get("npmplus_access_list_ids")
            and len(locations) == len(existing)):
        return None
    return {"npmplus_auth_request": "none", "npmplus_access_list_ids": [],
            "npmplus_access_list_type": "public", "locations": locations}
```

Note: `app_payload` hard-codes `"Radio Platform"` to keep it a pure 2-arg function. The registry's `app_group` must equal that string, and Task 4's `apply` asserts it.

- [ ] **Step 5: Run, expect PASS**

Run: `cd ~/projects/platform-radio-auth && python3 -m unittest discover -s tools/tests -v 2>&1 | tail -3`
Expected: `Ran 17 tests ... OK`

- [ ] **Step 6: Commit**

```bash
cd ~/projects/platform-radio-auth
git add terraform/registry/auth.json tools/radio_auth_core.py tools/tests/test_radio_auth_core.py
git commit -m "radio-auth: registry + pure reconciler core (payloads, converge diffs)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: `radio-auth.py` CLI + HTTP clients (platform)

**Files:**
- Create: `tools/radio-auth.py`
- Modify: `~/.config/radio-auth.env` (local only, never committed)

**Interfaces:**
- Consumes: everything in `radio_auth_core` (Task 3); `api()` and `get_token()` from `tools/npm-proxy.py`, loaded with importlib because of the hyphenated name.
- Produces: the CLI `tools/radio-auth.py {plan|apply|disable|test-exclude|test-exclude-clear} [--only HOST] [--authentik-only|--npm-only] [IP]`, used by Tasks 7–9.

- [ ] **Step 1: Normalize the env file.** The user saved the token as a bare line, so rewrite it as KEY=VALUE without echoing the token:

```bash
f=~/.config/radio-auth.env
grep -q '^AUTHENTIK_TOKEN=' "$f" || { t=$(tr -d '\n' < "$f"); printf 'AUTHENTIK_URL=https://authentik-vm.srvr:9443\nAUTHENTIK_TOKEN=%s\n' "$t" > "$f"; }
chmod 600 "$f"; grep -c '^AUTHENTIK_' "$f"
```

Expected: `2`

- [ ] **Step 2: Write `tools/radio-auth.py`**

```python
#!/usr/bin/env python3
"""radio-auth — converge Authentik + NPMplus to terraform/registry/auth.json.

Spec: docs/superpowers/specs/2026-10-01-radio-authentik-access-design.md

Usage:
  radio-auth.py plan  [--only HOST]
  radio-auth.py apply [--only HOST] [--authentik-only | --npm-only]
  radio-auth.py disable HOST           per-host rollback (NPM back to open)
  radio-auth.py test-exclude IP        deny IP in radio-lan (exercise off-LAN path from LAN)
  radio-auth.py test-exclude-clear

Credentials (never commit): ~/.config/radio-auth.env (AUTHENTIK_URL,
AUTHENTIK_TOKEN) and ~/.config/npm-proxy.env (NPM_IDENTITY, NPM_SECRET).
  set -a; . ~/.config/npm-proxy.env; . ~/.config/radio-auth.env; set +a
"""
import importlib.util
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import radio_auth_core as core  # noqa: E402

_spec = importlib.util.spec_from_file_location("npm_proxy", os.path.join(HERE, "npm-proxy.py"))
npm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(npm)

REGISTRY = os.path.join(HERE, "..", "terraform", "registry", "auth.json")
AK_URL = os.environ.get("AUTHENTIK_URL", "https://authentik-vm.srvr:9443").rstrip("/")
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def ak(path, method="GET", body=None, params=None):
    token = os.environ.get("AUTHENTIK_TOKEN")
    if not token:
        sys.exit("set AUTHENTIK_TOKEN (source ~/.config/radio-auth.env)")
    url = f"{AK_URL}/api/v3/{path.lstrip('/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15, context=CTX) as resp:
        raw = resp.read().decode()
        return json.loads(raw) if raw else None


def ak_one(path, **params):
    res = ak(path, params=params)["results"]
    return res[0] if res else None


class Authentik:
    def __init__(self, reg, dry):
        self.reg, self.dry = reg, dry
        tname = reg["template_provider"]
        self.template = next(p for p in ak("providers/proxy/", params={"search": tname})["results"]
                             if p["name"] == tname)
        self.groups = {}
        for names in reg["groups"].values():
            for g in names:
                if g not in self.groups:
                    grp = ak_one("core/groups/", name=g)
                    if not grp:
                        sys.exit(f"authentik group {g!r} not found")
                    self.groups[g] = grp["pk"]

    def ensure_host(self, host, entry):
        """Returns the provider pk (None in dry-run when it would be created)."""
        name = core.provider_name(host)
        prov = ak_one("providers/proxy/", name__iexact=name)
        want = core.provider_payload(host, self.template)
        if not prov:
            print(f"  + authentik provider {name}")
            prov = None if self.dry else ak("providers/proxy/", "POST", want)
        else:
            drift = {k: v for k, v in want.items() if prov.get(k) != v}
            if drift:
                print(f"  ~ authentik provider {name}: {sorted(drift)}")
                if not self.dry:
                    ak(f"providers/proxy/{prov['pk']}/", "PATCH", drift)
        pk = prov["pk"] if prov else None

        slug = core.app_slug(host)
        app = ak_one("core/applications/", slug=slug)
        if not app:
            print(f"  + authentik application {slug}")
            if not self.dry:
                app = ak("core/applications/", "POST", core.app_payload(host, pk))
        if app:
            have = {b["group"] for b in ak("policies/bindings/", params={"target": app["pk"]})["results"]
                    if b.get("group")}
            for order, g in enumerate(core.binding_groups(entry, self.reg["groups"])):
                if self.groups[g] not in have:
                    print(f"  + binding {slug} -> group {g}")
                    if not self.dry:
                        ak("policies/bindings/", "POST",
                           {"target": app["pk"], "group": self.groups[g], "order": order,
                            "enabled": True, "negate": False, "timeout": 30})
        return pk

    def ensure_outposts(self, provider_pks):
        for oname in self.reg["outposts"]:
            out = ak_one("outposts/instances/", name__iexact=oname)
            if not out:
                sys.exit(f"outpost {oname!r} not found")
            merged = core.outpost_union(out["providers"], [p for p in provider_pks if p])
            if merged != out["providers"]:
                print(f"  ~ outpost {oname}: +{[p for p in merged if p not in out['providers']]}")
                if not self.dry:
                    ak(f"outposts/instances/{out['pk']}/", "PATCH", {"providers": merged})


class Npm:
    def __init__(self, reg, dry):
        self.reg, self.dry = reg, dry
        self.cookie = npm.get_token()

    def acl(self, exclude=()):
        lists = npm.api("/api/nginx/access-lists?expand=clients", cookie=self.cookie)
        want = core.acl_payload(self.reg["acl_name"], self.reg["lan_cidrs"], list(exclude))
        cur = next((a for a in lists if a["name"] == self.reg["acl_name"]), None)
        if not cur:
            print(f"  + npm access list {want['name']}")
            if self.dry:
                return -1
            return npm.api("/api/nginx/access-lists", "POST", want, cookie=self.cookie)["id"]
        have = [{"address": c["address"], "directive": c["directive"]} for c in cur.get("clients", [])]
        if have != want["clients"] or not cur["satisfy_any"]:
            print(f"  ~ npm access list {want['name']}: {want['clients']}")
            if not self.dry:
                npm.api(f"/api/nginx/access-lists/{cur['id']}", "PUT", want, cookie=self.cookie)
        return cur["id"]

    def host(self, host, entry, acl_id, disable=False):
        live = npm.api(f"/api/nginx/proxy-hosts/{entry['npm_id']}", cookie=self.cookie)
        if host not in live["domain_names"]:
            sys.exit(f"npm host #{entry['npm_id']} is {live['domain_names']}, not {host} — fix registry")
        patch = (core.npm_disable_patch(live, entry) if disable
                 else core.npm_enable_patch(live, entry, acl_id))
        if patch is None:
            print(f"  = npm {host} converged")
            return
        print(f"  ~ npm {host}: auth={patch['npmplus_auth_request']} "
              f"acl={patch['npmplus_access_list_ids']} "
              f"locations={[l['path'] for l in patch['locations']]}")
        if not self.dry:
            npm.api(f"/api/nginx/proxy-hosts/{entry['npm_id']}", "PUT", patch, cookie=self.cookie)
            after = npm.api(f"/api/nginx/proxy-hosts/{entry['npm_id']}", cookie=self.cookie)
            if (after["forward_host"], after["forward_port"], after["certificate_id"]) != \
               (live["forward_host"], live["forward_port"], live["certificate_id"]):
                sys.exit(f"!! {host}: PUT changed forward/cert fields — investigate NOW")
            if not after["meta"].get("nginx_online", True):
                sys.exit(f"!! {host}: nginx_online=false: {after['meta'].get('nginx_err')}")


def main():
    args = sys.argv[1:]
    if not args or args[0] not in ("plan", "apply", "disable", "test-exclude", "test-exclude-clear"):
        sys.exit(__doc__)
    cmd = args.pop(0)
    reg = core.load_registry(REGISTRY)
    if reg["app_group"] != "Radio Platform":
        sys.exit("registry app_group must be 'Radio Platform' (core.app_payload)")
    only = None
    if "--only" in args:
        only = args[args.index("--only") + 1]
        if only not in reg["hosts"]:
            sys.exit(f"{only} not in registry")
    hosts = {h: e for h, e in reg["hosts"].items() if only in (None, h)}

    if cmd == "disable":
        host = args[0]
        Npm(reg, dry=False).host(host, reg["hosts"][host], None, disable=True)
        return
    if cmd in ("test-exclude", "test-exclude-clear"):
        exclude = [args[0]] if cmd == "test-exclude" else []
        Npm(reg, dry=False).acl(exclude)
        return

    dry = cmd == "plan"
    if "--npm-only" not in args:
        a = Authentik(reg, dry)
        pks = []
        for host, entry in hosts.items():
            print(host)
            pks.append(a.ensure_host(host, entry))
        a.ensure_outposts(pks)
    if "--authentik-only" not in args:
        n = Npm(reg, dry)
        acl_id = n.acl()
        for host, entry in hosts.items():
            n.host(host, entry, acl_id)


if __name__ == "__main__":
    main()
```

- [ ] **Step 3: Static check + unit tests still green**

Run: `cd ~/projects/platform-radio-auth && python3 -m py_compile tools/radio-auth.py && python3 -m unittest discover -s tools/tests 2>&1 | tail -1`
Expected: `OK`

- [ ] **Step 4: Dry-run against live (read-only)**

Run: `cd ~/projects/platform-radio-auth && set -a && . ~/.config/npm-proxy.env && . ~/.config/radio-auth.env && set +a && python3 tools/radio-auth.py plan`
Expected: for all 12 hosts, `+ authentik provider`, `+ authentik application`, and `~ npm <host>: auth=authentik ...`, plus one `+ npm access list radio-lan`. No tracebacks. If the template lookup or group lookup fails, fix the query param (`search` / `name`) against the live API before continuing.

- [ ] **Step 5: Commit**

```bash
cd ~/projects/platform-radio-auth
git add tools/radio-auth.py
git commit -m "radio-auth: CLI reconciler for Authentik + NPMplus (plan/apply/disable/test-exclude)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: Write guard + whoami in scanner_api (scanner repo)

**Files:**
- Modify: `~/projects/scanner/v2/scanner_api.py` (imports 30-42; `do_GET` ~741; `do_POST` ~780)
- Test: `~/projects/scanner/v2/tests/test_authz.py`

**Interfaces:**
- Produces: `scanner_api.auth_context(headers) -> dict` and `scanner_api.is_forbidden_write(method, headers) -> bool`, with the same semantics as Task 1.

- [ ] **Step 1: Branch**

```bash
cd ~/projects/scanner && git status --short && git fetch -q && git switch -c feat/authentik-write-guard origin/main
```

Expected: a clean status, then the new branch. If the tree is dirty, stop and ask.

- [ ] **Step 2: Write the failing tests** `v2/tests/test_authz.py`

```python
"""scanner-api access-control guard (platform spec 2026-10-01-radio-authentik-access)."""
import os
import sys
import unittest
from email.message import Message

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scanner_api as sa  # noqa: E402


def _hdrs(**kw):
    m = Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


class AuthzTest(unittest.TestCase):
    def test_direct_lan_call_without_real_ip_is_trusted(self):
        # the .84 /api/scanner proxy and LAN scripts hit :8081 directly
        self.assertFalse(sa.is_forbidden_write("POST", _hdrs()))

    def test_offlan_family_post_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family|users")
        self.assertTrue(sa.is_forbidden_write("POST", h))

    def test_offlan_admin_post_allowed(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family|homelab-admin")
        self.assertFalse(sa.is_forbidden_write("POST", h))

    def test_lan_ip_with_family_session_is_admin(self):
        h = _hdrs(X_Real_IP="192.168.6.84", X_authentik_groups="family")
        self.assertFalse(sa.is_forbidden_write("POST", h))

    def test_garbage_real_ip_is_untrusted(self):
        self.assertTrue(sa.is_forbidden_write("POST", _hdrs(X_Real_IP="unix:")))

    def test_ipv6_real_ip_parses(self):
        self.assertFalse(sa.auth_context(_hdrs(X_Real_IP="2001:db8::1"))["trusted"])

    def test_get_never_forbidden(self):
        self.assertFalse(sa.is_forbidden_write("GET", _hdrs(X_Real_IP="203.0.113.9")))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run, expect FAIL**

Run: `cd ~/projects/scanner/v2 && python3 -m unittest tests.test_authz -v`
Expected: `AttributeError: module 'scanner_api' has no attribute 'is_forbidden_write'`. If the import fails on a side effect (it reads env defaults only, so it shouldn't), stop and report.

- [ ] **Step 4: Implement**

Add `import ipaddress` between `import glob` and `import json`. Add this block before the request handler class:

```python
# ---- access control (platform spec 2026-10-01-radio-authentik-access) -------
# NPMplus always sets X-Real-IP to the true client ($remote_addr) and, for
# off-LAN requests, forwards Authentik's X-authentik-* identity. LAN/tailnet
# (and direct calls that never touched NPM — no X-Real-IP) are fully trusted;
# off-LAN writes need ADMIN_GROUP.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS",
                            "192.168.0.0/16,100.64.0.0/10,127.0.0.0/8").split(",")
    if c.strip())


def _ip_trusted(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_NETS)


def auth_context(headers):
    real_ip = (headers.get("X-Real-IP") or "").strip()
    user = headers.get("X-authentik-username") or ""
    groups = [g for g in (headers.get("X-authentik-groups") or "").split("|") if g]
    trusted = (not real_ip) or _ip_trusted(real_ip)
    return {"real_ip": real_ip, "user": user, "groups": groups,
            "trusted": trusted, "admin": trusted or ADMIN_GROUP in groups}


def is_forbidden_write(method, headers):
    return method.upper() in WRITE_METHODS and not auth_context(headers)["admin"]
```

In `do_POST`, add these as the first statements, before `url = urlparse(...)`. The body is drained first so the keep-alive stays sane:

```python
        if is_forbidden_write("POST", self.headers):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            return self._send(403, {"ok": False, "error": "admin required"})
```

In `do_GET`, immediately after `url = urlparse(self.path)`:

```python
        if url.path == "/api/whoami":
            return self._send(200, auth_context(self.headers))
```

- [ ] **Step 5: Run, expect PASS**

Run: `cd ~/projects/scanner/v2 && python3 -m unittest tests.test_authz -v 2>&1 | tail -2`
Expected: `OK`

- [ ] **Step 6: Commit**

```bash
cd ~/projects/scanner
git add v2/scanner_api.py v2/tests/test_authz.py
git commit -m "scanner-api: off-LAN write guard (homelab-admin) + /api/whoami

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: Write guard + whoami in radio app.py (radio repo)

**Files:**
- Create: `~/projects/radio/files/opt/sdr-tuner/authz.py`
- Modify: `~/projects/radio/files/opt/sdr-tuner/app.py` (after `app = Flask(__name__)` at ~142, **before** `_wxsat_upstream_proxy` at ~194)
- Modify: `~/projects/radio/deploy.sh` (rack `for f in` list at ~24-26; Pi install lines at ~47-52)
- Test: `~/projects/radio/tests/test_authz.py`

**Interfaces:**
- Produces: `authz.auth_context(headers) -> dict` and `authz.is_forbidden_write(method, headers) -> bool`, with the same semantics as Task 1.

- [ ] **Step 1: Branch** (the radio repo is currently on `stream-health-debug`)

```bash
cd ~/projects/radio && git status --short && git fetch -q && git switch -c feat/authentik-write-guard origin/main
```

Expected: a clean status. If it's dirty, stop and ask.

- [ ] **Step 2: Write the failing tests** `tests/test_authz.py`

```python
"""sdr-tuner access-control guard (platform spec 2026-10-01-radio-authentik-access)."""
import sys
import unittest
from email.message import Message
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "files" / "opt" / "sdr-tuner"))

import authz  # noqa: E402


def _hdrs(**kw):
    m = Message()
    for k, v in kw.items():
        m[k.replace("_", "-")] = v
    return m


class AuthzTest(unittest.TestCase):
    def test_direct_lan_call_without_real_ip_is_trusted(self):
        self.assertFalse(authz.is_forbidden_write("POST", _hdrs()))

    def test_offlan_family_post_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_username="kid",
                  X_authentik_groups="family|users")
        self.assertTrue(authz.is_forbidden_write("POST", h))

    def test_offlan_family_put_and_delete_forbidden(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family")
        self.assertTrue(authz.is_forbidden_write("PUT", h))
        self.assertTrue(authz.is_forbidden_write("delete", h))

    def test_offlan_admin_post_allowed(self):
        h = _hdrs(X_Real_IP="203.0.113.9", X_authentik_groups="family|homelab-admin")
        self.assertFalse(authz.is_forbidden_write("POST", h))

    def test_lan_ip_with_family_session_is_admin(self):
        h = _hdrs(X_Real_IP="192.168.6.50", X_authentik_groups="family")
        self.assertFalse(authz.is_forbidden_write("POST", h))

    def test_garbage_real_ip_is_untrusted(self):
        self.assertTrue(authz.is_forbidden_write("POST", _hdrs(X_Real_IP="unix:")))

    def test_ipv6_real_ip_parses(self):
        self.assertFalse(authz.auth_context(_hdrs(X_Real_IP="2001:db8::1"))["trusted"])

    def test_get_never_forbidden(self):
        self.assertFalse(authz.is_forbidden_write("GET", _hdrs(X_Real_IP="203.0.113.9")))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run, expect FAIL**

Run: `cd ~/projects/radio && python3 -m unittest tests.test_authz -v`
Expected: `ModuleNotFoundError: No module named 'authz'`

- [ ] **Step 4: Implement** `files/opt/sdr-tuner/authz.py`

```python
"""Off-LAN write guard for the sdr-tuner API.

Platform spec 2026-10-01-radio-authentik-access. NPMplus always sets X-Real-IP
to the true client ($remote_addr) and, for off-LAN requests, forwards
Authentik's X-authentik-* identity. LAN/tailnet (and direct calls that never
touched NPM — no X-Real-IP) are fully trusted; off-LAN writes need ADMIN_GROUP.
"""
import ipaddress
import os

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS",
                            "192.168.0.0/16,100.64.0.0/10,127.0.0.0/8").split(",")
    if c.strip())


def _ip_trusted(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_NETS)


def auth_context(headers):
    real_ip = (headers.get("X-Real-IP") or "").strip()
    user = headers.get("X-authentik-username") or ""
    groups = [g for g in (headers.get("X-authentik-groups") or "").split("|") if g]
    trusted = (not real_ip) or _ip_trusted(real_ip)
    return {"real_ip": real_ip, "user": user, "groups": groups,
            "trusted": trusted, "admin": trusted or ADMIN_GROUP in groups}


def is_forbidden_write(method, headers):
    return method.upper() in WRITE_METHODS and not auth_context(headers)["admin"]
```

In `app.py`, add `import authz` next to `import station_db` (~line 17). Directly after `app = Flask(__name__)` (~142) add the code below. Flask runs before_request hooks in registration order, so this must sit above `_wxsat_upstream_proxy`:

```python
@app.before_request
def _authz_write_guard():
    """Off-LAN writes need homelab-admin (platform spec 2026-10-01). Registered
    FIRST so it also covers the /api/wxsat and /api/scanner proxies."""
    if authz.is_forbidden_write(request.method, request.headers):
        return jsonify({"ok": False, "error": "admin required"}), 403
    return None


@app.route("/api/whoami")
def api_whoami():
    return jsonify(authz.auth_context(request.headers))
```

Add `/api/whoami` to the `_DBG_SKIP` set.

In `deploy.sh`, append `authz.py` to the rack `for f in ... stream_health.py` list, so it reads `stream_health.py authz.py; do`. Then add this Pi install line after the `fcc_fetch.py` install line (~52):

```bash
install -m 0755 -o radio -g radio "$SRC/opt/sdr-tuner/authz.py"               /opt/sdr-tuner/authz.py
```

- [ ] **Step 5: Run, expect PASS; verify that app.py imports cleanly when Flask is available**

Run: `cd ~/projects/radio && python3 -m unittest tests.test_authz -v 2>&1 | tail -2 && python3 -c "import ast;ast.parse(open('files/opt/sdr-tuner/app.py').read())" && grep -n "authz" deploy.sh`
Expected: `OK`, no syntax error, and two `authz` lines in deploy.sh.

- [ ] **Step 6: Commit**

```bash
cd ~/projects/radio
git add files/opt/sdr-tuner/authz.py files/opt/sdr-tuner/app.py deploy.sh tests/test_authz.py
git commit -m "sdr-tuner: off-LAN write guard (homelab-admin) + /api/whoami

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: Deploy the guards + pre-flight gate

No code. This ships Tasks 1, 2, 5 and 6 to live hosts (all inert: NPM still gates nothing) and proves the trust signal before anything is locked.

- [ ] **Step 1: Deploy rf-inventory (.92).** It uses the fast cadence: copy, then restart.

```bash
cd ~/projects/platform-radio-auth
scp terraform/modules/rf-inventory/rf_inventory.py deploy@192.168.6.163:/tmp/rf_inventory.py
ssh deploy@192.168.6.163 'scp -i ~/.ssh/id_rsa_homelab /tmp/rf_inventory.py root@192.168.6.92:/tmp/ && ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.92 "install -m 0755 /tmp/rf_inventory.py \$(systemctl show -p ExecStart rf-inventory | grep -o \"/[^ ]*rf_inventory.py\" | head -1) && systemctl restart rf-inventory && sleep 2 && systemctl is-active rf-inventory"'
curl -s http://192.168.6.92:8080/api/whoami
```

Expected: `active`, then `{"real_ip": "", ..., "trusted": true, "admin": true}`.

- [ ] **Step 2: Deploy wx_alert (.84).** The provisioner keeps it if it's absent, so the copy is the deploy:

```bash
scp terraform/modules/radio-compute/wx_alert.py deploy@192.168.6.163:/tmp/wx_alert.py
ssh deploy@192.168.6.163 'scp -i ~/.ssh/id_rsa_homelab /tmp/wx_alert.py root@192.168.6.84:/tmp/ && ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.84 "install -m 0755 /tmp/wx_alert.py /opt/sdr-tuner/wx_alert.py && systemctl restart wx-alert && sleep 2 && systemctl is-active wx-alert"'
curl -s http://192.168.6.84:8090/api/whoami; curl -s http://192.168.6.84:8090/api/alert | head -c 120
```

Expected: `active`, a whoami JSON, and the alert JSON unchanged.

- [ ] **Step 3: Deploy scanner-api (.83)** with `cd ~/projects/scanner && ./v2/deploy.sh`, then `curl -s http://192.168.6.83:8081/api/whoami`.
Expected: `active` and the whoami JSON.

- [ ] **Step 4: Deploy the radio tuner** to the rack (.84) and the Pi (wxsat backend). Follow the radio repo's documented flow (memory `radio-repo-and-viz`: rack deploy = `deploy.sh --rack` run on .84 from a synced tree; Pi = `deploy.sh` on radio.srvr). Then:

```bash
curl -s http://192.168.6.84:8080/api/whoami; curl -s http://radio.srvr:8080/api/whoami
curl -s -o /dev/null -w "%{http_code}\n" http://192.168.6.84:8080/api/stack-state
```

Expected: two whoami JSONs and `200`.

- [ ] **Step 5: Pre-flight, LAN side** (hosts are still open, so this goes through NPM with no auth):

```bash
curl -s https://rf.rg2.io/api/whoami
curl -s -H 'X-Real-IP: 8.8.8.8' -H 'X-Forwarded-For: 8.8.8.8' https://rf.rg2.io/api/whoami
```

Expected: `real_ip` is a `192.168.x.x` address (or the WAN IP `153.53.195.196` if NAT hairpins) and `trusted: true`. The forged headers must **not** change `real_ip` to `8.8.8.8`. A forged XFF *from LAN* is honoured by `real_ip` (private ranges are trusted) — that's acceptable because LAN is trusted. **If `real_ip` is the WAN IP:** add `153.53.195.196/32` to `lan_cidrs` in `auth.json` **and** set `TRUSTED_CIDRS=192.168.0.0/16,100.64.0.0/10,127.0.0.0/8,153.53.195.196/32` in each app's env file. Commit the registry change.

- [ ] **Step 6: Pre-flight, off-LAN and tailnet.** Ask the user to open `https://rf.rg2.io/api/whoami` (a) on the phone with Wi-Fi off (LTE), and (b) on the phone over the tailnet away from home, if Headscale routes rg2.io. Then paste both JSONs.
Gate: the LTE result must show a public `real_ip` with `trusted: false`. The tailnet result must show `trusted: true`. If the tailnet IP falls outside `100.64.0.0/10`, update `lan_cidrs` + `TRUSTED_CIDRS`. **Do not proceed to Task 8 until the LTE result is `trusted: false`.**

- [ ] **Step 7: Push branches** (no PRs yet):

```bash
cd ~/projects/platform-radio-auth && git push -u origin feat/radio-authentik-access
cd ~/projects/scanner && git push -u origin feat/authentik-write-guard
cd ~/projects/radio && git push -u origin feat/authentik-write-guard
```

---

### Task 8: Authentik objects + canary on rf.rg2.io

- [ ] **Step 1: Apply the Authentik side for all hosts.** It's inert until NPM points at it:

```bash
cd ~/projects/platform-radio-auth && set -a && . ~/.config/npm-proxy.env && . ~/.config/radio-auth.env && set +a
python3 tools/radio-auth.py apply --authentik-only && python3 tools/radio-auth.py plan --authentik-only
```

Expected: the first run creates 12 providers, 12 applications and their bindings, and appends to 2 outposts. The second (plan) run prints no `+`/`~` lines for Authentik.

- [ ] **Step 2: Verify the outposts kept their old providers.** Use the `mcp__authentik__outposts` tool: both `authentik Embedded Outpost` and `NPM Forward` must still list stirling-pdf/gotenberg/perktrack/nutctl/NPM Forward Auth - Chrome/update-manager (and esphome/neko on the embedded one), plus the 12 `radio-auth:` providers.

- [ ] **Step 3: Canary flip:**

```bash
python3 tools/radio-auth.py apply --npm-only --only rf.rg2.io && python3 tools/radio-auth.py plan --npm-only --only rf.rg2.io
ssh root@npmplus.srvr 'docker exec npmplus sh -c "grep -n \"allow\|deny\|satisfy\|auth_request \" /data/nginx/proxy_host/68.conf"'
```

Expected: `= npm rf.rg2.io converged` on the plan run. The conf shows `allow 192.168.0.0/16; allow 100.64.0.0/10; deny all; satisfy any;` and `auth_request /outpost.goauthentik.io/auth/nginx;`.

- [ ] **Step 4: LAN still open:**

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://rf.rg2.io/
curl -s https://rf.rg2.io/api/whoami
```

Expected: `200`, and `trusted: true`.

- [ ] **Step 5: Off-LAN matrix via test-exclude.** Use codeserver's NPM-seen IP from Task 7 Step 5 as `$ME`:

```bash
python3 tools/radio-auth.py test-exclude $ME
ssh root@npmplus.srvr 'docker exec npmplus grep -n "deny\|allow" /data/nginx/proxy_host/68.conf'   # deny $ME must come BEFORE allow 192.168.0.0/16
curl -s -o /dev/null -w "anon GET %{http_code} -> %{redirect_url}\n" https://rf.rg2.io/
```

Expected: the deny line comes first, then `anon GET 302 -> .../outpost.goauthentik.io/start?...`. If the deny is rendered after the allow, NPMplus doesn't preserve order: run `test-exclude-clear` and use the LTE phone for the matrix instead.

For the credentialed rows, the user creates two Authentik **app passwords** (Authentik → user settings → Tokens and App passwords): one on an account in `family` only (create a throwaway user `radio-test-family` in `family` if none exists), and one on `rgardner`. Store them only in shell variables:

```bash
read -rsp 'family user:pass ' FAM; echo; read -rsp 'admin user:pass ' ADM; echo
curl -s -u "$FAM" https://rf.rg2.io/api/whoami                                                    # admin:false, user set
curl -s -u "$FAM" -o /dev/null -w "family POST %{http_code}\n" -X POST -H 'Content-Type: application/json' -d '{}' https://rf.rg2.io/api/inventory   # 403
curl -s -u "$FAM" -H 'X-authentik-groups: homelab-admin' -o /dev/null -w "spoof POST %{http_code}\n" -X POST -d '{}' https://rf.rg2.io/api/inventory # 403
curl -s -u "$ADM" -o /dev/null -w "admin POST %{http_code}\n" -X POST -H 'Content-Type: application/json' -d '{}' https://rf.rg2.io/api/inventory   # 400 (validation) = got past the guard
python3 tools/radio-auth.py test-exclude-clear
```

Expected: `family POST 403`, `spoof POST 403`, `admin POST 400` (the empty inventory fails validation, which proves the guard let it through). Do **not** POST a real inventory.

- [ ] **Step 6: User spot check.** On the phone over LTE, open `https://rf.rg2.io/` → Authentik login → the editor loads. Pause here: the user confirms the canary before Task 9.

---

### Task 9: Roll out the read-only hosts, then the control hosts

- [ ] **Step 1: Batch A** (read-only, no app dependency):

```bash
for h in goes.rg2.io home.rg2.io ais.rg2.io acars.rg2.io adsb.rg2.io p25.rg2.io scanner.rg2.io; do
  python3 tools/radio-auth.py apply --npm-only --only $h || break
done
python3 tools/radio-auth.py plan --npm-only
```

Expected: each host prints `~ npm <host>`, and the final plan shows `= converged` for rf + batch A.

- [ ] **Step 2: Batch A checks**

```bash
for h in goes home ais acars adsb p25 scanner; do curl -s -o /dev/null -w "$h LAN %{http_code}\n" https://$h.rg2.io/; done
python3 tools/radio-auth.py test-exclude $ME
curl -s -o /dev/null -w "goes latest anon %{http_code}\n" https://goes.rg2.io/api/goes/latest
IMG=$(curl -s https://goes.rg2.io/api/goes/latest | python3 -c "import sys,json;d=json.load(sys.stdin);print(next(v for v in d.values() if isinstance(v,str) and '/api/goes/image/' in v))")
curl -s -o /dev/null -w "goes image anon %{http_code}\n" "https://goes.rg2.io${IMG#https://goes.rg2.io}"
curl -s -o /dev/null -w "goes gallery anon %{http_code}\n" https://goes.rg2.io/
curl -s -u "$FAM" -o /dev/null -w "scanner family %{http_code}\n" https://scanner.rg2.io/
curl -s -u "$ADM" -o /dev/null -w "scanner admin %{http_code}\n" https://scanner.rg2.io/
python3 tools/radio-auth.py test-exclude-clear
```

Expected: all LAN checks `200`; `goes latest anon 200`; `goes image anon 200`; `goes gallery anon 302`; `scanner family 403` (Authentik denies a non-member); `scanner admin 200`. If the image-path extraction fails, read the JSON and take the image URL field by hand.

- [ ] **Step 3: Gate on the Android plan.** Ask the user: "Flip radio/ems/wx/icecast now (the off-LAN Android app breaks until its auth update ships), or wait for the Android plan?" Do Step 4 only on an explicit "now", or after the Android update has shipped.

- [ ] **Step 4: Batch B**

```bash
for h in wx.rg2.io icecast.rg2.io ems.rg2.io radio.rg2.io; do
  python3 tools/radio-auth.py apply --npm-only --only $h || break
done
python3 tools/radio-auth.py plan
```

Expected: the final plan shows every host `= converged` and no Authentik changes.

- [ ] **Step 5: Batch B checks**

```bash
for u in https://radio.rg2.io/api/stack-state https://ems.rg2.io/api/r2/state https://wx.rg2.io/api/alert; do curl -s -o /dev/null -w "LAN %{http_code} $u\n" $u; done
curl -s -m 5 -o /dev/null -w "LAN fm.mp3 %{http_code}\n" https://icecast.rg2.io/fm.mp3
python3 tools/radio-auth.py test-exclude $ME
curl -s -o /dev/null -w "wx alert anon %{http_code}\n" https://wx.rg2.io/api/alert
curl -s -m 5 -o /dev/null -w "wx.mp3 anon %{http_code}\n" https://icecast.rg2.io/wx.mp3
curl -s -m 5 -o /dev/null -w "fm.mp3 anon %{http_code}\n" https://icecast.rg2.io/fm.mp3
curl -s -m 5 -u "$FAM" -o /dev/null -w "fm.mp3 family %{http_code}\n" https://icecast.rg2.io/fm.mp3
curl -s -u "$FAM" -X POST -o /dev/null -w "radio tune family %{http_code}\n" -H 'Content-Type: application/json' -d '{}' https://radio.rg2.io/api/tune
curl -s -u "$FAM" -X POST -o /dev/null -w "ems mode family %{http_code}\n" -H 'Content-Type: application/json' -d '{}' https://ems.rg2.io/api/r2/mode
curl -s -u "$FAM" -X POST -o /dev/null -w "radio scanner-proxy family %{http_code}\n" -d '{}' https://radio.rg2.io/api/scanner/r2/mode
curl -s -u "$ADM" https://radio.rg2.io/api/whoami
python3 tools/radio-auth.py test-exclude-clear
```

Expected: LAN rows `200`. (`-m 5` on the streams exits 28 after headers; the printed code is still the HTTP status.) `wx alert anon 200`, `wx.mp3 anon 200`, `fm.mp3 anon 302`, `fm.mp3 family 200`, all three family POSTs `403`, admin whoami `admin: true`. Do **not** send a real admin POST to `/api/tune` or `/api/r2/mode`: it would retune live hardware. The admin path was already proven on rf in Task 8.

- [ ] **Step 6: Embed check (user, off-LAN).** On the phone over LTE, open weather.bobgardner.org. The alert banner renders, the NOAA player plays `/wx.mp3`, and the GOES headline image loads. The user confirms.

---

### Task 10: Docs + PRs

**Files:**
- Modify: `CLAUDE.md`: add an "Access control (2026-10-01)" bullet at the top of "Current state", and annotate the NPM proxy map entries.
- Modify: `docs/deployment_notes.md`: replace the backlog line "NPM basic auth on control POSTs once the app has a settings screen" with a pointer to the spec plus the runbook below.

- [ ] **Step 1: CLAUDE.md bullet** (insert as the first bullet under "## Current state"):

```markdown
- **2026-10-01: Authentik access control on the 12 radio hosts** (spec
  `docs/superpowers/specs/2026-10-01-radio-authentik-access-design.md`).
  Off-LAN: `family` listens/views, `homelab-admin` controls; `scanner.rg2.io` is
  admin-only; LAN + tailnet fully trusted (NPM access list `radio-lan`,
  satisfy-any). Public carve-outs: `wx.rg2.io/api/alert`,
  `goes.rg2.io/api/goes/{latest,image/}`, `icecast.rg2.io/wx.mp3`. Source of truth
  `terraform/registry/auth.json` → `tools/radio-auth.py plan|apply|disable <host>`
  (creds `~/.config/{npm-proxy,radio-auth}.env`). Apps enforce off-LAN writes via
  `X-Real-IP` + `X-authentik-groups` (radio `authz.py`, scanner_api, wx_alert,
  rf_inventory); every app serves `GET /api/whoami` for debugging. Providers sit on
  the **embedded** outpost (NPMplus auth upstream = 192.168.6.95:9443). Rollback
  one host: `radio-auth.py disable <host>`.
```

- [ ] **Step 2: deployment_notes runbook section**

```markdown
## Radio access control runbook (2026-10-01)

- Add a host: add it to `terraform/registry/auth.json`, then `radio-auth.py plan`, then `apply --only <host>`.
- Debug "why am I 403/302": `curl https://<host>/api/whoami` (shows real_ip, user, groups, trusted, admin).
- Test the off-LAN path from codeserver: `radio-auth.py test-exclude <codeserver NPM-seen IP>` … `test-exclude-clear`.
- Authentik down → off-LAN 5xx only; LAN unaffected.
- WAN IP / tailnet changes: update `lan_cidrs` **and** each app's `TRUSTED_CIDRS`.
```

- [ ] **Step 3: Commit + PRs**

```bash
cd ~/projects/platform-radio-auth
git add CLAUDE.md docs/deployment_notes.md terraform/registry/auth.json
git commit -m "docs: radio Authentik access control live — CLAUDE.md + runbook

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
git push
gh pr create --base main --title "Radio apps: Authentik access control (family listens, admin controls)" --body "$(printf 'Spec + plan in docs/superpowers. Registry-driven reconciler tools/radio-auth.py; write guard + /api/whoami in rf-inventory and wx-alert. Companion PRs: radio + scanner feat/authentik-write-guard.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)')"
cd ~/projects/scanner && gh pr create --base main --title "scanner-api: off-LAN write guard + /api/whoami" --body "$(printf 'Platform spec 2026-10-01-radio-authentik-access.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)')"
cd ~/projects/radio && gh pr create --base main --title "sdr-tuner: off-LAN write guard + /api/whoami" --body "$(printf 'Platform spec 2026-10-01-radio-authentik-access.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)')"
```

Expected: three PR URLs. Do not merge; the user decides.
