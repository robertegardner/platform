"""Off-LAN write guard for the sdr-tuner API.

Platform spec 2026-10-01-radio-authentik-access. NPMplus always sets X-Real-IP
to the true client ($remote_addr) and, for off-LAN requests, forwards
Authentik's X-authentik-* identity. Proxy headers are honoured ONLY when the
socket peer is in TRUSTED_PROXIES; otherwise the caller is judged by its own
peer address. Fails closed when neither is available or valid.
"""
import ipaddress
import os

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
# Keep in step with platform terraform/registry/auth.json lan_cidrs
# (platform/tools/validate_registry.py checks).
DEFAULT_TRUSTED_CIDRS = (
    "192.168.6.0/24,192.168.85.0/24,192.168.4.0/24,192.168.15.0/24,"
    "192.168.152.0/24,192.168.20.0/24,192.168.2.0/24,192.168.3.0/24,"
    "192.168.10.0/24,100.64.0.0/10,127.0.0.0/8")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS", DEFAULT_TRUSTED_CIDRS).split(",")
    if c.strip())
# Reverse proxies allowed to assert X-Real-IP / X-authentik-*. Fail closed:
# an empty list trusts NO proxy headers.
DEFAULT_TRUSTED_PROXIES = "127.0.0.1/32,192.168.40.47/32,192.168.40.48/32,192.168.40.49/32"
TRUSTED_PROXIES = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES).split(",")
    if c.strip())


def _ip_in(ip, nets):
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(addr in net for net in nets)


def _ip_trusted(ip):
    return _ip_in(ip, TRUSTED_NETS)


def _from_proxy(peer):
    if not TRUSTED_PROXIES:
        return False
    return _ip_in(peer, TRUSTED_PROXIES)


def auth_context(headers, peer=None):
    """Identify caller from proxy headers (only if peer is trusted) or peer IP.
    Fails closed: missing/invalid IP is never trusted."""
    via_proxy = _from_proxy(peer)
    real_ip = (headers.get("X-Real-IP") or "").strip() if via_proxy else ""
    user = (headers.get("X-authentik-username") or "") if via_proxy else ""
    groups = ([g for g in (headers.get("X-authentik-groups") or "").split("|") if g]
              if via_proxy else [])
    real_ip = real_ip or (peer or "")
    trusted = _ip_trusted(real_ip)
    return {"real_ip": real_ip, "user": user, "groups": groups,
            "trusted": trusted, "admin": trusted or ADMIN_GROUP in groups}


def is_forbidden_write(method, headers, peer=None):
    return method.upper() in WRITE_METHODS and not auth_context(headers, peer)["admin"]
