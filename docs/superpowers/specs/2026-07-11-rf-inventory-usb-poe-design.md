# RF Inventory — USB bus/port, powered USB hubs, and PoE power topology

**Date:** 2026-07-11
**Status:** implemented → verifying
**Branch:** `feat/rf-usb-poe`
**Builds on:** `2026-07-09-rf-inventory-design.md`

## Problem

The rf-inventory app (`rf.rg2.io`, LXC 910/.92) modelled the RF *signal* graph but
stopped at "SDR plugs into host via a single `usb` port." It could not express
which USB bus a dongle lands on, the powered USB hubs dongles actually plug into,
or the PoE sources running the hosts and hubs. That USB/power layer is
operationally load-bearing here: the Meteor-vs-AIS conducted-RFI failure was a
two-dongles-on-one-USB-bus problem, fixed by isolating GOES+AIS onto a PoE hub
(bus 1) and leaving Meteor alone on bus 3.

## What was added

Same "library + node-kind + edge" model, extended:

- **Two node kinds** — `usb-hub` and `poe` — with two component libraries
  (`usb_hubs[]`, `poe_sources[]`).
- **Named USB bus ports** on hosts (`bus1`, `bus3`, …) and numbered ports on hubs
  (`p1..pN` + `uplink`). Dongles wire `usb → <bus | hub port>`; hubs wire
  `uplink → <host bus>`. This is what lets the app group dongles by the root bus
  they share.
- **Edge `link` typing** (`rf` default / `usb` / `power`) drives wire styling and
  the layer toggle. A `power` input port is available on hosts, hubs, and LNAs.
- **PoE as wired power edges** — `poe` nodes (switch / udm-port / injector /
  splitter / hat) wire to hosts/hubs/LNAs (and poe→poe for splitter chains) on the
  `power` port. Suppliers carry `budget_w`; consumers carry `draw_w`.
- **Two advisory rollups** (never mutate):
  - `compute_power` walks live `power` edges from each budgeted source, sums
    downstream `draw_w`, returns used/budget/pct/over.
  - `compute_usb_load` follows USB hops from each live SDR to its host root bus and
    flags any bus carrying >1 SDR — the dongle-contention signal.
- **Offline layer toggle** — `/view` and the committed `docs/rf-inventory.html`
  render a self-contained RF/USB/Power checkbox toggle plus a PoE-budget and
  USB-bus-load summary, so the USB/power topology is reviewable in the attic with
  no network.

## Data model — `terraform/registry/rf_inventory.json`

```
usb_hubs[]:    {id, name, model, ports:int, powered, draw_w, notes}
poe_sources[]: {id, name, type, standard, budget_w, draw_w, notes}
hosts[]/lnas[]: optional draw_w
nodes[]:  kind ∈ {…, usb-hub, poe}; host/hub nodes carry ports.in bus/port names
edges[]:  optional link ∈ {rf, usb, power}
```

## Seed = the real hardware (`lsusb -t` on each host, 2026-07-11)

- **goes.srvr** — 4-port PoE hub (Genesys 05e3:0610) on bus 1: GOES XTR (p1) + AIS
  V4 (p3) + RTL8153 LAN (p4 = PoE power feed); Meteor XTR alone on bus 3.
- **radio.srvr** — same-model PoE hub on bus 1: HF+ (p1) + Airspy-R2 (p3) + RTL8153
  LAN (p4); SDRplay dx-R2 alone on bus 3.
- **p24** — no external hub; adsb-1090 + adsb-978 share the Pi 4 internal bus 1
  (correctly flagged as a shared bus; low-bandwidth, acceptable).
- **sdr-indoor** — NWR001 on the beelink internal bus 1 (AC-powered).
- **PoE sources** — UniFi PoE (goes/Garage, attic) feeding the Pi HATs + the hubs'
  ethernet-as-power feeds; a staged attic PoE→USB splitter → discone LaNA chain.
  Wattages are best-estimates marked `verify` (live UniFi polling is out of scope).

## Files changed

- `terraform/modules/rf-inventory/rf_inventory.py` — kinds/libraries, validation,
  `_component` sublines, `edge_layer`/`compute_power`/`compute_usb_load`,
  layer-aware `render_svg`, phone-page toggle + summaries, `/api/power` +
  `/api/usb-load`.
- `terraform/modules/rf-inventory/editor.html` — palette + kind registries,
  `FIELDS`, `defaultPorts`, edge Link-type selector, layered wire styling, the
  Power/USB panel.
- `terraform/registry/rf_inventory.json` — rewired to the real USB/PoE topology.
- `terraform/modules/rf-inventory/tests/test_rf_inventory.py` — power/usb rollups,
  new-kind/link validation, layer rendering (26 tests, all green).

## Deploy & verify

- **Verified locally** end-to-end: server run against the repo tree, `/api/power`
  and `/api/usb-load` return the correct rollups, headless-chromium screenshots of
  the editor (palette, hub/poe nodes, ports, Power/USB badge) and `/view` (legend,
  layer toggle, USB/power wires, summaries).
- **To deploy** (app-code cadence): copy `rf_inventory.py` + `editor.html` to
  `/opt/rf-inventory/` on .92 and `systemctl restart rf-inventory`; refresh the
  LXC's `/opt/rf-inventory/repo` checkout so it serves the new seed. Reconcile the
  provisioner later with `terraform taint 'module.rf_inventory.null_resource.provision' && terraform apply`.

## Out of scope (v1)

- Live PoE draw polling from UniFi (documentary snapshot; hand-verified wattages).
- Auto-deriving `devices.json` from USB topology.
- Per-bus USB bandwidth math beyond the >1-SDR conflict flag.
