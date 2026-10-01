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
