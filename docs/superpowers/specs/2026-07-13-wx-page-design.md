# wx.rg2.io — unified weather page (design)

2026-07-13. Approved approach: new `modules/wx-page` LXC — small stdlib-Python
aggregator + static front-end, LAN-only.

## Goal

One professional, gorgeous page showing everything the weather stack captures:
the Davis SDR live feed, HA-derived helpers, weewx barometer, forecasts, NWS
alerts, self-hosted LibreWXR radar, and self-received GOES-19 imagery. Three
targets: desktop browsers, the wall-mounted Android tablet (HA home controller,
page set as default), and the reTerminal E1002 e-ink panel (served a
pre-rendered snapshot).

## Architecture & deployment

Pattern-clone of goes-archive / comics-display:

- One LXC (`wx-page`, next free `vmid_base` offset 12, IP per platform
  conventions), Debian, provisioned with `python3-pillow` + `python3-paho-mqtt`.
- `wx.py` — single stdlib-Python service under systemd (`wx-page.service`),
  listening on 127.0.0.1:8096.
- nginx on :80: `/` static web dir (push + fileset-hash trigger, wx-radar
  style), `/api/*` → wx.py, `/radar/*` → LibreWXR upstream
  (192.168.6.94:8080), `/goes/*` → 192.168.6.85:8095. Same-origin for
  everything: no CORS, no mixed content.
- NPMplus host `wx.rg2.io` → LXC :80 (manual step, ssl_forced, LAN-only).
- Secrets in `/etc/wx-page/wx.env` (HA long-lived token, MQTT creds),
  keep-if-absent across re-applies.

## Backend & data flow

`wx.py` keeps a live state cache with a received-at timestamp per field.

Inputs:

| Source | Cadence | Content |
|---|---|---|
| MQTT `sdr/davis/#` (192.168.6.39) | continuous (~2.5 s) | live temp/wind/rain/UV/solar/health/battery_ok |
| HA REST `/api/states` | 15 s | helpers (dewpoint, feels-like, rain today/total, pressure deriv/trend, cardinal), weewx barometer, davis diagnostics |
| HA REST `weather.get_forecasts` service | 15 min | pirateweather hourly (12 h), kmocapeg36 daily (7 d) |
| HA WebSocket `recorder/statistics_during_period` | 5 min | 24 h charts from 5-minute LTS; 7 d charts from hourly LTS |
| Alerts API 192.168.6.84:8090/api/alert | 60 s | active NWS alert (headline, severity, expires) |
| goes-gallery `/api/goes/latest` (192.168.6.85:8095 direct) | 5 min | latest image meta + age_sec (metadata only) |

Endpoints:

- `GET /api/now` — full JSON snapshot: live fields + ages, helpers, forecast,
  alerts, GOES/radar frame metadata, `generated_at`.
- `GET /api/live` — SSE stream of live deltas, coalesced to ≥1 s.
- `GET /api/history?span=24h|7d` — chart series (temp/dew, wind/gust, rain
  accumulation, pressure, solar/UV). Gaps preserved as nulls, never
  interpolated.
- `GET /eink.png` — 800×480 render (below), cached, re-rendered at most every
  5 min.
- `GET /healthz` — per-source freshness + overall ok flag.

Radar tiles and GOES imagery never flow through wx.py — the browser loads them
through nginx straight from the owning services; wx.py relays only their small
metadata JSONs.

## Front-end

No build step: `index.html` + `style.css` + `app.js` (+ vendored Leaflet).
Design language continues "Instrument at night" from the Lovelace build:
near-monochrome midnight glass, one condition-reactive accent hue driven by
live temperature (ice → ember), rain cyan as the only other color, amber
reserved for station-health and stale-data states, red for NWS alerts.
Tabular numerals, large hero type.

Layout (CSS grid; 3 columns desktop → 2 tablet → 1 phone):

1. **Alert ribbon** — full-width, only when an NWS alert is active.
2. **Hero** — live temperature (SSE-ticking), condition, feels-like, today's
   hi/lo (forecast), sunrise/sunset, accent glow.
3. **Wind panel** — live compass needle (the 2.5 s feed is the showpiece),
   speed, gust, cardinal.
4. **Metric tiles** — rain (rate / today / total), pressure (value, trend
   arrow, 24 h sparkline), humidity + dewpoint (comfort word), UV + solar
   (conic ring, dimmed below horizon).
5. **Map panel** — Leaflet: LibreWXR animated radar with timeline scrubber;
   GOES underlay selector (Clean IR / False Color / GeoColor) using the
   existing `/api/goes/wxlayer/{index,warp/<rel>}` endpoints, frames following
   the radar timeline (wxr.rg2.io already proves this integration).
6. **GOES card** — latest self-received image, links to the goes.rg2.io
   gallery.
7. **Forecast** — 12 h hourly strip + 7-day row.
8. **Charts** — 24 h / 7 d tabs; hand-rolled SVG line/area charts (no chart
   library): temp/dew, wind/gust, rain accumulation, pressure, solar/UV.
9. **Station footer** — pkts/min, missed %, FHSS lock, transmitter battery,
   packet age.

Modes: `?kiosk=1` hides scroll chrome and enlarges touch targets for the wall
tablet; `?blur=0` swaps backdrop blur for opaque fills (same escape hatch the
Lovelace build needed). Phone layout comes free from the grid collapse.

## E-ink render (`/eink.png`)

Pillow compositor, 800×480, designed for the Spectra 6 palette (black, white,
red, green, blue, yellow) so the comics-display dither has nothing to smear:
paper-white background, black type, red only for alerts and temperature
extremes, blue for rain figures.

Content: big current temp + condition + feels-like, hi/lo, wind, rain today,
pressure + trend arrow, humidity/dewpoint, 24 h temperature sparkline,
sunrise/sunset, updated-at stamp, alert banner (red) when active.

Integration: add `https://wx.rg2.io/eink.png` as an `image` source in the
comics-display web UI — joins the rotation with zero firmware change. If the
panel is ever dedicated to weather, repoint the firmware URL; both are
deploy-time choices, not code.

Renderer never 500s: on upstream failure it serves the last-good PNG; with no
data at all it renders the frame with em-dashes.

## Degradation & error handling

- Every poller is its own thread with timeouts; an exception logs, keeps
  last-good, and never kills the process (comics.py pattern).
- Every field carries an age; the front-end greys a value and badges its age
  once it passes staleness (300 s live fields, mirroring the HA discovery
  `expire_after`).
- `/api/now` always answers 200 — missing data is nulls-with-ages, not errors.
- The page renders with any subset of sources down (dashes in place, map hides
  layers whose index fails).
- SSE reconnects with jittered exponential backoff.

## Testing

pytest per platform house style (`modules/wx-page/tests/`):

- state cache: MQTT payload → field mapping, staleness transitions, SSE
  coalescing;
- history transform: HA statistics JSON → chart series, gaps preserved;
- forecast mapping from the `get_forecasts` response shape;
- e-ink renderer: exact 800×480, renders from an empty state, output palette ⊆
  Spectra 6 + black/white;
- API contract: `/api/now` key shape, `/healthz` semantics.

Front-end has no build step and no unit harness; verification is exercising
the live page (and `/eink.png`) after deploy.

## Out of scope (future)

- Alert polygons on the map (banner text only in v1)
- NOAA weather-radio audio embed (`/wx.mp3`)
- weewx deep-archive charts (>7 d)
- Any public exposure
- Dedicated reTerminal weather firmware
