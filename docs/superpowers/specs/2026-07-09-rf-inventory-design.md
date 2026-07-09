# RF Inventory — a living RF-chain registry

**Date:** 2026-07-09
**Status:** approved (design) → implementation
**Branch:** `feat/rf-inventory`

## Problem

`terraform/registry/devices.json` documents every SDR as a flat per-device record
(`feed`, `filter`, `host`, `domain`, `endpoint`). It is the Terraform provisioning
contract and works well for that. But it **cannot express the physical RF graph**:
one antenna feeding two SDRs through a splitter, an LNA or filter as a shared
component, or a multicoupler fanning out to N receivers. There is no single place
that shows the whole collection of antennas, LNAs, splitters, and SDRs across all
acquisition hosts (goes.srvr, p24.srvr, radio.srvr, beelink/sdr-indoor,
weather2.srvr), and no way to edit it live and keep the repo current.

## Goal

A living, editable registry of the physical RF layer — antennas, LNAs, filters,
splitters, SDRs, and acquisition hosts, plus the wires between them — with two
surfaces:

1. **A Node-RED-style editor** (desktop): a node/wire canvas to author the RF
   graph. Palette of component kinds; drag to place; drag port→port to wire;
   click a node to edit its properties. Node positions persist.
2. **A static phone page** (field): a clean, offline, read-only SVG schematic
   grouped by host/antenna — same aesthetic as `docs/attic-rf-wiring.html`. Used
   in the attic while wiring, with no network.

## Architecture

New Terraform LXC module `modules/rf-inventory`, **vmid_base+10 (910) / 192.168.6.92**,
behind NPM at **`rf.rg2.io`** (+ per-domain cert). A stdlib-Python `http.server`
(`rf_inventory.py`), same pattern as `modules/dashboard`. No SDR drivers — a pure
documentation app. No `depends_on` other modules.

### Routes / API

| Route | Method | Purpose |
|-------|--------|---------|
| `/` | GET | The Node-RED-style editor (single page, vanilla JS) |
| `/view` | GET | Read-only phone schematic (auto-layout SVG), same aesthetic as attic diagram |
| `/api/inventory` | GET/POST | Read / write `rf_inventory.json` on disk (last-write-wins + `version`) |
| `/api/devices` | GET | Read `devices.json` (from the on-box repo checkout) for drift + the SDR dropdown |
| `/api/drift` | GET | Computed drift: present:true devices not on the canvas; canvas SDRs → absent devices |
| `/api/commit` | POST | `git add rf_inventory.json docs/rf-inventory.html && commit && push` to branch `rf-inventory` |
| `/api/export-phone` | POST | Render the static phone page to `docs/rf-inventory.html` (then commit picks it up) |

### Data model — `terraform/registry/rf_inventory.json` (NEW)

```
version:    int (bumped each save; optimistic concurrency)
hosts[]:    {id, name, host, ip, model, role, usb_budget, notes}
antennas[]: {id, name, type, band, location, notes}
lnas[]:     {id, name, gain_db, powered, notes}
filters[]:  {id, name, type, notes}          # bandpass / band-stop / balun
splitters[]:{id, name, ways, loss_db, impedance, connector, notes}
nodes[]:    {id, kind, ref_id, x, y}         # canvas placement
            #   kind ∈ {host, antenna, lna, filter, splitter, sdr}
            #   ref_id → a component id above; for kind=sdr, ref_id is a
            #            device KEY in devices.json
edges[]:    {id, from_node, from_port, to_node, to_port, coax, connector, notes}
```

Components are **reusable library entries**; **nodes** are placements referencing
them. That is how one antenna (5120) wires through a splitter to two SDRs — the
thing `devices.json` cannot represent. SDR nodes reference device keys so the two
files stay linked.

### Relationship to `devices.json` (UNCHANGED)

`devices.json` remains the Terraform contract; **it is not modified**. SDR nodes
reference its keys. The app computes **drift** both ways:

- present:true devices with no SDR node → *unplaced* (needs wiring on the canvas)
- SDR node referencing an absent / present:false device → *stale*

Drift is advisory (a panel in the editor + a footnote on the phone page), never
auto-mutating either file.

### Git write-back

- `/api/commit` commits `rf_inventory.json` + the exported `docs/rf-inventory.html`
  and pushes to a **dedicated branch `rf-inventory`, never `main`**. `main` is
  updated by a normal PR/merge. This keeps the protected-branch flow and prevents
  an LXC force-touching main.
- Push needs a **GitHub deploy key with write access**. The private key is placed
  by the user at a keep-if-absent path (`/etc/rf-inventory/deploy_key`, like
  `feeders.env`/`ais.env`) — **never** in the repo or Terraform. The provisioner
  configures the `git@github.com:...` remote + `core.sshCommand`; if the key is
  absent, commit/push degrade gracefully (save-to-disk still works; the UI shows
  "push unconfigured").
- The LXC holds a checkout at `/opt/rf-inventory/repo` (clone-if-absent on the
  deploy remote). `rf_inventory.json` and `docs/rf-inventory.html` are read/written
  there.

### Phone page = offline static export

`/api/export-phone` renders the read-only schematic to a self-contained
`docs/rf-inventory.html` (inline CSS/SVG, no network) using the SAME renderer as
`/view`. Committed to the repo so it opens offline in the attic and is diff-able.

## Seed data

`rf_inventory.json` ships **pre-populated** from `devices.json` + `CLAUDE.md` +
memories so first load shows the whole current collection, not an empty canvas:

- **Hosts:** goes.srvr (Pi 5), p24.srvr (Pi 4), radio.srvr (attic Pi 5),
  sdr-indoor/beelink (LXC 908), weather2.srvr (Pi Zero 2 W).
- **Antennas:** Shakespeare 5120, discone, HF+ YouLoop, Meteor V-dipole, GOES
  dish, 1090 vertical, 978 vertical, NWR 162.5 whip, AIS 162 whip, AM loop,
  AM long-wire.
- **LNAs:** Sawbird GOES, Sawbird+ NOAA, Nooelec LaNA, external Meteor LNA.
- **Filters:** FM bandpass, Flamingo FM band-stop, 9:1 balun.
- **Splitters:** ZFSC-2-1B+ (2-way), 4-way F-split. *(staged, present:false)*
- **SDRs (nodes → device keys):** dx-r2, hf-plus, airspy-r2, nooelec-wx (Meteor),
  nooelec-nwr, rtl-v4-ais-goes, goes, adsb-1090, adsb-978.
- **Chains (edges):** the live wiring today, plus the **attic build-out** drawn as
  a staged branch (5120 → ZFSC 2-way → {FM bandpass → dx-R2, → V4/AIS}; discone →
  band-stop → LaNA → 4-way → Airspy R2 + 3 dormant), matching
  `docs/attic-rf-wiring.html`.

## Testing

Python `unittest` under `modules/rf-inventory/tests/`:
- renderer produces valid SVG for the seed inventory (balanced tags, one chain per
  connected component)
- drift calculation (unplaced + stale) against a mocked `devices.json`
- save round-trips + bumps `version`; malformed POST is rejected

`terraform validate` on thebeast after rsync.

## Out of scope (v1)

- Live device up/down status (documentary only; the dashboard already does live).
- Click-to-connect on the rendered schematic (natural v2 once forms/canvas exist).
- Auto-generating `devices.json` from the inventory (kept as a separate contract).
