# AIS multi-service feeding via docker-shipfeeder

**Date:** 2026-07-18
**Status:** Approved (design), pending implementation

## Goal

Feed the platform's AIS decode to multiple aggregator services (MarineTraffic,
VesselFinder, AISHub, MyShipTracking, APRS.fi, ShipXplorer, ...) the same way
ADS-B fans out through the ultrafeeder stack — without touching the working
decode chain.

## Current state

- `ais.service` on scanner-compute (.83) runs AIS-catcher natively: reads the
  attic RTL v4 over rtl_tcp (`radio.srvr:1234`, `rtltcp@rtl-v4-ais-attic`),
  serves the web UI/map at `ais.rg2.io` (:8100), and community-shares to
  aiscatcher.org only (`-X`).
- `ais-watch` (timer on .83) recovers the stale-rtl_tcp-handle stall by
  bouncing the attic source via a scoped forced-command key.
- The adsb-feeder LXC (.86) runs a 4-container sdr-enthusiasts compose stack
  (ultrafeeder, piaware, fr24, acarshub). acarshub is the established pattern
  for "external decoder in, multi-service relay out."

## Architecture (chosen)

NMEA relay: the .83 AIS-catcher stays the single decoder and canonical UI; it
gains one UDP NMEA output pointed at .86. A new `shipfeeder` container (5th
service in the adsb-feeder compose) ingests the NMEA and fans out to the
aggregators.

```
attic RTL v4 (radio.srvr:1234 rtl_tcp)
        |
  .83 ais.service (AIS-catcher)
        |-- web UI/map  ais.rg2.io :8100          (unchanged)
        |-- aiscatcher.org share (-X)             (unchanged, stays here ONLY)
        |-- ais-watch watchdog                    (unchanged)
        `-- NEW: -u UDP NMEA --> 192.168.6.86:10110
                        |
              .86 shipfeeder container (ghcr.io/sdr-enthusiasts/docker-shipfeeder)
                        |
     MarineTraffic / VesselFinder / AISHub / MyShipTracking /
     APRS.fi / ShipXplorer / ShipFinder / VesselTracker / ...
```

Rationale: mirrors the ACARS pattern, zero risk to the proven decode chain,
respects the one-client-per-device rule (only .83 reads the rtl_tcp source).
Rejected alternatives: full move of AIS into a shipfeeder container on .86
(tears down a working chain, repoints ais.rg2.io, rebuilds the watchdog for
docker) and docker-on-.83 (new surface area in a hand-tuned LXC).

## Component changes

### 1. scanner-compute `ais.sh` (+ `ais.env`) — UDP relay output

- New env vars in `ais.env`: `AIS_RELAY_HOST` (default `192.168.6.86`) and
  `AIS_RELAY_PORT` (default `10110`). `ais.sh` appends
  `-u $AIS_RELAY_HOST $AIS_RELAY_PORT` when `AIS_RELAY_HOST` is non-empty;
  empty disables the relay. Defaults live in `ais.sh` (bare-`-` expansion, so
  explicit-empty disables while unset defaults on) and the relay works even on
  boxes whose live `ais.env` predates the vars.
- Both files are keep-if-absent and exist live on .83, so implementation
  updates `provision-scanner.sh.tpl` AND applies the same edit live on .83
  (same drill as the 2026-07-17 UAT fixes), then `systemctl restart
  ais.service`.
- Applies in both input modes (rtltcp and udp) — the relay is an output-side
  option.

### 2. adsb-feeder `docker-compose.yml` — shipfeeder service

- Image `ghcr.io/sdr-enthusiasts/docker-shipfeeder:latest`, container name
  `shipfeeder`, `restart: unless-stopped`, tmpfs for /run + /var/log like its
  siblings.
- Ingest: UDP NMEA listener on :10110 (published `10110:10110/udp`).
- Station identity (name, lat/lon) mapped from the existing values in
  `feeders.env` to shipfeeder's expected env names.
- Diagnostic AIS-catcher web UI on a local port `8101:80` — no NPM host;
  `ais.rg2.io` on .83 stays the canonical map.
- Every aggregator shipfeeder supports gets an env slot in `feeders.env`;
  a blank key means that feed is OFF. The stack deploys quiet and feeds come
  alive as stations are registered. Priority registrations: MarineTraffic,
  VesselFinder, AISHub.
- aiscatcher.org sharing stays on .83 only — shipfeeder's slot for it is left
  unset to avoid double-feeding.
- **Verify at implementation time** against the current docker-shipfeeder
  README: whether ShipXplorer is fed natively (env) or still needs the
  separate `sxfeeder` sidecar image. If sidecar: add it behind a compose
  profile (`COMPOSE_PROFILES` in `feeders.env`) so it only starts once an SX
  key exists.

### 3. `feeders.env` template additions

- New commented key slots for each service in the keep-if-absent heredoc in
  `provision-adsb-feeder.sh.tpl`. The live file on .86 exists, so the same
  live-edit drill applies there. Secrets never committed, as today.

## Failure behavior

- UDP is fire-and-forget: .86 down (or shipfeeder stopped) does not affect
  .83 decode, UI, or the aiscatcher.org share.
- A .83 stall is already handled by ais-watch; aggregator feeds resume
  automatically when AIS-catcher restarts (shipfeeder just sees the NMEA
  stream pause and resume).
- Feeds with bad/missing keys fail independently inside shipfeeder without
  affecting the others.

## Verification

1. shipfeeder logs show inbound NMEA at the expected message rate (compare
   with the .83 UI's msg/s).
2. `docker logs shipfeeder` shows per-feed connect/without-key-skipped status.
3. Aggregator dashboards (MarineTraffic/VesselFinder/AISHub) show the station
   online once keys are entered.
4. Confirm .83 chain untouched: `ais.rg2.io` map live, aiscatcher.org station
   still reporting, ais-watch timer active.

## Out of scope

- No registry/devices.json change (no new hardware).
- No new NPM host / TLS cert.
- No dashboard tile change (the AIS tile already reads .83).
- No move of the watchdog or web UI.
