# Radio apps — Authentik access control (design)

Date: 2026-10-01 · Branch: `feat/radio-authentik-access` · Status: approved design, pre-plan

## Intent

Today every radio `*.rg2.io` host is open to the internet: anyone can listen,
and anyone can retune the single-tuner RF chain (one anonymous POST to
`/api/r2/mode` kills P25 for everyone). Goal — **tiered access**:

- **Anonymous (off-LAN):** nothing, except the two public weather embeds.
- **`family` group:** listen + view every radio UI/stream.
- **`homelab-admin` group:** control (any mutating call).
- **LAN + tailnet:** fully trusted, exactly as today (listen + control, no login).

Success: from the internet, an unauthenticated browser gets the Authentik login;
a `family` user can listen but gets 403 on control; a `homelab-admin` user can do
everything; weather.bobgardner.org embeds keep working for the public; nothing
in the house changes.

## Decisions (user-confirmed)

1. Tiered model: family listens, homelab-admin controls.
2. Non-browser clients: LAN/tailnet bypass; the Android app sends an Authentik
   app password (HTTP Basic) on every request; Wear/Garmin work on LAN only.
3. Public carve-outs for the weather.bobgardner.org embeds.
4. LAN is fully trusted (no admin gate on LAN control).
5. Mechanism: NPMplus-native Authentik forward-auth + backend method guard,
   driven by one registry + one idempotent reconciler (not Terraform, not
   per-app OIDC).

## Existing building blocks (verified 2026-10-01)

- Authentik 2026.8.3; outpost **"NPM Forward"** already fronts NPMplus
  forward-auth for `perks`/`ups`/`updates`/`stirling`/`gotenberg.rg2.io`, all
  `forward_single` proxy providers with `intercept_header_auth: true` (accepts
  `Authorization: Basic user:app-password` without a redirect).
- Groups: `family`, `homelab-admin` (and `users`).
- NPMplus's Authentik `auth_request` upstream is the **embedded outpost** at
  `192.168.6.95:9443`. Forwarded identity headers are `X-authentik-username`,
  `-groups`, `-email`, `-name`, `-uid`, `-entitlements`. NPMplus access lists
  render as `allow …; deny all; satisfy any;`. Authentik API from codeserver:
  `https://authentik-vm.srvr:9443/api/v3/` (`auth.rg2.io` 404s from inside).
- NPMplus proxy hosts carry `npmplus_auth_request: "authentik"`, per-location
  `npmplus_auth_request: "none"` overrides (perks uses these for `/api/v1/`,
  `/healthz`), and access lists (`npmplus_access_list_ids`/`_type`).
- `radio-android` already has `RadioSettings.basicAuthHeader()`, attached today
  only on write calls.

## Scope

| Host | NPM id | Backend | Access | Public paths | Write guard |
|---|---|---|---|---|---|
| radio.rg2.io | 38 | .84:8080 | listen | — | radio `app.py` |
| ems.rg2.io | 44 | .83:8081 | listen | — | scanner `scanner_api.py` |
| wx.rg2.io | 47 | .84:8090 | listen | `/api/alert` | `wx_alert.py` |
| goes.rg2.io | 60 | .85:8095 | listen | `/api/goes/latest`, `/api/goes/image/` | — (read-only) |
| icecast.rg2.io | 39 | .82:8000 | listen | `/wx.mp3` | — |
| home.rg2.io | 62 | .88:8080 | listen | — | — |
| p25.rg2.io | 46 | radio.srvr:8081 | listen | — | — (read-only mode) |
| ais.rg2.io | 65 | .83:8100 | listen | — | — |
| acars.rg2.io | 64 | .86:8342 | listen | — | — |
| adsb.rg2.io | 61 | .86:8080 | listen | — | — |
| rf.rg2.io | 68 | .92:8080 | listen | — | `rf_inventory.py` |
| scanner.rg2.io | 45 | .83:8080 | **admin** | — | n/a — op25 console can't be patched, so the whole host is admin-only |

`listen` = Authentik application bound to `family` + `homelab-admin`
(policy mode `any`); `admin` = bound to `homelab-admin` only.

Out of scope: `w`/`p.rg2.io`, `bobgardner.org`, `vantage.rg2.io`, `wxr.rg2.io`,
`platform.rg2.io`, `flightradar.rg2.io`, `comics.rg2.io`.

Icecast source publishes go straight to `192.168.6.82:8000`, never through
NPM — unaffected.

## Components

### 1. `terraform/registry/auth.json` — source of truth

```json
{
  "lan_cidrs": ["192.168.0.0/16", "100.64.0.0/10"],
  "groups": { "listen": "family", "admin": "homelab-admin" },
  "outposts": ["authentik Embedded Outpost", "NPM Forward"],
  "template_provider": "Provider for perktrack",
  "hosts": {
    "radio.rg2.io":   { "npm_id": 38, "access": "listen" },
    "goes.rg2.io":    { "npm_id": 60, "access": "listen",
                        "public_paths": ["/api/goes/latest", "/api/goes/image/"] },
    "scanner.rg2.io": { "npm_id": 45, "access": "admin" }
  }
}
```

It covers all 12 hosts in the scope table. `template_provider` supplies the
authorization/invalidation flows and property mappings, which are copied so new
providers match the existing ones. The tailnet CIDR must be confirmed against
the Headscale config during implementation.

### 2. `tools/radio-auth.py` — idempotent reconciler

Stdlib Python, the same style as `tools/npm-proxy.py` (whose `api()`/`get_token()`
it reuses for NPMplus). Credentials come from the untracked
`~/.config/radio-auth.env`: the NPM admin identity/secret plus a **write-scoped
Authentik API token**. The `claude-mcp` token is read-only and must not be
widened.

Subcommands:

- `plan` prints the diff between the registry and live state. It never writes.
- `apply` converges, in this order:
  1. **Authentik.** For each host, ensure a proxy provider named
     `radio-auth: <host>` (`mode=forward_single`, `external_host=https://<host>`,
     flows and mappings from the template). Ensure an application with slug
     `radio-<host-prefix>`, group "Radio Platform", and policy mode `any`.
     Ensure group bindings matching `access`. Ensure the provider is in the
     provider lists of **both** `authentik Embedded Outpost` and `NPM Forward`.
     NPMplus's `auth_request` upstream is `192.168.6.95:9443`, the embedded
     outpost; the existing forward-auth providers sit in both. Outpost updates
     must *append*, never replace.
  2. **NPMplus.** Ensure an access list `radio-lan` that allows `lan_cidrs` with
     satisfy-any. For each host, set `npmplus_auth_request: "authentik"` and
     attach `radio-lan`. For each `public_paths` entry, ensure a location with
     `npmplus_auth_request: "none"` and the same forward host and port.
  - Fields the tool owns: auth_request, access list, and the
    `public_paths` locations. It never modifies cert, SSL, forward target,
    websocket, or other locations. It never touches a host that isn't in the
    registry.
- `--only <host>` limits plan/apply to one host, for canary rollout.
- `disable <host>` sets the NPM host back to `auth_request: none`, removes the
  access list, and removes the tool-added locations. The Authentik objects are
  left in place because they're inert. This is the per-host rollback.
- `--test-exclude <ip>` prepends `deny <ip>` to `radio-lan` so the off-LAN path
  can be exercised from codeserver. `--test-exclude-clear` removes it. If
  NPMplus access lists can't express an ordered deny, a temporary second access
  list attached to the host under test is the fallback.

Pure functions (`desired_state(registry)`, `diff(desired, live)`) are kept
separate from the HTTP calls so they can be unit-tested against JSON fixtures.

### 3. Write guard — same rule in each write-capable app

Revised 2026-10-01 after reading the live NPMplus templates: trust is keyed on
**`X-Real-IP`**, not on whether identity headers are absent. NPMplus's
`proxy-headers.conf` always sets `X-Real-IP $remote_addr`, overwriting any
client value, and its `real_ip` config only honours `X-Forwarded-For` from
private ranges. Keying on absent identity headers would wrongly downgrade a LAN
browser that happens to hold an Authentik session, because whether the
`auth_request` subrequest runs under `satisfy any` depends on nginx handler
order.

```python
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
TRUSTED_NETS = <TRUSTED_CIDRS env, default 192.168.0.0/16,100.64.0.0/10,127.0.0.0/8>

def auth_context(headers) -> dict:
    # no X-Real-IP = a direct LAN call that never went through NPM = trusted
    real_ip, user, groups (split on "|")
    trusted = (not real_ip) or real_ip in TRUSTED_NETS
    admin   = trusted or ADMIN_GROUP in groups

def is_forbidden_write(method, headers) -> bool:
    return method in WRITE_METHODS and not auth_context(headers)["admin"]
```

On a forbidden write the app returns `403 {"ok": false, "error": "admin required"}`.
Each app also serves **`GET /api/whoami`**, which returns `auth_context(headers)`.
It is the pre-flight probe (what client IP and identity does the backend see,
from LAN and from LTE) and a permanent debugging aid.

If pre-flight shows LAN clients arriving with the WAN IP (hairpin NAT; the
existing NPM "Local Access Only" list allows `153.53.195.196` for this reason),
add that IP to the registry's `lan_cidrs` **and** to each app's `TRUSTED_CIDRS`
env.

- **radio** (radio repo): a new pure module `files/opt/sdr-tuner/authz.py`,
  imported by `app.py` in a `@app.before_request` registered **before** the
  wxsat upstream proxy, and added to `deploy.sh`'s install lists.
- **scanner** (`v2/scanner_api.py`): guard at the top of `do_POST`, plus the
  whoami route in `do_GET`.
- **platform** (`modules/rf-inventory/rf_inventory.py`,
  `modules/radio-compute/wx_alert.py`): the same, inline.

The .84 `/api/scanner/*` and `/api/wxsat/*` proxies forward client headers.
The downstream guard therefore sees the same `X-Real-IP` and identity and
reaches the same decision.

### 4. Android app (`~/radio-android`) — separate plan

The app has no credential storage or settings screen yet; `RadioApp` uses
`InMemoryRadioSettings()` with `authHeader = null`. This component therefore
gets its **own implementation plan**: encrypted credential store, settings UI,
and an OkHttp interceptor shared with ExoPlayer. The rollout step that flips
radio, ems, wx and icecast waits for it, or for the user explicitly accepting
off-LAN app breakage in the meantime.


- Attach `authHeader` to **every** HTTP request: the API clients in
  `RadioApi.kt`/`ScannerApi.kt` and ExoPlayer's stream source via
  `DefaultHttpDataSource.Factory().setDefaultRequestProperties(...)`.
- Change the settings copy from "NPM basic auth" to "Authentik username + app
  password".
- Wear OS and Garmin Connect IQ are unchanged and work on LAN only.

## Data flow

- **LAN or tailnet:** the client IP matches `radio-lan`, so satisfy-any lets the
  request through without a login. `X-Real-IP` is a LAN or tailnet address, so
  the guard allows everything, even if identity headers also arrive. Behavior
  matches today.
- **Off-LAN browser:** `auth_request` goes to the embedded outpost (192.168.6.95:9443). Without a session
  the browser gets a 302 to `auth.rg2.io` for login, then the binding check runs
  (non-member: Authentik's access-denied page). With a session, NPM forwards
  `X-authentik-username/groups`, overwriting any client-sent values. GETs pass;
  writes pass only for `homelab-admin`, and otherwise get a 403 from the app.
- **Off-LAN Android app:** sends `Authorization: Basic`, which
  `intercept_header_auth` resolves to the user. The same rules apply.
- **Public paths:** the location has `auth_request: none`, so access is open.

## Failure modes

| Failure | Effect | Handling |
|---|---|---|
| Authentik or outpost down | Off-LAN gets 5xx; LAN unaffected (auth never runs) | Acceptable. Nothing in the house depends on it. |
| A host misbehaves after the flip | That host only | `radio-auth.py disable <host>` |
| Client-IP assumption wrong (hairpin NAT or a Cloudflare proxy makes LAN look external, or external look LAN) | Bypass over-broad or never fires | **Pre-flight gate** (rollout step 1). Do not proceed if an off-LAN request is logged with a `192.168/16` or `100.64/10` source. |
| Spoofed `X-authentik-*` from LAN | Treated as trusted | By design (LAN = full trust) |
| Spoofed `X-authentik-*` from off-LAN | Overwritten by NPM after auth | Verified in the e2e matrix |
| Spoofed `X-Real-IP` / `X-Forwarded-For` from off-LAN | NPM overwrites `X-Real-IP` with `$remote_addr`; `real_ip` only honours XFF from private ranges | Verified in pre-flight via `/api/whoami` |
| Old app (Basic only on writes) off-LAN | Reads get the HTML login → app errors | Ship the app update before flipping radio/ems/icecast |
| `home.rg2.io` `/fm.mp3` tile off-LAN | `<audio>` can't follow the login redirect until icecast has a session | Cosmetic. The tile links out instead of autoplaying when playback fails. |
| Long Icecast streams | `auth_request` runs once at request start | No mid-stream drop |

## Rollout

1. **Pre-flight.** Ship the guard and `/api/whoami` first; it is inert until NPM
   gates the host. Then read `https://rf.rg2.io/api/whoami` from LAN, from the
   tailnet, and from a phone on LTE (also with a forged
   `X-Forwarded-For: 192.168.1.1`). LAN and tailnet must be `trusted`; LTE must
   not be. Confirm the Headscale CIDR.
2. `radio-auth.py apply` for the Authentik side only. The objects are inert
   until NPM points at them.
3. Ship the write guard to radio, scanner, rf-inventory, and wx-alert. It's a
   no-op without identity headers.
4. Canary: `--only rf.rg2.io`, then run the e2e matrix.
5. `goes` (with the embed check), `home`, `ais`, `acars`, `adsb`, `p25`, `scanner`.
6. Ship the Android app update; the user adds an Authentik app password.
7. `radio`, `ems`, `wx`, `icecast`, then the embed check on weather.bobgardner.org
   from off-LAN (alert banner + `/wx.mp3` + GOES headline).
8. The user does a final phone-on-LTE pass. Update CLAUDE.md's NPM proxy map
   and the `deployment_notes`.

## Testing

- **Guard unit tests** (each repo): no headers / `family` / `homelab-admin`, each
  with GET and POST. Missing headers allow; family POST is forbidden; admin POST
  is allowed; family GET is allowed.
- **Reconciler unit tests:** `desired_state` and `diff` against fixtures. Cover
  an idempotent re-run (empty diff), one host added, a public path added, the
  outpost append that keeps the other 6 providers, and `disable` round-trips.
- **E2E matrix** (from codeserver under `--test-exclude`, per host): anonymous
  GET → 302 to auth.rg2.io; app-password GET → 200; family POST → 403;
  admin POST → 2xx; public path anonymous → 200; spoofed
  `X-authentik-groups: homelab-admin` with family creds → 403; scanner.rg2.io
  family → denied. A LAN run without `--test-exclude` → 200 everywhere with
  no login.
