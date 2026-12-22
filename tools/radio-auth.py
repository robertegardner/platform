#!/usr/bin/env python3
"""radio-auth — converge Authentik + NPMplus to terraform/registry/auth.json.

Spec: docs/superpowers/specs/2026-10-01-radio-authentik-access-design.md

Usage:
  radio-auth.py plan  [--only HOST]
  radio-auth.py apply [--only HOST] [--authentik-only | --npm-only]
  radio-auth.py harden [--only HOST]   strip client-forged X-authentik-* / X-Real-IP (no gating)
  radio-auth.py verify-realip [HOST]   probe /api/whoami with spoofed XFF/X-Real-IP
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
import urllib.error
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
AUTHENTIK_CA_BUNDLE = os.environ.get("AUTHENTIK_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
AUTHENTIK_TLS_INSECURE = os.environ.get("AUTHENTIK_TLS_INSECURE", "").strip().lower() in ("1", "true", "yes")
CTX = npm.build_ssl_context(AUTHENTIK_CA_BUNDLE, AUTHENTIK_TLS_INSECURE)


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
    try:
        with urllib.request.urlopen(req, timeout=15, context=CTX) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            sys.exit(
                f"TLS verification failed for {url}; set AUTHENTIK_CA_BUNDLE=/path/to/ca.crt "
                "(preferred) or AUTHENTIK_TLS_INSECURE=1"
            )
        raise


def ak_one(path, field, value, **params):
    """Exact match on field — list filters can be silently ignored."""
    return core.pick_exact(ak(path, params=params)["results"], field, value)


def ak_app(slug):
    """Application by slug via the detail endpoint. NB: the list filter
    core/applications/?slug= is unreliable (returned radio-rf for radio-radio)."""
    try:
        return ak(f"core/applications/{slug}/")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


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
                    grp = ak_one("core/groups/", "name", g, name=g)
                    if not grp:
                        sys.exit(f"authentik group {g!r} not found")
                    self.groups[g] = grp["pk"]
        self.oauth = {}
        for cname in reg.get("oauth_clients", {}):
            p = ak_one("providers/oauth2/", "name", cname, search=cname)
            if not p:
                sys.exit(f"oauth2 provider {cname!r} not found (create it first; see spec)")
            self.oauth[cname] = p
        self.federate_pks = [self.oauth[n]["pk"] for n in reg.get("federate", [])]

    def ensure_host(self, host, entry):
        """Returns the provider pk (None in dry-run when it would be created)."""
        name = core.provider_name(host)
        prov = ak_one("providers/proxy/", "name", name, name__iexact=name)
        want = core.provider_payload(host, self.template)
        if not prov:
            print(f"  + authentik provider {name}")
            prov = None if self.dry else ak("providers/proxy/", "POST", want)
        else:
            drift = {k: v for k, v in want.items() if prov.get(k) != v}
            if drift:
                print(f"  ~ authentik provider {name}: {sorted(drift)}")
                if not self.dry:
                    ak(f"providers/proxy/{prov['pk']}/", "PATCH", core.provider_patch(drift))
        pk = prov["pk"] if prov else None
        if prov and self.federate_pks:
            have = prov.get("jwt_federation_providers") or []
            merged = core.outpost_union(have, self.federate_pks)
            if merged != have:
                print(f"  ~ federation {name}: +{[p for p in merged if p not in have]}")
                if not self.dry:
                    ak(f"providers/proxy/{prov['pk']}/", "PATCH",
                       core.provider_patch({"jwt_federation_providers": merged}))

        slug = core.app_slug(host)
        app = ak_app(slug)
        if not app:
            print(f"  + authentik application {slug}")
            if not self.dry:
                app = ak("core/applications/", "POST", core.app_payload(host, pk))
        if app:
            have = {b["group_obj"]["name"]: b["pk"]
                    for b in ak("policies/bindings/", params={"target": app["pk"]})["results"]
                    if b.get("group") and b.get("target") == app["pk"]}
            desired = core.binding_groups(entry, self.reg["groups"])
            managed = {g for names in self.reg["groups"].values() for g in names}
            add, remove = core.binding_changes(have, desired, managed)
            for g in add:
                print(f"  + binding {slug} -> group {g}")
                if not self.dry:
                    ak("policies/bindings/", "POST",
                       {"target": app["pk"], "group": self.groups[g], "order": desired.index(g),
                        "enabled": True, "negate": False, "timeout": 30})
            for bpk in remove:
                gone = next(g for g, b in have.items() if b == bpk)
                print(f"  - binding {slug} -> group {gone}")
                if not self.dry:
                    ak(f"policies/bindings/{bpk}/", "DELETE")
        return pk

    def ensure_outposts(self, provider_pks):
        for oname in self.reg["outposts"]:
            out = ak_one("outposts/instances/", "name", oname, name__iexact=oname)
            if not out:
                sys.exit(f"outpost {oname!r} not found")
            merged = core.outpost_union(out["providers"], [p for p in provider_pks if p])
            if merged != out["providers"]:
                print(f"  ~ outpost {oname}: +{[p for p in merged if p not in out['providers']]}")
                if not self.dry:
                    ak(f"outposts/instances/{out['pk']}/", "PATCH", {"providers": merged})


    def ensure_oauth_clients(self):
        for cname, want in self.reg.get("oauth_clients", {}).items():
            p = self.oauth[cname]
            patch = core.oauth_client_patch(p, want)
            if patch:
                print(f"  ~ oauth client {cname}: grant_types -> {patch['grant_types']}")
                if not self.dry:
                    ak(f"providers/oauth2/{p['pk']}/", "PATCH", patch)
            app = ak_app(cname)
            if not app:
                sys.exit(f"application {cname!r} missing for oauth client")
            have = {b["group_obj"]["name"]: b["pk"]
                    for b in ak("policies/bindings/", params={"target": app["pk"]})["results"]
                    if b.get("group") and b.get("target") == app["pk"]}
            desired = core.binding_groups(want, self.reg["groups"])
            managed = {g for names in self.reg["groups"].values() for g in names}
            add, remove = core.binding_changes(have, desired, managed)
            for g in add:
                print(f"  + binding {cname} -> group {g}")
                if not self.dry:
                    ak("policies/bindings/", "POST",
                       {"target": app["pk"], "group": self.groups[g], "order": desired.index(g),
                        "enabled": True, "negate": False, "timeout": 30})
            for bpk in remove:
                print(f"  - binding {cname} -> {next(g for g, b in have.items() if b == bpk)}")
                if not self.dry:
                    ak(f"policies/bindings/{bpk}/", "DELETE")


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

    def harden(self, host, entry):
        """Strip client-forged X-authentik-* without gating the host."""
        live = npm.api(f"/api/nginx/proxy-hosts/{entry['npm_id']}", cookie=self.cookie)
        if host not in live["domain_names"]:
            sys.exit(f"npm host #{entry['npm_id']} is {live['domain_names']}, not {host} — fix registry")
        patch = core.npm_harden_patch(live, entry)
        if patch is None:
            print(f"  = npm {host} hardened")
            return
        print(f"  ~ npm {host}: advanced_config (header strip / unbuffered stream)")
        if not self.dry:
            npm.api(f"/api/nginx/proxy-hosts/{entry['npm_id']}", "PUT", patch, cookie=self.cookie)
            after = npm.api(f"/api/nginx/proxy-hosts/{entry['npm_id']}", cookie=self.cookie)
            if not after["meta"].get("nginx_online", True):
                sys.exit(f"!! {host}: nginx_online=false: {after['meta'].get('nginx_err')}")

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


def verify_realip(host="radio.rg2.io"):
    """Probe https://<host>/api/whoami with spoofed XFF/X-Real-IP headers."""
    spoof = "192.168.6.10"
    url = f"https://{host}/api/whoami"
    req = urllib.request.Request(
        url,
        headers={
            "X-Forwarded-For": spoof,
            "X-Real-IP": spoof,
            "User-Agent": "radio-auth-verify-realip/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        sys.exit(f"verify-realip: {url} returned HTTP {e.code} (run from an allowed host or authenticated session)")
    except (urllib.error.URLError, ValueError) as e:
        sys.exit(f"verify-realip: failed against {url}: {e}")
    seen = str(data.get("real_ip") or "")
    print(f"verify-realip: {url} saw real_ip={seen!r} trusted={data.get('trusted')}")
    if seen == spoof:
        print("FAIL: NPMplus honored spoofed X-Forwarded-For / X-Real-IP (192.168.6.10).",
              file=sys.stderr)
        print("      See docs/npm-realip-hardening.md to remove RFC1918 set_real_ip_from.",
              file=sys.stderr)
        sys.exit(1)
    print("OK: spoofed IP was ignored.")


def main():
    args = sys.argv[1:]
    if not args or args[0] not in ("plan", "apply", "harden", "verify-realip",
                                   "disable", "test-exclude", "test-exclude-clear"):
        sys.exit(__doc__)
    cmd = args.pop(0)
    if cmd == "verify-realip":
        verify_realip(args[0] if args else "radio.rg2.io")
        return
    reg = core.load_registry(REGISTRY)
    if reg["app_group"] != "Radio Platform":
        sys.exit("registry app_group must be 'Radio Platform' (core.app_payload)")
    only = None
    if "--only" in args:
        only = args[args.index("--only") + 1]
        if only not in reg["hosts"]:
            sys.exit(f"{only} not in registry")
    hosts = {h: e for h, e in reg["hosts"].items() if only in (None, h)}

    if cmd == "harden":
        n = Npm(reg, dry=False)
        for host, entry in hosts.items():
            n.harden(host, entry)
        return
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
        a.ensure_oauth_clients()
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
