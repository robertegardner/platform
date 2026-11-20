#!/usr/bin/env python3
"""rf-inventory — a living RF-chain registry (rf.rg2.io).

A stdlib-only http.server (pattern copied from modules/dashboard/dashboard.py).
It serves two surfaces over ONE data file (terraform/registry/rf_inventory.json):

  /            the Node-RED-style editor (static editor.html)
  /view        a read-only phone schematic (auto-rendered SVG, attic-diagram look)
  /api/*       the editor's JSON API (inventory read/write, devices, drift,
               git commit+push, static phone-page export)

The phone renderer here is the single source of truth for both /view and the
committed offline file docs/rf-inventory.html — the editor calls /api/export-phone
to regenerate it. Config rides in /etc/rf-inventory/rf-inventory.env.
"""

import html
import ipaddress
import json
import os
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------- #
# Config (env-tunable; the provisioner writes rf-inventory.env keep-if-absent) #
# --------------------------------------------------------------------------- #
PORT = int(os.environ.get("RF_PORT", "8080"))
REPO_DIR = os.environ.get("RF_REPO_DIR", "/opt/rf-inventory/repo")
INVENTORY_PATH = os.environ.get(
    "RF_INVENTORY_PATH", os.path.join(REPO_DIR, "terraform/registry/rf_inventory.json")
)
DEVICES_PATH = os.environ.get(
    "RF_DEVICES_PATH", os.path.join(REPO_DIR, "terraform/registry/devices.json")
)
PHONE_HTML_PATH = os.environ.get(
    "RF_PHONE_HTML_PATH", os.path.join(REPO_DIR, "docs/rf-inventory.html")
)
EDITOR_HTML_PATH = os.environ.get("RF_EDITOR_HTML", "/opt/rf-inventory/editor.html")
GIT_BRANCH = os.environ.get("RF_GIT_BRANCH", "rf-inventory")
DEPLOY_KEY = os.environ.get("RF_DEPLOY_KEY", "/etc/rf-inventory/deploy_key")
GIT_AUTHOR = os.environ.get("RF_GIT_AUTHOR", "rf-inventory <rf-inventory@rg2.io>")

# Kind colors — shared with editor.html (must match for a coherent look).
KIND_COLORS = {
    "antenna": "#e6a94b",
    "lna": "#5bd08a",
    "filter": "#b48bff",
    "splitter": "#37c6d2",
    "sdr": "#4aa3ff",
    "host": "#9aa7b0",
    "usb-hub": "#f0894b",
    "poe": "#e8618e",
}
LIBRARY_FOR_KIND = {
    "antenna": "antennas",
    "lna": "lnas",
    "filter": "filters",
    "splitter": "splitters",
    "host": "hosts",
    "usb-hub": "usb_hubs",
    "poe": "poe_sources",
}
# All library arrays the data file carries (validated + normalized as lists).
LIBRARY_KEYS = ("hosts", "antennas", "lnas", "filters", "splitters",
                "usb_hubs", "poe_sources")
# Wire "layers" — how the schematic + phone toggle group edges.
EDGE_LAYERS = ("rf", "usb", "power")
LAYER_COLORS = {"usb": "#8ba0aa", "power": "#e8618e"}
# Node kinds that draw DC power (their component may carry draw_w for the rollup).
POWER_CONSUMER_KINDS = ("host", "usb-hub", "lna", "poe")


# --------------------------------------------------------------------------- #
# Data access                                                                  #
# --------------------------------------------------------------------------- #
def load_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def load_inventory():
    return load_json(INVENTORY_PATH)


def load_devices():
    """Return devices.json's `devices` map (or {} if unreadable)."""
    try:
        return load_json(DEVICES_PATH).get("devices", {})
    except (OSError, ValueError):
        return {}


def save_inventory(inv):
    """Write atomically, bumping version + updated. Returns the new version."""
    inv["version"] = int(inv.get("version", 0)) + 1
    inv["updated"] = time.strftime("%Y-%m-%d")
    tmp = INVENTORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(inv, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, INVENTORY_PATH)
    return inv["version"]


def validate_inventory(inv):
    """Cheap structural guard — returns an error string, or None if OK."""
    if not isinstance(inv, dict):
        return "payload is not an object"
    for key in (*LIBRARY_KEYS, "nodes", "edges"):
        if not isinstance(inv.get(key), list):
            return f"missing or non-list '{key}'"
    node_ids = set()
    for n in inv["nodes"]:
        if not isinstance(n, dict) or "id" not in n or "kind" not in n:
            return "a node is missing id/kind"
        if n["id"] in node_ids:
            return f"duplicate node id {n['id']}"
        node_ids.add(n["id"])
        if n["kind"] not in KIND_COLORS:
            return f"node {n['id']} has unknown kind {n['kind']}"
    for e in inv["edges"]:
        if not isinstance(e, dict) or "from_node" not in e or "to_node" not in e:
            return "an edge is missing from_node/to_node"
        if e.get("link") and e["link"] not in EDGE_LAYERS:
            return f"edge {e.get('id', '?')} has unknown link {e['link']}"
    return None


# --------------------------------------------------------------------------- #
# Drift vs devices.json                                                        #
# --------------------------------------------------------------------------- #
def compute_drift(inv, devices):
    """unplaced: present:true SDR devices with no node; stale: SDR nodes pointing
    at an absent/present:false device. Datalink-only 'devices' (weather, adsb are
    still SDRs) count; non-SDR domains (weather) are excluded from 'unplaced'.

    present:false only means "platform provisioners keep off". Two optional
    devices.json keys explain a placed-but-not-present device, so it is not
    drift: `managed_by` (in service under another orchestrator, e.g. sdr-fleet)
    and `paused` (a reason string — hardware still installed, service off)."""
    placed = {
        n.get("ref_id")
        for n in inv.get("nodes", [])
        if n.get("kind") == "sdr" and not n.get("staged")
    }
    unplaced = []
    for key, dev in devices.items():
        if not dev.get("present"):
            continue
        if dev.get("domain") == "weather":  # Davis is not an SDR chain
            continue
        if key not in placed:
            unplaced.append(key)
    stale = []
    for key in placed:
        dev = devices.get(key)
        if dev is None:
            stale.append(key)
        elif not (dev.get("present") or dev.get("managed_by") or dev.get("paused")):
            stale.append(key)
    return {"unplaced": sorted(unplaced), "stale": sorted(stale)}


# --------------------------------------------------------------------------- #
# USB + power topology                                                         #
# --------------------------------------------------------------------------- #
def _comp_for(inv, node):
    """Resolve a node to its library component dict (or the devices.json record
    for SDRs); {} if unresolved."""
    if not node:
        return {}
    if node.get("kind") == "sdr":
        return load_devices().get(node.get("ref_id"), {}) or {}
    lib = inv.get(LIBRARY_FOR_KIND.get(node.get("kind"), ""), [])
    return next((c for c in lib if c.get("id") == node.get("ref_id")), {}) or {}


def edge_layer(e, a=None, b=None):
    """Which schematic layer an edge belongs to. Explicit `link` wins; otherwise
    infer from the endpoint kinds (poe→power, sdr/hub→host/hub→usb, else rf)."""
    if e.get("link") in EDGE_LAYERS:
        return e["link"]
    ak = a.get("kind") if a else None
    bk = b.get("kind") if b else None
    if "poe" in (ak, bk):
        return "power"
    if "usb-hub" in (ak, bk) or (ak == "sdr" and bk == "host"):
        return "usb"
    return "rf"


def _draw_w(comp):
    try:
        return float(comp.get("draw_w") or 0)
    except (TypeError, ValueError):
        return 0.0


def compute_power(inv):
    """Roll up each PoE source's downstream draw vs its budget. A `poe` node with
    a budget_w is a supplier; poe nodes without one (splitters/passthroughs) just
    forward. Advisory — never mutates."""
    nodes = inv.get("nodes", [])
    by_id = {n["id"]: n for n in nodes if "id" in n}
    adj = {}  # downstream over LIVE power edges: supplier -> [consumer ids]
    for e in inv.get("edges", []):
        a, b = by_id.get(e.get("from_node")), by_id.get(e.get("to_node"))
        if not a or not b or edge_layer(e, a, b) != "power":
            continue
        if e.get("staged") or a.get("staged") or b.get("staged"):
            continue
        adj.setdefault(e["from_node"], []).append(e["to_node"])

    out = []
    for n in nodes:
        if n.get("kind") != "poe" or n.get("staged"):
            continue
        comp = _comp_for(inv, n)
        if comp.get("budget_w") is None:
            continue
        seen, stack, used, count = set(), list(adj.get(n["id"], [])), 0.0, 0
        while stack:
            nid = stack.pop()
            if nid in seen:
                continue
            seen.add(nid)
            cn = by_id.get(nid)
            if cn and cn.get("kind") in POWER_CONSUMER_KINDS:
                d = _draw_w(_comp_for(inv, cn))
                if d:
                    used += d
                    count += 1
            stack.extend(adj.get(nid, []))
        budget = float(comp.get("budget_w") or 0)
        out.append({
            "id": n["id"], "name": comp.get("name", n["id"]),
            "budget_w": budget, "used_w": round(used, 1),
            "pct": round(100 * used / budget) if budget else None,
            "over": bool(budget and used > budget), "consumers": count,
        })
    return {"sources": out}


def compute_usb_load(inv):
    """Group live SDRs by the host root-bus they ultimately land on (following USB
    hops through any hubs) and flag any bus carrying more than one SDR — the
    dongle-contention signal."""
    nodes = inv.get("nodes", [])
    by_id = {n["id"]: n for n in nodes if "id" in n}
    fwd = {}  # usb hops: node -> [(next id, entered port)]
    for e in inv.get("edges", []):
        a, b = by_id.get(e.get("from_node")), by_id.get(e.get("to_node"))
        if not a or not b or edge_layer(e, a, b) != "usb":
            continue
        if e.get("staged") or a.get("staged") or b.get("staged"):
            continue
        fwd.setdefault(e["from_node"], []).append((e["to_node"], e.get("to_port")))

    def host_bus(sdr_id):
        seen, frontier = set(), [(sdr_id, None)]
        while frontier:
            nid, port = frontier.pop()
            if nid in seen:
                continue
            seen.add(nid)
            n = by_id.get(nid)
            if n and n.get("kind") == "host":
                return nid, port
            frontier.extend(fwd.get(nid, []))
        return None, None

    buses = {}
    for n in nodes:
        if n.get("kind") != "sdr" or n.get("staged"):
            continue
        host, bus = host_bus(n["id"])
        if host:
            buses.setdefault((host, bus or "?"), []).append(n.get("ref_id") or n["id"])
    out = []
    for (host, bus), sdrs in buses.items():
        hc = _comp_for(inv, by_id.get(host))
        out.append({
            "host": hc.get("name", host), "bus": bus, "sdrs": sorted(sdrs),
            "count": len(sdrs), "conflict": len(sdrs) > 1,
        })
    out.sort(key=lambda r: (not r["conflict"], r["host"], r["bus"]))
    return {"buses": out}


# --------------------------------------------------------------------------- #
# Renderer — the shared /view + docs/rf-inventory.html SVG                     #
# --------------------------------------------------------------------------- #
NODE_W, NODE_H = 156, 46


def _component(inv, node):
    """Resolve a node to (title, subline) from the library / devices map."""
    kind = node.get("kind")
    ref = node.get("ref_id", "")
    if kind == "sdr":
        dev = load_devices().get(ref, {})
        sub = " · ".join(x for x in (dev.get("domain"), dev.get("role")) if x)
        return ref, sub or "SDR"
    lib = inv.get(LIBRARY_FOR_KIND.get(kind, ""), [])
    comp = next((c for c in lib if c.get("id") == ref), None)
    if comp is None:
        return ref or "(unknown)", kind
    name = comp.get("name", ref)
    if kind == "antenna":
        sub = comp.get("band") or comp.get("type") or ""
    elif kind == "lna":
        g = comp.get("gain_db")
        sub = (f"+{g} dB" if g is not None else "") + (
            f" · {comp['powered']}" if comp.get("powered") else ""
        )
    elif kind == "filter":
        sub = comp.get("type") or ""
    elif kind == "splitter":
        sub = f"{comp.get('ways', '?')}-way · {comp.get('impedance', '')}".strip(" ·")
    elif kind == "host":
        sub = comp.get("model") or comp.get("ip") or ""
    elif kind == "usb-hub":
        bits = [f"{comp['ports']}-port" if comp.get("ports") else "hub"]
        if comp.get("powered"):
            bits.append(str(comp["powered"]))
        sub = " · ".join(bits)
    elif kind == "poe":
        bits = [comp.get("type") or "PoE"]
        if comp.get("budget_w") is not None:
            bits.append(f"{comp['budget_w']} W budget")
        sub = " · ".join(bits)
    else:
        sub = ""
    return name, sub


def _esc(s):
    return html.escape(str(s), quote=True)


def render_svg(inv):
    """WYSIWYG render using each node's editor x,y (curved wires, kind colors,
    staged = dashed/dim). Returns (svg_string, width, height)."""
    nodes = inv.get("nodes", [])
    by_id = {n["id"]: n for n in nodes if "id" in n}
    if not nodes:
        return ('<text x="20" y="30">empty inventory</text>', 400, 60)

    xs = [n.get("x", 0) for n in nodes]
    ys = [n.get("y", 0) for n in nodes]
    pad = 40
    minx, miny = min(xs) - pad, min(ys) - pad
    width = max(xs) + NODE_W + pad - minx
    height = max(ys) + NODE_H + pad - miny

    def px(v):
        return round(v - minx, 1)

    def py(v):
        return round(v - miny, 1)

    parts = []
    # ---- wires first (under nodes) ----
    for e in inv.get("edges", []):
        a, b = by_id.get(e.get("from_node")), by_id.get(e.get("to_node"))
        if not a or not b:
            continue
        x1, y1 = px(a.get("x", 0)) + NODE_W, py(a.get("y", 0)) + NODE_H / 2
        x2, y2 = px(b.get("x", 0)), py(b.get("y", 0)) + NODE_H / 2
        dx = max(40, abs(x2 - x1) * 0.5)
        layer = edge_layer(e, a, b)
        staged = e.get("staged") or a.get("staged") or b.get("staged")
        if layer == "power":
            color, sw, dash = LAYER_COLORS["power"], 2, ' stroke-dasharray="1 6" stroke-linecap="round"'
        elif layer == "usb":
            color, sw, dash = LAYER_COLORS["usb"], 1.6, ""
        else:
            color, sw, dash = KIND_COLORS.get(a.get("kind"), "#7f8c99"), 2, ""
        if staged:
            dash = ' stroke-dasharray="6 5"'
        op = ' opacity="0.5"' if staged else (' opacity="0.8"' if layer == "usb" else "")
        parts.append(
            f'<path data-layer="{layer}" d="M{x1},{y1} C{x1 + dx},{y1} {x2 - dx},{y2} {x2},{y2}" '
            f'fill="none" stroke="{color}" stroke-width="{sw}"{dash}{op}/>'
        )
        if layer == "usb":
            lbl = e.get("to_port") or e.get("connector")
        elif layer == "power":
            lbl = e.get("connector") or ""
        else:
            lbl = e.get("connector") or e.get("coax")
        if lbl:
            parts.append(
                f'<text class="wl" data-layer="{layer}" x="{round((x1 + x2) / 2, 1)}" '
                f'y="{round((y1 + y2) / 2 - 4, 1)}" text-anchor="middle">{_esc(lbl)}</text>'
            )
    # ---- nodes ----
    for n in nodes:
        x, y = px(n.get("x", 0)), py(n.get("y", 0))
        kind = n.get("kind")
        color = KIND_COLORS.get(kind, "#7f8c99")
        title, sub = _component(inv, n)
        staged = n.get("staged")
        cls = "node staged" if staged else "node"
        parts.append(f'<g class="{cls}">')
        parts.append(
            f'<rect class="box" x="{x}" y="{y}" width="{NODE_W}" height="{NODE_H}" rx="7"/>'
        )
        parts.append(
            f'<rect x="{x}" y="{y}" width="6" height="{NODE_H}" rx="2" fill="{color}"/>'
        )
        parts.append(
            f'<text class="nk" x="{x + NODE_W - 8}" y="{y + 14}" '
            f'text-anchor="end" fill="{color}">{_esc(kind.upper())}</text>'
        )
        parts.append(f'<text class="nt" x="{x + 14}" y="{y + 20}">{_esc(title)}</text>')
        parts.append(f'<text class="ns" x="{x + 14}" y="{y + 36}">{_esc(sub)}</text>')
        if staged:
            parts.append(
                f'<text class="stg" x="{x + NODE_W - 8}" y="{y + 40}" '
                f'text-anchor="end">STAGED</text>'
            )
        parts.append("</g>")

    svg = (
        f'<svg viewBox="0 0 {round(width)} {round(height)}" '
        f'xmlns="http://www.w3.org/2000/svg" role="img" '
        f'aria-label="RF chain schematic">{"".join(parts)}</svg>'
    )
    return svg, round(width), round(height)


def render_phone_html(inv, devices=None):
    """Full standalone offline page wrapping render_svg — the attic-diagram look."""
    devices = devices if devices is not None else load_devices()
    svg, w, h = render_svg(inv)
    drift = compute_drift(inv, devices)
    updated = _esc(inv.get("updated", ""))
    ver = _esc(inv.get("version", ""))
    n_ch = len([e for e in inv.get("edges", []) if not e.get("staged")])
    drift_note = ""
    if drift["unplaced"] or drift["stale"]:
        drift_note = (
            '<p class="drift">drift · '
            + (f'unplaced: {_esc(", ".join(drift["unplaced"]))}' if drift["unplaced"] else "")
            + (" · " if drift["unplaced"] and drift["stale"] else "")
            + (f'stale: {_esc(", ".join(drift["stale"]))}' if drift["stale"] else "")
            + "</p>"
        )
    legend = "".join(
        f'<span><i style="background:{c}"></i>{k}</span>' for k, c in KIND_COLORS.items()
    )
    layers_bar = (
        '<div class="layers">Layers:'
        + "".join(
            f'<label><input type="checkbox" value="{lyr}" checked> {lyr}</label>'
            for lyr in EDGE_LAYERS
        )
        + "</div>"
    )
    power = compute_power(inv).get("sources", [])
    usb = compute_usb_load(inv).get("buses", [])
    sections = ""
    if power:
        rows = "".join(
            '<div class="prow{ov}"><span>{nm}</span><span>{used} / {bud} W'
            "{pct}{warn}</span></div>".format(
                ov=" over" if s["over"] else "",
                nm=_esc(s["name"]), used=s["used_w"], bud=s["budget_w"],
                pct=f' · {s["pct"]}%' if s["pct"] is not None else "",
                warn=" ⚠ over budget" if s["over"] else "",
            )
            for s in power
        )
        sections += f'<div class="sect"><h3>PoE power budget</h3>{rows}</div>'
    if usb:
        rows = "".join(
            '<div class="brow{cf}"><span>{h} · {bus}</span><span>{sd}{warn}</span></div>'.format(
                cf=" shared" if b["conflict"] else "",
                h=_esc(b["host"]), bus=_esc(b["bus"]), sd=_esc(", ".join(b["sdrs"])),
                warn=f' ⚠ {b["count"]} on one bus' if b["conflict"] else "",
            )
            for b in usb
        )
        sections += f'<div class="sect"><h3>USB bus load</h3>{rows}</div>'
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RF Inventory — chain schematic</title>
<!-- Generated by rf_inventory.py (rf.rg2.io). Offline field reference; the live
     editable source is rf.rg2.io + terraform/registry/rf_inventory.json. -->
<style>
  :root{{--bg:#e9eef1;--surface:#f6f9fa;--panel:#ffffff;--grid:#cfd9df;--ink:#15242b;--muted:#5b6f78;
    --mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;--sans:-apple-system,"Segoe UI",system-ui,sans-serif;}}
  @media (prefers-color-scheme:dark){{:root{{--bg:#0c1215;--surface:#0f181c;--panel:#17242b;--grid:#26383f;--ink:#e0ebef;--muted:#8ba0aa;}}}}
  :root[data-theme="dark"]{{--bg:#0c1215;--surface:#0f181c;--panel:#17242b;--grid:#26383f;--ink:#e0ebef;--muted:#8ba0aa;}}
  :root[data-theme="light"]{{--bg:#e9eef1;--surface:#f6f9fa;--panel:#ffffff;--grid:#cfd9df;--ink:#15242b;--muted:#5b6f78;}}
  *{{box-sizing:border-box}}
  body{{background:var(--bg);color:var(--ink);font-family:var(--sans);margin:0;padding:24px 18px 48px;}}
  .wrap{{max-width:1200px;margin:0 auto;}}
  h1{{font-size:22px;margin:0 0 2px;letter-spacing:-.01em;}}
  .sub{{color:var(--muted);font-family:var(--mono);font-size:12.5px;margin:0 0 14px;}}
  .legend{{display:flex;flex-wrap:wrap;gap:12px 18px;margin:0 0 16px;font-family:var(--mono);font-size:12px;color:var(--muted);}}
  .legend span{{display:inline-flex;align-items:center;gap:7px;}}
  .legend i{{width:11px;height:11px;border-radius:3px;display:inline-block;}}
  figure{{margin:0;background:var(--surface);border:1px solid var(--grid);border-radius:12px;padding:10px;overflow-x:auto;}}
  svg{{display:block;width:100%;height:auto;min-width:760px;}}
  .box{{fill:var(--panel);stroke:var(--grid);stroke-width:1.5;}}
  .node.staged .box{{stroke-dasharray:4 3;opacity:.75;}}
  .nt{{fill:var(--ink);font:600 12.5px var(--mono);}}
  .ns{{fill:var(--muted);font:10.5px var(--mono);}}
  .nk{{font:600 9px var(--mono);letter-spacing:.1em;}}
  .stg{{fill:var(--muted);font:600 8.5px var(--mono);letter-spacing:.08em;}}
  .wl{{fill:var(--muted);font:9.5px var(--mono);}}
  .drift{{font-family:var(--mono);font-size:12px;color:#c2711a;margin:12px 4px 0;}}
  .layers{{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;margin:0 0 12px;
    font-family:var(--mono);font-size:12px;color:var(--muted);}}
  .layers label{{display:inline-flex;align-items:center;gap:5px;cursor:pointer;}}
  .sects{{display:flex;flex-wrap:wrap;gap:16px;margin-top:16px;}}
  .sect{{flex:1 1 320px;background:var(--surface);border:1px solid var(--grid);border-radius:10px;padding:12px 14px;}}
  .sect h3{{margin:0 0 8px;font-size:12px;letter-spacing:.04em;text-transform:uppercase;color:var(--muted);}}
  .prow,.brow{{display:flex;justify-content:space-between;gap:12px;font-family:var(--mono);
    font-size:12px;padding:3px 0;border-bottom:1px solid var(--grid);}}
  .prow:last-child,.brow:last-child{{border-bottom:none;}}
  .prow.over span:last-child,.brow.shared span:last-child{{color:#d9534f;font-weight:600;}}
  .foot{{margin-top:18px;font-family:var(--mono);font-size:11px;color:var(--muted);text-align:center;}}
</style>
</head>
<body>
<div class="wrap">
  <h1>RF Inventory — chain schematic</h1>
  <p class="sub">{n_ch} live chains · rev {ver} · updated {updated} · rf.rg2.io</p>
  <div class="legend">{legend}</div>
  {layers_bar}
  <figure>{svg}</figure>
  {drift_note}
  <div class="sects">{sections}</div>
  <p class="foot">Offline field reference — the live editable source is rf.rg2.io. Generated from terraform/registry/rf_inventory.json.</p>
</div>
<script>
(function(){{
  var boxes = document.querySelectorAll('.layers input');
  function apply(){{
    boxes.forEach(function(c){{
      document.querySelectorAll('svg [data-layer="'+c.value+'"]').forEach(function(el){{
        el.style.display = c.checked ? '' : 'none';
      }});
    }});
  }}
  boxes.forEach(function(c){{ c.addEventListener('change', apply); }});
  apply();
}})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# Git write-back                                                               #
# --------------------------------------------------------------------------- #
def _git_env():
    env = dict(os.environ)
    if os.path.exists(DEPLOY_KEY):
        env["GIT_SSH_COMMAND"] = (
            f"ssh -i {DEPLOY_KEY} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
        )
    return env


def _git(*args):
    return subprocess.run(
        ["git", "-C", REPO_DIR, *args],
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=60,
    )


def git_commit_push():
    """Add the inventory + phone page, commit, push to GIT_BRANCH. Returns (ok, msg)."""
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        return False, "no repo checkout on this host (push unconfigured)"
    rel = [
        os.path.relpath(INVENTORY_PATH, REPO_DIR),
        os.path.relpath(PHONE_HTML_PATH, REPO_DIR),
    ]
    add = _git("add", *rel)
    if add.returncode != 0:
        return False, f"git add failed: {add.stderr.strip()}"
    status = _git("status", "--porcelain", *rel)
    if not status.stdout.strip():
        return True, "nothing to commit (already up to date)"
    msg = f"docs(rf-inventory): update RF chains (rev {load_inventory().get('version')})"
    commit = _git("-c", f"user.name={GIT_AUTHOR.split(' <')[0]}", "-c",
                  f"user.email={GIT_AUTHOR.split('<')[1].rstrip('>')}",
                  "commit", "-m", msg, *rel)
    if commit.returncode != 0:
        return False, f"git commit failed: {commit.stderr.strip()}"
    if not os.path.exists(DEPLOY_KEY):
        return False, "committed locally, but no deploy key — push skipped"
    push = _git("push", "origin", f"HEAD:refs/heads/{GIT_BRANCH}")
    if push.returncode != 0:
        return False, f"committed, push failed: {push.stderr.strip()}"
    return True, f"committed + pushed to {GIT_BRANCH}"


def export_phone():
    inv = load_inventory()
    with open(PHONE_HTML_PATH, "w", encoding="utf-8") as fh:
        fh.write(render_phone_html(inv))
    return PHONE_HTML_PATH


# --------------------------------------------------------------------------- #
# HTTP                                                                         #
# --------------------------------------------------------------------------- #
# ---- access control (spec 2026-10-01-radio-authentik-access) ----------------
# NPMplus always sets X-Real-IP to the true client ($remote_addr) and, for
# off-LAN requests, forwards Authentik's X-authentik-* identity. LAN/tailnet
# (and direct calls that never touched NPM — no X-Real-IP) are fully trusted;
# off-LAN writes need ADMIN_GROUP.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "homelab-admin")
# Trusted = Servers, Default, Infrastructure, Management, Secured, the VPN VLAN,
# the three remote-user VPN pools and the tailnet (keep in step with
# registry/auth.json lan_cidrs). NOT Guest/IoT/Cameras/DMZ/phones/sonosnet.
DEFAULT_TRUSTED_CIDRS = (
    "192.168.6.0/24,192.168.85.0/24,192.168.4.0/24,192.168.15.0/24,"
    "192.168.152.0/24,192.168.20.0/24,192.168.2.0/24,192.168.3.0/24,"
    "192.168.10.0/24,100.64.0.0/10,127.0.0.0/8")
TRUSTED_NETS = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_CIDRS", DEFAULT_TRUSTED_CIDRS).split(",")
    if c.strip())


def _ip_trusted(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_NETS)


# Optional: the reverse proxies allowed to assert X-Real-IP / X-authentik-*.
# Empty (default) = honour those headers from any peer, as before. Set it to
# NPM's source address(es) and a caller that reaches this port directly can no
# longer forge an identity — it is judged by its own socket address.
TRUSTED_PROXIES = tuple(
    ipaddress.ip_network(c.strip())
    for c in os.environ.get("TRUSTED_PROXIES", "").split(",") if c.strip())
MAX_BODY = 1 << 20  # 1 MB — every legitimate write here is a small JSON doc


def _from_proxy(peer):
    if not TRUSTED_PROXIES:
        return True
    try:
        addr = ipaddress.ip_address(peer or "")
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_PROXIES)


def auth_context(headers, peer=None):
    """peer = the socket's remote address. FAIL CLOSED: with no X-Real-IP (a
    call that never touched NPM) the caller is judged by its peer address, and
    with neither it is untrusted — an absent header is never a free pass."""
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


def is_json_request(headers):
    """CSRF hardening (same rule as tg_http): a cross-site <form>/simple fetch
    can only send urlencoded/multipart/text-plain without a CORS preflight, and
    this server answers no preflight — so demand the real content type."""
    return (headers.get("Content-Type") or "").strip().lower().startswith("application/json")


class Handler(BaseHTTPRequestHandler):
    server_version = "rf-inventory/1.0"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _file(self, path, ctype):
        try:
            with open(path, "rb") as fh:
                self._send(200, fh.read(), ctype)
        except OSError:
            self._send(404, {"error": f"not found: {path}"})

    def log_message(self, *a):  # quieter journal
        pass

    def do_GET(self):
        route = self.path.split("?", 1)[0]
        if route == "/api/whoami":
            return self._send(200, auth_context(self.headers, self.client_address[0]))
        try:
            if route in ("/", "/index.html"):
                return self._file(EDITOR_HTML_PATH, "text/html; charset=utf-8")
            if route == "/view":
                return self._send(200, render_phone_html(load_inventory()),
                                  "text/html; charset=utf-8")
            if route == "/healthz":
                return self._send(200, {"ok": True})
            if route == "/api/inventory":
                return self._send(200, {"inventory": load_inventory()})
            if route == "/api/devices":
                return self._send(200, {"devices": load_devices()})
            if route == "/api/drift":
                return self._send(200, compute_drift(load_inventory(), load_devices()))
            if route == "/api/power":
                return self._send(200, compute_power(load_inventory()))
            if route == "/api/usb-load":
                return self._send(200, compute_usb_load(load_inventory()))
        except Exception as exc:  # never 500-crash the field reference
            return self._send(500, {"error": str(exc)})
        self._send(404, {"error": "not found"})

    do_HEAD = do_GET

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        if n < 0 or n > MAX_BODY:
            raise ValueError("body too large")
        return self.rfile.read(n) if n else b""

    def do_POST(self):
        if is_forbidden_write("POST", self.headers, self.client_address[0]):
            return self._send(403, {"ok": False, "error": "admin required"})
        if not is_json_request(self.headers):
            return self._send(415, {"ok": False,
                                    "error": "Content-Type must be application/json"})
        route = self.path.split("?", 1)[0]
        try:
            if route == "/api/inventory":
                inv = json.loads(self._body() or b"{}")
                err = validate_inventory(inv)
                if err:
                    return self._send(400, {"ok": False, "error": err})
                current = load_inventory().get("version", 0)
                if int(inv.get("version", current)) < current:
                    return self._send(409, {"ok": False,
                                            "error": f"version conflict (server at {current}) — reload"})
                ver = save_inventory(inv)
                return self._send(200, {"ok": True, "version": ver})
            if route == "/api/export-phone":
                path = export_phone()
                return self._send(200, {"ok": True, "path": path})
            if route == "/api/commit":
                export_phone()  # keep the committed page in lockstep with the data
                ok, msg = git_commit_push()
                return self._send(200 if ok else 500, {"ok": ok, "message": msg})
        except Exception as exc:
            return self._send(500, {"ok": False, "error": str(exc)})
        self._send(404, {"error": "not found"})


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"rf-inventory serving on :{PORT} (repo {REPO_DIR})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
