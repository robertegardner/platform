# NPMplus Real-IP Spoofing Hardening & `auth.json` Follow-Ups (S-05, S-07)

## 1. Why NPMplus Allows `X-Forwarded-For` Spoofing (S-05)

NPMplus (`192.168.40.49`) enables `ngx_http_realip_module` with broad private
(`set_real_ip_from` RFC1918) trust ranges by default. That lets any client on an
**untrusted** VLAN (`IoT .5`, `Guest .8`, `phones .11`, `DMZ .40`, `Cameras .90`)
or hairpinned through `.40.1` / `.6.1` send:

```http
X-Forwarded-For: 192.168.6.10
```

Because `ngx_http_realip_module` rewrites `$remote_addr` **before** access
lists and `proxy_set_header X-Real-IP $remote_addr` run, a spoofed header can
bypass both the NPMplus `radio-lan` ACL and backend `X-Real-IP` write guards.

## 2. Remediation (2026-12-23: done per host, through the NPM API)

`radio-auth.py apply|harden` writes `set_real_ip_from 127.0.0.1;` into every managed host's
`advanced_config`. NPMplus renders that inside `server{}`, where a `set_real_ip_from`
REPLACES the list inherited from `http{}`, so the host trusts no forwarded address at all.
No container edit, nothing to redo after an NPMplus update, and the HA sync carries it.
Proven on `rf.rg2.io`: before, a request from a private address with
`X-Forwarded-For: 203.0.113.9` was treated as that address (302 to sign-in); after, the
header is ignored and `verify-realip` prints `OK`.

- Exposure was internal only: a public source address was never trusted, so the internet
  could not spoof - a client on an untrusted internal VLAN could.
- A host NOT in `auth.json` still has the default trust. A host that gets a proxy in front
  of NPMplus (e.g. a cloudflared connector) needs that proxy's `/32` in its own
  `set_real_ip_from` line - the tool leaves a host that sets its own list alone.
- All 12 managed hosts carry it since 2026-12-23 (both NPM nodes checked).
- Still owed: one `verify-realip` run from an untrusted VLAN or cellular.

The container-wide route below is the alternative (it would also cover unmanaged hosts):


1. Inspect the active `set_real_ip_from` directives inside the NPMplus container:
   ```bash
   grep -rn 'set_real_ip_from\|real_ip_header' /etc/nginx/ /data/nginx/
   ```
2. Restrict `set_real_ip_from` to **only** actual upstream reverse proxies
   (e.g. Cloudflare edge ranges if proxied, or **none** if port-forwarded
   directly). Do **not** include RFC1918 ranges (`10.0.0.0/8`,
   `172.16.0.0/12`, `192.168.0.0/16`) or `100.64.0.0/10` unless a specific
   single-host upstream proxy IP requires it (use a `/32`).
   - In NPMplus, check `SKIP_IP_RANGES` / `TRUST_FORWARDED_PROTO` / custom
     `http_top.conf` under `/data/nginx/custom/http_top.conf`.
   - Reload nginx after verifying: `nginx -t && nginx -s reload`.
3. Run `tools/radio-auth.py apply` so every managed proxy host picks up the
   updated `more_clear_input_headers 'X-Real-IP';` strip block in
   `advanced_config`.
4. Verify from a **non-`192.168.6.10`** host on an untrusted VLAN (e.g. phone
   Wi-Fi `.11.x` or Guest `.8.x`, or cellular with a valid Authentik session):
   ```bash
   set -a; . ~/.config/npm-proxy.env; . ~/.config/radio-auth.env; set +a
   python3 tools/radio-auth.py verify-realip radio.rg2.io
   ```
   Expected result: `OK: spoofed IP was ignored.` (must **not** report
   `real_ip='192.168.6.10'`).

## 3. `terraform/registry/auth.json` Follow-Up (`comics.rg2.io` & `wxr.rg2.io`)

- **`comics.rg2.io`:** Find its live `npm_id` via `python3 tools/npm-proxy.py list`,
  then add it to `terraform/registry/auth.json` under `"hosts"` and run
  `python3 tools/radio-auth.py apply --only comics.rg2.io`:
  ```json
  "comics.rg2.io": {
    "npm_id": <LIVE_NPM_ID>,
    "access": "listen",
    "public_paths": ["/current.png", "/current.bmp", "/next.png", "/next.bmp"]
  }
  ```
  The four image endpoints stay unauthenticated for the ESP32-S3 ePaper panel,
  while `/` and all `/api/*` management routes require LAN or Authentik
  `listen` access (and writes require LAN or `homelab-admin`).
- **`wxr.rg2.io` / `radar.rg2.io`:** Intentionally kept public for the
  cross-origin `weather.bobgardner.org` radar embed. Its nginx proxy to
  `goes-archive` (`.85:8095`) is now restricted to `/api/goes/wxlayer/` only
  (blocking `/api/goes/anim`, `/api/goes/emwin*`, and `/api/goes/space`).
