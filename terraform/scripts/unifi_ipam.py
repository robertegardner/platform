"""UniFi IPAM helper for Terraform LXC guardrail.
Canonical copy: homelab-monitor/terraform/scripts/unifi_ipam.py
(keep the platform repo copy byte-identical)."""
import json, sys, ssl, urllib.request, urllib.parse, urllib.error, base64, ipaddress, os, time, hashlib, http.cookiejar, fcntl, tempfile

RECENT_SECONDS = 30 * 86400  # last_ip counts as "in use" only if seen within 30 days
RETRY_CODES = (429, 503)     # UniFi rate-limits logins; Terraform fans out one process per check
MAX_TRIES = 5
SESSION_TTL = 300            # reuse a UniFi login across processes for 5 min (kills per-check fanout)


def _session_fresh(ts, now, ttl=SESSION_TTL):
    """True if a cached session stamped at `ts` is still usable at `now`."""
    return 0 <= (now - ts) < ttl


def _session_path(host, user):
    """Per host+user session-cache path in the system tempdir."""
    key = hashlib.sha1(f"{host}|{user}".encode()).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), f".unifi_ipam_sess_{key}.json")


def _retry_wait(attempt, retry_after, jitter):
    """Seconds to sleep before retrying a rate-limited request. Honors a
    Retry-After value if the server sent one, else exponential backoff capped
    at 8s, plus caller-supplied jitter to de-sync concurrent processes."""
    base = retry_after if retry_after else min(2 ** attempt, 8)
    return base + jitter


def _identity(u):
    """A client's self-identifier: its UniFi alias (`name`, which reserve-on-create
    sets to the LXC hostname) falling back to DHCP `hostname`. Empty if neither."""
    return (u.get("name") or u.get("hostname") or "").lower()


def evaluate_conflict(users, ip, self_host, now_epoch):
    """Return (conflict: bool, owner: str, reason: str).
    Conflict if a client that is NOT us holds `ip` as a fixed reservation, or was
    last-seen on it within RECENT_SECONDS. "Us" = a client whose UniFi name/hostname
    matches self_host (reserve-on-create sets `name`, so LXCs without a DHCP hostname
    still self-exclude). A non-empty self_host never matches an identity-less client."""
    self_l = (self_host or "").lower()

    def is_self(u):
        return bool(self_l) and _identity(u) == self_l

    for u in users:
        if is_self(u):
            continue
        if u.get("use_fixedip") and u.get("fixed_ip") == ip:
            return True, u.get("name") or u.get("hostname") or u.get("mac", "?"), "reserved"
    for u in users:
        if is_self(u):
            continue
        if u.get("last_ip") == ip and (now_epoch - int(u.get("last_seen") or 0)) < RECENT_SECONDS:
            return True, u.get("name") or u.get("hostname") or u.get("mac", "?"), "recently-active"
    return False, "", "free"


def network_id_for_ip(networks, ip):
    """Match ip against each network's ip_subnet (CIDR) and return its _id ("" if none)."""
    addr = ipaddress.ip_address(ip)
    for n in networks:
        subnet = n.get("ip_subnet")
        if not subnet:
            continue
        try:
            if addr in ipaddress.ip_network(subnet, strict=False):
                return n.get("_id", "")
        except ValueError:
            continue
    return ""


def build_reservation(users, mac, ip, network_id, name):
    """Return (user_id, body) for a fixed IP reservation. Sets the UniFi `name`
    alias so the client self-excludes on future conflict checks (LXCs often report
    no DHCP hostname). Raises KeyError if no user doc matches mac."""
    mac_l = mac.lower()
    for u in users:
        if (u.get("mac") or "").lower() == mac_l:
            return u["_id"], {"use_fixedip": True, "fixed_ip": ip, "network_id": network_id, "name": name}
    raise KeyError(f"no UniFi client doc for MAC {mac}")


class UnifiClient:
    def __init__(self):
        self.host = os.environ.get("UNIFI_HOST", "https://192.168.6.1").rstrip("/")
        self.site = os.environ.get("UNIFI_SITE", "default")
        self.user = os.environ["UNIFI_USER"]
        self.pw = os.environ["UNIFI_PASS"]
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.cj = urllib.request.HTTPCookieProcessor()
        self.opener = urllib.request.build_opener(self.cj, urllib.request.HTTPSHandler(context=self.ctx))
        self.csrf = ""
        self._cache = _session_path(self.host, self.user)
        self._from_cache = False

    def _req(self, method, url, body=None):
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(MAX_TRIES):
            r = urllib.request.Request(url, data=data, method=method)
            r.add_header("Content-Type", "application/json")
            if self.csrf:
                r.add_header("X-CSRF-Token", self.csrf)
            try:
                resp = self.opener.open(r, timeout=15)
            except urllib.error.HTTPError as e:
                # A cached session the server has since expired -> re-login once and retry.
                if e.code in (401, 403) and self._from_cache and attempt < MAX_TRIES - 1:
                    self._from_cache = False
                    self._forget_session()
                    self._real_login()
                    continue
                if e.code in RETRY_CODES and attempt < MAX_TRIES - 1:
                    ra = e.headers.get("Retry-After")
                    ra = int(ra) if ra and ra.isdigit() else 0
                    time.sleep(_retry_wait(attempt, ra, (os.getpid() % 1000) / 1000.0 * 1.5))
                    continue
                raise
            h = resp.headers.get("x-csrf-token")
            if h:
                self.csrf = h
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}

    def _token_from_jar(self):
        for c in self.cj.cookiejar:
            if c.name == "TOKEN":
                return c.value
        return ""

    def _set_token_cookie(self, value):
        host = urllib.parse.urlparse(self.host).hostname
        c = http.cookiejar.Cookie(0, "TOKEN", value, None, False, host, True, False,
                                  "/", True, True, int(time.time()) + 3600, False, None, None, {})
        self.cj.cookiejar.set_cookie(c)

    def _load_session(self):
        try:
            with open(self._cache) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return False
        tok = d.get("token")
        if not tok or not _session_fresh(d.get("ts", 0), int(time.time())):
            return False
        self.csrf = d.get("csrf", "")
        self._set_token_cookie(tok)
        return True

    def _save_session(self):
        tok = self._token_from_jar()
        if not tok:
            return
        tmp = f"{self._cache}.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"token": tok, "csrf": self.csrf, "ts": int(time.time())}, f)
        os.replace(tmp, self._cache)

    def _forget_session(self):
        try:
            os.remove(self._cache)
        except OSError:
            pass

    def _real_login(self):
        self._req("POST", f"{self.host}/api/auth/login", {"username": self.user, "password": self.pw})
        if not self.csrf:  # decode from TOKEN cookie JWT
            tok = self._token_from_jar()
            if tok:
                p = tok.split(".")[1]
                p += "=" * (-len(p) % 4)
                self.csrf = json.loads(base64.urlsafe_b64decode(p)).get("csrfToken", "")

    def login(self):
        # Serialize concurrent processes on a lock so only the first logs in; the rest
        # reuse the cached session. This collapses the per-check login fanout (one process
        # per Terraform data source / reserve) that otherwise trips UniFi's 429 limiter.
        with open(f"{self._cache}.lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if self._load_session():
                self._from_cache = True
                return
            self._real_login()
            self._save_session()

    def _net(self, path):
        return f"{self.host}/proxy/network/api/s/{self.site}{path}"

    def users(self):
        return self._req("GET", self._net("/rest/user")).get("data", [])

    def networks(self):
        return self._req("GET", self._net("/rest/networkconf")).get("data", [])

    def put_user(self, uid, body):
        return self._req("PUT", self._net(f"/rest/user/{uid}"), body)


def _cmd_check():
    q = json.load(sys.stdin)
    ip, self_host = q["ip"], q.get("self", "")
    cli = UnifiClient(); cli.login()
    conflict, owner, reason = evaluate_conflict(cli.users(), ip, self_host, int(time.time()))
    json.dump({"conflict": "true" if conflict else "false", "owner": owner, "reason": reason}, sys.stdout)


def _cmd_reserve(argv):
    ip, mac, name = argv[0], argv[1], argv[2]
    cli = UnifiClient(); cli.login()
    nid = network_id_for_ip(cli.networks(), ip)
    if not nid:
        sys.exit(f"no UniFi network matches {ip}")
    uid, body = build_reservation(cli.users(), mac, ip, nid, name)
    cli.put_user(uid, body)
    print(f"reserved {name} {mac} -> {ip} (net {nid})")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: unifi_ipam.py check|reserve ...")
    if sys.argv[1] == "check":
        _cmd_check()
    elif sys.argv[1] == "reserve":
        _cmd_reserve(sys.argv[2:])
    else:
        sys.exit(f"unknown command {sys.argv[1]}")
