"""Pure core of radio-auth.py — payload builders + convergence diffs.

No I/O except load_registry(). Spec:
docs/superpowers/specs/2026-10-01-radio-authentik-access-design.md
"""
import ipaddress
import json
import re
from urllib.parse import urlsplit

ACCESS_LEVELS = ("listen", "admin")
TEMPLATE_KEYS = ("authorization_flow", "invalidation_flow", "property_mappings",
                 "access_token_validity")
# Fields of an NPMplus location this tool writes for a public carve-out.
LOCATION_KEYS = ("path", "forward_scheme", "forward_host", "forward_port",
                 "npmplus_auth_request", "npmplus_access_list_ids",
                 "npmplus_access_list_type")


# Server-level nginx (NPMplus renders advanced_config inside server{}). Strips
# any client-supplied X-authentik-* and incoming X-Real-IP before any location
# runs, so a forged identity can't reach a backend on public carve-outs or
# ungated hosts; gated locations then set fresh values from auth_request.
STRIP_MARK = "# radio-auth: strip client-forged identity headers"
STRIP_AUTHENTIK_LINE = "more_clear_input_headers 'X-authentik-*';"
STRIP_REALIP_LINE = "more_clear_input_headers 'X-Real-IP';"
STRIP_BLOCK = f"{STRIP_MARK}\n{STRIP_AUTHENTIK_LINE}\n{STRIP_REALIP_LINE}"


def with_strip(advanced_config):
    cfg = advanced_config or ""
    if STRIP_MARK in cfg:
        if STRIP_REALIP_LINE in cfg:
            return cfg
        lines = cfg.splitlines()
        out = []
        for line in lines:
            out.append(line)
            if line.strip() == STRIP_AUTHENTIK_LINE:
                out.append(STRIP_REALIP_LINE)
        if STRIP_REALIP_LINE not in out:
            out.append(STRIP_REALIP_LINE)
        return "\n".join(out) + ("\n" if cfg.endswith("\n") else "")
    return (cfg.rstrip("\n") + "\n\n" if cfg.strip() else "") + STRIP_BLOCK + "\n"


# A host with proxy_paths carries live audio. NPMplus buffers proxied responses
# and flushes them in blocks (~2 s apart at 128 kbps, 5-12 s on voice mounts);
# the browser plays that as rebuffering once Icecast's connect burst is used up.
# NPMplus locations take no nginx of their own, so this is server-level, like the
# hand-set lines on icecast.rg2.io and fm.rg2.io.
UNBUFFER_MARK = "# radio-auth: live audio is proxied here - never buffer it"
UNBUFFER_BLOCK = f"{UNBUFFER_MARK}\nproxy_buffering off;\nproxy_request_buffering off;"


def _sets_proxy_buffering(cfg):
    """True when the config already has a proxy_buffering directive outside a
    comment, on its own line or sharing one - a second one stops nginx loading."""
    return any(re.search(r"(^|[;{}\s])proxy_buffering\s", line.split("#", 1)[0])
               for line in cfg.splitlines())


def with_unbuffered(advanced_config):
    cfg = advanced_config or ""
    if _sets_proxy_buffering(cfg):
        return cfg
    return (cfg.rstrip("\n") + "\n\n" if cfg.strip() else "") + UNBUFFER_BLOCK + "\n"


# NPMplus's http{} trusts X-Forwarded-For from every private range
# (set_real_ip_from), and the realip module rewrites $remote_addr from it before
# the access list or `X-Real-IP $remote_addr` run - so a client on any internal
# VLAN could claim a LAN address (clearing the X-Real-IP header does not touch
# that path). A set_real_ip_from in server{} REPLACES the inherited list, so one
# loopback entry leaves no client able to forward an address. Nothing sits in
# front of NPMplus (the names resolve straight to the WAN address); a host that
# ever gets a proxy in front needs that proxy's /32 here instead.
NOTRUST_MARK = ("# radio-auth: trust no forwarded client address "
                "(overrides NPMplus's private-range list)")
NOTRUST_BLOCK = f"{NOTRUST_MARK}\nset_real_ip_from 127.0.0.1;"


def _sets_real_ip_from(cfg):
    return any(re.search(r"(^|[;{}\s])set_real_ip_from\s", line.split("#", 1)[0])
               for line in cfg.splitlines())


def with_no_forwarded_trust(advanced_config):
    """Leave a host that already sets its own trust list alone."""
    cfg = advanced_config or ""
    if _sets_real_ip_from(cfg):
        return cfg
    return (cfg.rstrip("\n") + "\n\n" if cfg.strip() else "") + NOTRUST_BLOCK + "\n"


def host_config(live, entry):
    """The advanced_config a registry host should carry."""
    cfg = with_no_forwarded_trust(with_strip(live.get("advanced_config")))
    return with_unbuffered(cfg) if (entry or {}).get("proxy_paths") else cfg


def npm_harden_patch(live, entry=None):
    cfg = host_config(live, entry)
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
        for p, target in entry.get("proxy_paths", {}).items():
            if not p.startswith("/"):
                raise ValueError(f"{host}: proxy path {p!r} must start with /")
            parse_target(f"{host} proxy {p}", target)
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


def parse_target(what, url):
    """'http://host:port' -> (scheme, host, port); ValueError otherwise."""
    u = urlsplit(url) if isinstance(url, str) else None
    try:
        port = u.port if u else None
    except ValueError:
        port = None
    if not u or u.scheme not in ("http", "https") or not u.hostname or not port \
            or u.path not in ("", "/"):
        raise ValueError(f"{what}: target {url!r} must be http(s)://host:port")
    return u.scheme, u.hostname, port


def _proxy_location(path, target, auth, acl_ids, acl_type):
    """A location forwarded to a DIFFERENT backend than the host (proxy_paths),
    e.g. radio.rg2.io/fm.mp3 -> Icecast so the page's crossorigin=anonymous
    <audio> stays same-origin and rides the host's own session."""
    scheme, host, port = parse_target(path, target)
    return {"path": path, "forward_scheme": scheme, "forward_host": host,
            "forward_port": port, "npmplus_auth_request": auth,
            "npmplus_access_list_ids": acl_ids, "npmplus_access_list_type": acl_type}


def _strip(loc):
    return {k: loc.get(k) for k in LOCATION_KEYS}


def npm_enable_patch(live, entry, acl_id):
    public = entry.get("public_paths", [])
    proxied = entry.get("proxy_paths", {})
    existing = live.get("locations") or []
    foreign = [loc for loc in existing if loc.get("path") not in public
               and loc.get("path") not in proxied]
    locations = foreign + [_public_location(live, p) for p in public]
    locations += [_proxy_location(p, t, "authentik", [acl_id], "custom")
                  for p, t in proxied.items()]
    patch = {"npmplus_auth_request": "authentik", "npmplus_access_list_ids": [acl_id],
             "npmplus_access_list_type": "custom", "locations": locations,
             "advanced_config": host_config(live, entry)}
    converged = (live.get("npmplus_auth_request") == "authentik"
                 and (live.get("advanced_config") or "") == patch["advanced_config"]
                 and live.get("npmplus_access_list_ids") == [acl_id]
                 and live.get("npmplus_access_list_type") == "custom"
                 and [_strip(l) for l in existing] == [_strip(l) for l in locations])
    return None if converged else patch


def npm_disable_patch(live, entry):
    public = entry.get("public_paths", [])
    proxied = entry.get("proxy_paths", {})
    existing = live.get("locations") or []
    # Proxy paths stay (open, like the host) so the page keeps its stream.
    locations = [loc for loc in existing if loc.get("path") not in public
                 and loc.get("path") not in proxied]
    locations += [_proxy_location(p, t, "none", [], "public") for p, t in proxied.items()]
    if (live.get("npmplus_auth_request") == "none"
            and not live.get("npmplus_access_list_ids")
            and [_strip(l) for l in existing] == [_strip(l) for l in locations]):
        return None
    return {"npmplus_auth_request": "none", "npmplus_access_list_ids": [],
            "npmplus_access_list_type": "public", "locations": locations}
