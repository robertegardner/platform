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


# Server-level nginx (NPMplus renders advanced_config inside server{}). Strips
# any client-supplied X-authentik-* before any location runs, so a forged
# identity can't reach a backend on public carve-outs or ungated hosts; gated
# locations then set fresh values from auth_request (final-review #2).
STRIP_MARK = "# radio-auth: strip client-forged identity headers"
STRIP_BLOCK = STRIP_MARK + "\nmore_clear_input_headers 'X-authentik-*';"


def with_strip(advanced_config):
    cfg = advanced_config or ""
    if STRIP_MARK in cfg:
        return cfg
    return (cfg.rstrip("\n") + "\n\n" if cfg.strip() else "") + STRIP_BLOCK + "\n"


def npm_harden_patch(live):
    cfg = with_strip(live.get("advanced_config"))
    return None if cfg == (live.get("advanced_config") or "") else {"advanced_config": cfg}


def pick_exact(results, field, value):
    """First result whose field equals value (case-insensitive) — never trust
    that the API honoured the filter (final-review #4)."""
    want = value.casefold()
    return next((r for r in results if str(r.get(field, "")).casefold() == want), None)


def binding_changes(have, desired, managed):
    """have: {group_name: binding_pk}. Returns (group names to add in order,
    binding pks to remove) — removal limited to registry-managed groups."""
    add = [g for g in desired if g not in have]
    remove = [pk for g, pk in have.items() if g in managed and g not in desired]
    return add, remove


def provider_patch(fields):
    """Authentik re-validates `mode` on any proxy-provider PATCH (400 without it)."""
    return {**fields, "mode": "forward_single"}


def oauth_client_patch(live, want):
    """Grant types for an OAuth2 client. API-created clients start with [] and
    then fail every grant with invalid_grant (2026-10-01 spike)."""
    if set(live.get("grant_types") or []) == set(want["grant_types"]):
        return None
    return {"grant_types": list(want["grant_types"])}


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
    clients = reg.setdefault("oauth_clients", {})
    for name, c in clients.items():
        if c.get("access") not in ACCESS_LEVELS:
            raise ValueError(f"oauth client {name}: access must be one of {ACCESS_LEVELS}")
        if not c.get("grant_types"):
            raise ValueError(f"oauth client {name}: grant_types required")
    for name in reg.setdefault("federate", []):
        if name not in clients:
            raise ValueError(f"federate {name!r} is not a registry oauth_client")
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
             "npmplus_access_list_type": "custom", "locations": locations,
             "advanced_config": with_strip(live.get("advanced_config"))}
    converged = (live.get("npmplus_auth_request") == "authentik"
                 and (live.get("advanced_config") or "") == patch["advanced_config"]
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
