#!/usr/bin/env python3
"""npm-proxy — automate NPMplus proxy-host repoints (cutover helper).

NPMplus (Nginx Proxy Manager fork) exposes the standard NPM REST API on the
admin port (:81). Auth: POST /api/tokens with an admin identity/secret yields
a short-lived JWT; proxy hosts are CRUD at /api/nginx/proxy-hosts.

Usage:
  npm-proxy.py list
  npm-proxy.py repoint <domain> <forward_host> <forward_port>
  npm-proxy.py clone <src-domain> <new-domain> <forward_host> <forward_port>
                     (new host copying the source's cert/SSL/websocket settings)

Credentials come from the environment (never commit them):
  NPM_URL       default https://192.168.40.49:81
  NPM_IDENTITY  admin email
  NPM_SECRET    admin password
e.g. keep them in ~/.config/npm-proxy.env (chmod 600) and run:
  set -a; . ~/.config/npm-proxy.env; set +a; tools/npm-proxy.py list

Self-signed admin cert -> TLS verification is disabled for this host.
"""
import json
import os
import ssl
import sys
import urllib.error
import urllib.request


def build_ssl_context(ca_bundle=None, insecure=False):
    """Build a TLS context; verifies certificates by default."""
    ctx = ssl.create_default_context(cafile=ca_bundle or None)
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


NPM_URL = os.environ.get("NPM_URL", "https://192.168.40.49:81").rstrip("/")
NPM_CA_BUNDLE = os.environ.get("NPM_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
NPM_TLS_INSECURE = os.environ.get("NPM_TLS_INSECURE", "").strip().lower() in ("1", "true", "yes")
CTX = build_ssl_context(NPM_CA_BUNDLE, NPM_TLS_INSECURE)


def api(path, method="GET", body=None, cookie=None, want_cookie=False):
    url = NPM_URL + path
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Content-Type": "application/json",
                 **({"Cookie": cookie} if cookie else {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=10, context=CTX) as resp:
            if want_cookie:
                return resp.getheader("Set-Cookie")
            return json.loads(resp.read().decode() or "null")
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            sys.exit(
                f"TLS verification failed for {url}; set NPM_CA_BUNDLE=/path/to/ca.crt "
                "(preferred) or NPM_TLS_INSECURE=1"
            )
        raise


def get_token():
    """NPMplus (unlike upstream NPM) returns the JWT as an HttpOnly cookie
    (__Host-Http-token), not in the response body — replay the cookie."""
    ident, secret = os.environ.get("NPM_IDENTITY"), os.environ.get("NPM_SECRET")
    if not ident or not secret:
        sys.exit("set NPM_IDENTITY and NPM_SECRET in the environment "
                 "(see header; keep them in ~/.config/npm-proxy.env)")
    set_cookie = api("/api/tokens", "POST",
                     {"identity": ident, "secret": secret}, want_cookie=True)
    if not set_cookie or "token=" not in set_cookie:
        sys.exit("login succeeded but no token cookie returned — API change?")
    return set_cookie.split(";", 1)[0]  # "__Host-Http-token=..."


# Fields the PUT/POST endpoints accept back (strip ids/timestamps/computed).
# NB: NPMplus 400s if legacy `access_list_id` is sent on POST *or* PUT — omit
# it. Preserve NPMplus's own auth/ACL fields so repoint/clone do not fail open.
EDITABLE = [
    "domain_names", "forward_scheme", "forward_host", "forward_port",
    "certificate_id", "ssl_forced", "hsts_enabled", "hsts_subdomains",
    "http2_support", "block_exploits", "caching_enabled",
    "allow_websocket_upgrade", "advanced_config",
    "npmplus_auth_request", "npmplus_access_list_ids", "npmplus_access_list_type",
    "enabled", "meta", "locations",
]


def is_host_open(host):
    """Return True if a proxy host lacks an Authentik + ACL gate (fail-open)."""
    return (host.get("npmplus_auth_request") != "authentik"
            or not host.get("npmplus_access_list_ids"))


def build_clone_payload(src_host, new_domain, fhost, fport):
    """Build a POST /api/nginx/proxy-hosts payload cloning settings + auth/ACL."""
    payload = {k: src_host[k] for k in EDITABLE if k in src_host}
    payload["domain_names"] = [new_domain]
    payload["forward_host"], payload["forward_port"] = fhost, fport
    return payload


def main():
    args = sys.argv[1:]
    if not args or args[0] not in ("list", "repoint", "clone"):
        sys.exit(__doc__)
    token = get_token()
    hosts = api("/api/nginx/proxy-hosts", cookie=token)

    if args[0] == "clone":
        src_domain, new_domain, fhost, fport = args[1], args[2], args[3], int(args[4])
        matches = [h for h in hosts if src_domain in h["domain_names"]]
        if len(matches) != 1:
            sys.exit(f"{len(matches)} proxy hosts match {src_domain!r} — refusing")
        if any(new_domain in h["domain_names"] for h in hosts):
            sys.exit(f"{new_domain} already exists — use repoint")
        payload = build_clone_payload(matches[0], new_domain, fhost, fport)
        created = api("/api/nginx/proxy-hosts", "POST", payload, cookie=token)
        print(f"created #{created.get('id')}: {new_domain} -> {fhost}:{fport} "
              f"(settings cloned from {src_domain})")
        if is_host_open(payload):
            print(f"WARNING: {new_domain} has no Authentik/ACL gate (fail-open); "
                  f"add it to terraform/registry/auth.json and run tools/radio-auth.py apply",
                  file=sys.stderr)
        else:
            print(f"NOTE: register {new_domain} (npm_id={created.get('id')}) in "
                  f"terraform/registry/auth.json and run tools/radio-auth.py apply "
                  f"so its per-host forward_single Authentik provider is created.",
                  file=sys.stderr)
        return

    if args[0] == "list":
        for h in hosts:
            print(f"{h['id']:>3}  {','.join(h['domain_names']):<28} -> "
                  f"{h['forward_scheme']}://{h['forward_host']}:{h['forward_port']}"
                  f"{'' if h.get('enabled') else '  [DISABLED]'}")
        return

    domain, fhost, fport = args[1], args[2], int(args[3])
    matches = [h for h in hosts if domain in h["domain_names"]]
    if len(matches) != 1:
        sys.exit(f"{len(matches)} proxy hosts match {domain!r} — refusing")
    h = matches[0]
    old = f"{h['forward_host']}:{h['forward_port']}"
    payload = {k: h[k] for k in EDITABLE if k in h}
    payload["forward_host"], payload["forward_port"] = fhost, fport
    api(f"/api/nginx/proxy-hosts/{h['id']}", "PUT", payload, cookie=token)
    print(f"{domain}: {old} -> {fhost}:{fport}")


if __name__ == "__main__":
    main()
