#!/usr/bin/env python3
"""Validate terraform/registry/*.json before it reaches a provisioner.

The registries are hand-edited and drive real hosts (`present: true` devices get
units laid down; auth.json becomes the NPM trusted-LAN list), so a slip here is
a production change. Pure functions return a list of error strings; main()
prints them and exits non-zero.

usage: validate_registry.py [registry_dir]
"""
import ipaddress
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
REGISTRY = ROOT / "terraform" / "registry"
DEFAULT_HOST = "radio.srvr"            # devices with no "host" live on the attic Pi
WIRE_FORMATS = {"CS16", "CU8", "CS8"}
# Apps that carry their own copy of the trusted-LAN list (must match auth.json).
GUARD_SOURCES = (
    "terraform/modules/radio-compute/wx_alert.py",
    "terraform/modules/rf-inventory/rf_inventory.py",
    "terraform/modules/radio-compute/fm_multi.py",
    "terraform/modules/comics-display/comics.py",
    "terraform/modules/radio-compute/app/authz.py",
    "terraform/modules/scanner-compute/app/scanner_api.py",
)


def check_devices(reg):
    errs = []
    devices = reg.get("devices")
    if not isinstance(devices, dict) or not devices:
        return ["devices.json: missing or empty 'devices' object"]
    ports, serials = {}, {}
    for name, d in devices.items():
        where = f"devices.json: {name}"
        if not isinstance(d.get("present"), bool):
            errs.append(f"{where}: 'present' must be true or false")
            continue
        for key in ("domain", "role"):
            if not d.get(key):
                errs.append(f"{where}: missing '{key}'")
        wf = d.get("wire_format")
        if wf is not None and wf not in WIRE_FORMATS:
            errs.append(f"{where}: wire_format {wf!r} not one of {sorted(WIRE_FORMATS)}")
        if d["present"] and d.get("paused"):
            errs.append(f"{where}: present:true and 'paused' are contradictory "
                        f"(a paused device must be present:false or it gets re-enabled)")
        if d["present"] and d.get("retired"):
            errs.append(f"{where}: present:true and 'retired' are contradictory "
                        f"(a decommissioned device must be present:false or its units "
                        f"get provisioned again)")
        if d.get("retired") and d.get("paused"):
            errs.append(f"{where}: 'retired' and 'paused' are contradictory "
                        f"(paused means it comes back; retired means it does not)")
        if d["present"] and d.get("managed_by"):
            errs.append(f"{where}: present:true and 'managed_by' are contradictory "
                        f"(two owners would both lay down units)")
        if not d["present"]:
            continue
        host = d.get("host") or DEFAULT_HOST
        if d.get("port") is not None:
            other = ports.setdefault((host, d["port"]), name)
            if other != name:
                errs.append(f"{where}: port {d['port']} on {host} is already used by {other}")
        if d.get("serial"):
            other = serials.setdefault(str(d["serial"]), name)
            if other != name:
                errs.append(f"{where}: serial {d['serial']} is already claimed by {other} "
                            f"(one dongle cannot be present in two seats)")
    return errs


def check_hosts(reg):
    errs, ips, fqdns = [], {}, {}
    for name, h in (reg.get("hosts") or {}).items():
        where = f"hosts.json: {name}"
        fqdn = h.get("fqdn")
        if not fqdn:
            errs.append(f"{where}: missing 'fqdn'")
        elif fqdns.setdefault(fqdn, name) != name:
            errs.append(f"{where}: fqdn {fqdn} duplicates {fqdns[fqdn]}")
        ip = (h.get("net") or {}).get("ip")
        if not ip:
            continue
        try:
            addr = str(ipaddress.ip_interface(ip).ip)
        except ValueError:
            errs.append(f"{where}: net.ip {ip!r} is not an address")
            continue
        if ips.setdefault(addr, name) != name:
            errs.append(f"{where}: ip {addr} duplicates {ips[addr]}")
    return errs


def _nets(cidrs):
    return {ipaddress.ip_network(c, strict=True) for c in cidrs}


def check_auth(reg, guard_sources=None):
    """guard_sources: {label: python source text} of apps embedding the list."""
    errs = []
    cidrs = reg.get("lan_cidrs")
    if not isinstance(cidrs, list) or not cidrs:
        return ["auth.json: 'lan_cidrs' must be a non-empty list"]
    try:
        nets = _nets(cidrs)
    except ValueError as e:
        return [f"auth.json: lan_cidrs: {e}"]
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    for n in sorted(nets, key=str):
        if n.version == 4 and n.prefixlen < 24 and n != cgnat:
            errs.append(f"auth.json: lan_cidrs {n} is wider than a /24 — trusted LAN is a "
                        f"list of named VLANs, not a supernet (untrusted VLANs live inside it)")
    groups = reg.get("groups") or {}
    seen = {}
    for host, h in (reg.get("hosts") or {}).items():
        where = f"auth.json: {host}"
        if h.get("access") not in groups:
            errs.append(f"{where}: access {h.get('access')!r} is not a defined group "
                        f"({sorted(groups)})")
        npm_id = h.get("npm_id")
        if not isinstance(npm_id, int):
            errs.append(f"{where}: npm_id must be an integer")
        elif seen.setdefault(npm_id, host) != host:
            errs.append(f"{where}: npm_id {npm_id} duplicates {seen[npm_id]}")
        for p in h.get("public_paths", []):
            if not p.startswith("/") or p == "/":
                errs.append(f"{where}: public_paths entry {p!r} must be a path below / "
                            f"(a bare / would make the whole host public)")
    loopback = ipaddress.ip_network("127.0.0.0/8")
    for label, text in (guard_sources or {}).items():
        m = re.search(r"DEFAULT_TRUSTED_CIDRS\s*=\s*\((.*?)\)", text, re.S)
        if not m:
            errs.append(f"{label}: DEFAULT_TRUSTED_CIDRS not found")
            continue
        literal = "".join(re.findall(r'"([^"]*)"', m.group(1)))
        try:
            app = _nets(c.strip() for c in literal.split(",") if c.strip()) - {loopback}
        except ValueError as e:
            errs.append(f"{label}: DEFAULT_TRUSTED_CIDRS: {e}")
            continue
        if app != nets:
            extra = ", ".join(sorted(map(str, app - nets))) or "-"
            missing = ", ".join(sorted(map(str, nets - app))) or "-"
            errs.append(f"{label}: DEFAULT_TRUSTED_CIDRS is out of step with auth.json "
                        f"lan_cidrs (app-only: {extra}; auth.json-only: {missing})")
    return errs


def check_rf_inventory(reg, devices):
    errs, ids = [], set()
    for n in reg.get("nodes", []):
        nid = n.get("id")
        if not nid:
            errs.append("rf_inventory.json: node without an id")
        elif nid in ids:
            errs.append(f"rf_inventory.json: duplicate node id {nid}")
        ids.add(nid)
        if n.get("kind") == "sdr" and n.get("ref_id") not in devices:
            errs.append(f"rf_inventory.json: sdr node {nid} references unknown device "
                        f"{n.get('ref_id')!r}")
        elif (n.get("kind") == "sdr" and not n.get("staged")
              and (devices.get(n.get("ref_id")) or {}).get("retired")):
            errs.append(f"rf_inventory.json: sdr node {nid} draws retired device "
                        f"{n.get('ref_id')!r} as live (mark the node staged or remove it)")
    eids = set()
    for e in reg.get("edges", []):
        if e.get("id") in eids:
            errs.append(f"rf_inventory.json: duplicate edge id {e.get('id')}")
        eids.add(e.get("id"))
        for end in ("from_node", "to_node"):
            if e.get(end) not in ids:
                errs.append(f"rf_inventory.json: edge {e.get('id')} {end} -> missing node "
                            f"{e.get(end)!r}")
    return errs


def check_mounts(reg):
    errs = []
    for mount, m in (reg.get("mounts") or {}).items():
        if not mount.startswith("/"):
            errs.append(f"mounts.json: {mount!r} must start with /")
        if not isinstance(m, dict) or not m.get("domain"):
            errs.append(f"mounts.json: {mount}: missing 'domain'")
    return errs


def validate(registry_dir=REGISTRY, root=ROOT):
    registry_dir = pathlib.Path(registry_dir)
    errs, data = [], {}
    for path in sorted(registry_dir.glob("*.json")):
        try:
            data[path.name] = json.loads(path.read_text())
        except ValueError as e:
            errs.append(f"{path.name}: invalid JSON: {e}")
    if "devices.json" in data:
        errs += check_devices(data["devices.json"])
    if "hosts.json" in data:
        errs += check_hosts(data["hosts.json"])
    if "auth.json" in data:
        sources = {}
        for rel in GUARD_SOURCES:
            p = pathlib.Path(root) / rel
            if p.exists():
                sources[rel] = p.read_text()
        errs += check_auth(data["auth.json"], sources)
    if "rf_inventory.json" in data and "devices.json" in data:
        errs += check_rf_inventory(data["rf_inventory.json"],
                                   data["devices.json"].get("devices") or {})
    if "mounts.json" in data:
        errs += check_mounts(data["mounts.json"])
    return errs, sorted(data)


def main(argv):
    errs, files = validate(argv[0] if argv else REGISTRY)
    for e in errs:
        print(e)
    print(f"validate_registry: {len(files)} files, {len(errs)} problem(s)")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
