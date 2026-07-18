# AIS Multi-Service Feeding (docker-shipfeeder) Implementation Plan

> **ERRATA (post-execution):** two code blocks below are superseded — the
> templates in git are canonical. (1) Tasks 3/5: the `-u` relay clause must come
> LAST, after `STATION` (LAT/LON/STATION are `-N` sub-settings; the order shown
> below crash-loops AIS-catcher) — fixed in commit 0a9348c. (2) Tasks 2/4:
> `AISCATCHER_SHAREDATA=false` is a no-op in the shipfeeder image (AIS-catcher
> shares by default); use `AISCATCHER_EXTRA_OPTIONS=-X off` — commit e76fbd6.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fan the platform's AIS decode out to multiple aggregators (MarineTraffic, VesselFinder, AISHub, ShipXplorer, ...) via a shipfeeder container on .86, fed by a UDP NMEA relay from the existing AIS-catcher on .83.

**Architecture:** The .83 `ais.service` (AIS-catcher) stays the single decoder/UI/watchdog owner and gains one `-u` UDP NMEA output → `192.168.6.86:10110`. A new `shipfeeder` service (5th container in the adsb-feeder compose) listens on that port (`AISCATCHER_UDP_INPUTS`) and feeds every aggregator whose env slot has a key; blank slot = feed off. ShipXplorer is fed natively by the image (included `sxfeeder`) — **no sidecar needed** (spec's open question, resolved from the README). Spec: `docs/superpowers/specs/2026-07-18-ais-shipfeeder-design.md`.

**Tech Stack:** Terraform (bpg/proxmox, remote-exec provisioners), docker compose v2, `ghcr.io/sdr-enthusiasts/docker-shipfeeder`, AIS-catcher.

## Global Constraints

- Branch: `feat/ais-shipfeeder` (spec already committed there). Work on codeserver; terraform runs ONLY on thebeast as `deploy` (tfvars/tfstate live there only).
- Ship the tree with `rsync -az terraform tools docs deploy@192.168.6.163:/home/deploy/platform/` — **NEVER `--delete`**.
- LXC SSH goes through thebeast: `ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@<lxc-ip> '<cmd>'"`.
- `remote-exec` inline runs WITHOUT `set -e`; provisioners must stay re-run safe; keep-if-absent files are never clobbered.
- Never commit secrets; `feeders.env` and `ais.env` live values stay on-host only.
- Never `terraform fmt -recursive`. HCL has no semicolons.
- In `*.sh.tpl`, every runtime-shell brace variable is escaped `$${VAR}`.
- After rewriting service configs: `systemctl enable` + `systemctl restart` (never `enable --now`).
- Report times in CDT.
- `$SCRATCHPAD` below = the session scratchpad directory on codeserver (any temp dir works; scripts piped over SSH are throwaway).

## Key facts (from the shipfeeder README, verified 2026-07-18)

- UDP NMEA ingest: `AISCATCHER_UDP_INPUTS=<bind>:<port>` (rendered to AIS-catcher `-x`). No `RTLSDR_DEVICE_SERIAL` → no local-dongle mode.
- Station identity: `STATION_NAME`, `FEEDER_LAT`, `FEEDER_LONG` (LONG, not LON).
- Feed slots (blank/unset = off): `MARINETRAFFIC_UDP_PORT`, `VESSELFINDER_UDP_PORT`, `AISHUB_UDP_PORT`, `MYSHIPTRACKING_UDP_PORT`, `SHIPXPLORER_SHARING_KEY` + `SHIPXPLORER_SERIAL_NUMBER`, `APRSFI_FEEDER_KEY` + `APRSFI_STATION_ID`, `SHIPFINDER_SHAREDATA`, `VESSELTRACKER_UDP_PORT`, `SHIPPINGEXPLORER_UDP_PORT`, `AISFRIENDS_UDP_PORT`, `BOATBEACON_SHAREDATA`, `HPRADAR_UDP_PORT`, `RADARVIRTUEL_FEEDER_KEY` + `RADARVIRTUEL_STATION_ID`, `SDRMAP_STATION_ID` + `SDRMAP_PASSWORD`, `AIRFRAMES_STATION_ID`, `AISCATCHER_SHAREDATA` + `AISCATCHER_FEEDER_KEY`.
- For MarineTraffic/VesselFinder/AISHub/MyShipTracking-style feeds, the service-assigned **port number IS the station credential**.
- Web UI on container port 80; `DISABLE_WEBSITE=true` to disable (we keep it, mapped to :8101).
- `module.adsb_feeder.null_resource.provision` triggers on `compose_hash` + `provision_hash` → a targeted `terraform apply` re-provisions without taint. The provisioner re-copies the compose file and runs `docker compose pull` + `up -d`.

---

### Task 1: shipfeeder service in the adsb-feeder compose

**Files:**
- Modify: `terraform/modules/adsb-feeder/docker-compose.yml` (append after `acarshub`, update header comment)

**Interfaces:**
- Consumes: `/etc/adsb-feeder/feeders.env` (Task 2 adds the slots; live values in Task 4).
- Produces: UDP listener `.86:10110` (Task 5's relay target), diagnostic UI `http://192.168.6.86:8101/`.

- [ ] **Step 1: Update the file header comment** — extend the stack description (line 1-16 block) with one entry:

```yaml
#   shipfeeder  : AIS multi-service fan-out (AIS-catcher inside). Ingests the
#                 UDP NMEA relay from scanner-compute's (.83) ais.service and
#                 feeds MarineTraffic/VesselFinder/AISHub/ShipXplorer/... —
#                 blank env slot = feed off. ais.rg2.io (.83) stays the
#                 canonical UI; :8101 here is diagnostics only.
```

- [ ] **Step 2: Append the service** at the end of `docker-compose.yml`:

```yaml
  shipfeeder:
    image: ghcr.io/sdr-enthusiasts/docker-shipfeeder:latest
    container_name: shipfeeder
    hostname: shipfeeder
    restart: unless-stopped
    env_file: /etc/adsb-feeder/feeders.env   # STATION_NAME, FEEDER_LAT/LONG, per-service feed slots
    ports:
      - 8101:80          # AIS-catcher diagnostic web UI (no NPM host; ais.rg2.io on .83 is canonical)
      - 10110:10110/udp  # NMEA in — ais.service on scanner-compute (.83) -u relay
    environment:
      - TZ=America/Chicago
      # Listen-only ingest: the .83 AIS-catcher owns the rtl_tcp source (one
      # client per device); no RTLSDR_DEVICE_SERIAL here => no local dongle.
      - AISCATCHER_UDP_INPUTS=0.0.0.0:10110
    tmpfs:
      - /run:exec,size=64M
      - /var/log
```

No `depends_on: ultrafeeder` — the AIS path is independent of the ADS-B chain. No volume: the web UI here is diagnostics-only; plot history resetting on restart is fine.

- [ ] **Step 3: Validate + commit**

```bash
cd /home/rgardner/projects/platform/terraform && terraform validate
docker compose -f modules/adsb-feeder/docker-compose.yml config -q 2>/dev/null || echo "no local docker — YAML eyeball only"
git add modules/adsb-feeder/docker-compose.yml
git commit -m "adsb-feeder: shipfeeder container — AIS multi-service fan-out (UDP NMEA in :10110)"
```

Expected: `Success! The configuration is valid.` (codeserver has no docker; the compose syntax check runs for real on .86 in Task 4).

---

### Task 2: feed slots in the feeders.env template

**Files:**
- Modify: `terraform/modules/adsb-feeder/provision-adsb-feeder.sh.tpl` (the keep-if-absent `feeders.env` heredoc, before the closing `EOF` at ~line 93)

**Interfaces:**
- Produces: the env-var names Task 4's live edit appends on .86 — copy this block verbatim there.

- [ ] **Step 1: Append the shipfeeder block** inside the heredoc (after the FR24 section, before `EOF`). The heredoc is `<<EOF` (unquoted) rendered by `templatefile()`, but this block has no `$` at all, so no escaping is needed:

```bash
#
# --- shipfeeder (AIS multi-service fan-out) — blank slot = that feed is OFF.
# For the *_UDP_PORT services the service-assigned port number IS the station
# credential (register the station on each site to get it). Priority: the big
# three (MarineTraffic / VesselFinder / AISHub). aiscatcher.org sharing stays
# on scanner-compute (.83) — leave AISCATCHER_SHAREDATA false (no double-feed).
STATION_NAME=RG-KCGI-AIS
FEEDER_LAT=__LAT__
FEEDER_LONG=__LON__
AISCATCHER_SHAREDATA=false
MARINETRAFFIC_UDP_PORT=
VESSELFINDER_UDP_PORT=
AISHUB_UDP_PORT=
MYSHIPTRACKING_UDP_PORT=
SHIPXPLORER_SHARING_KEY=
SHIPXPLORER_SERIAL_NUMBER=
APRSFI_FEEDER_KEY=
APRSFI_STATION_ID=
SHIPFINDER_SHAREDATA=
VESSELTRACKER_UDP_PORT=
SHIPPINGEXPLORER_UDP_PORT=
AISFRIENDS_UDP_PORT=
BOATBEACON_SHAREDATA=
HPRADAR_UDP_PORT=
RADARVIRTUEL_FEEDER_KEY=
RADARVIRTUEL_STATION_ID=
SDRMAP_STATION_ID=
SDRMAP_PASSWORD=
AIRFRAMES_STATION_ID=
```

- [ ] **Step 2: Validate + commit**

```bash
cd /home/rgardner/projects/platform/terraform && terraform validate
git add modules/adsb-feeder/provision-adsb-feeder.sh.tpl
git commit -m "adsb-feeder: shipfeeder feed slots in the feeders.env template"
```

Expected: `Success! The configuration is valid.`

---

### Task 3: UDP NMEA relay in the scanner-compute AIS templates

**Files:**
- Modify: `terraform/modules/scanner-compute/provision-scanner.sh.tpl` (the `ais.env` heredoc ~line 434-455 and the `ais.sh` heredoc ~line 462-476)

**Interfaces:**
- Produces: `-u` UDP NMEA output to `AIS_RELAY_HOST:AIS_RELAY_PORT` (default `192.168.6.86:10110` — Task 1's listener). Defaults live in `ais.sh` so boxes whose live `ais.env` predates the vars still relay.

- [ ] **Step 1: Add the relay vars to the `ais.env` heredoc** (quoted heredoc `<<'E'` — no escaping needed), after `AIS_COMMUNITY_SHARE=on`:

```bash
# UDP NMEA relay to the shipfeeder container on the adsb-feeder LXC (multi-
# service fan-out, see modules/adsb-feeder). Set AIS_RELAY_HOST empty to
# disable. Defaults (unset) = relay ON to 192.168.6.86:10110.
AIS_RELAY_HOST=192.168.6.86
AIS_RELAY_PORT=10110
```

- [ ] **Step 2: Add the `-u` output to the `ais.sh` heredoc.** The heredoc is `<<'E'` (quoted) so the shell code is literal — but the whole file is a `.tpl`, so every runtime `${...}` must be written `$${...}`. Replace the current exec block:

```bash
exec AIS-catcher "$${IN[@]}" \
  -X "$${AIS_COMMUNITY_SHARE:-off}" -N "$AIS_WEB_PORT" \
  $${AIS_LAT:+LAT $AIS_LAT} $${AIS_LON:+LON $AIS_LON} \
  STATION "$${AIS_STATION_NAME:-Cape Girardeau}"
```

with:

```bash
# Relay decoded NMEA to shipfeeder on the adsb-feeder LXC (fire-and-forget
# UDP; .86 down never affects local decode). `-` default (not `:-`) so an
# explicitly EMPTY AIS_RELAY_HOST disables the relay, while a live ais.env
# that predates the var still relays.
RELAY_HOST="$${AIS_RELAY_HOST-192.168.6.86}"
exec AIS-catcher "$${IN[@]}" \
  -X "$${AIS_COMMUNITY_SHARE:-off}" -N "$AIS_WEB_PORT" \
  $${RELAY_HOST:+-u "$RELAY_HOST" "$${AIS_RELAY_PORT:-10110}"} \
  $${AIS_LAT:+LAT $AIS_LAT} $${AIS_LON:+LON $AIS_LON} \
  STATION "$${AIS_STATION_NAME:-Cape Girardeau}"
```

- [ ] **Step 3: Validate + commit**

```bash
cd /home/rgardner/projects/platform/terraform && terraform validate
git add modules/scanner-compute/provision-scanner.sh.tpl
git commit -m "scanner-compute: ais.service UDP NMEA relay to shipfeeder (.86:10110)"
```

Expected: `Success! The configuration is valid.` Note: this bumps the scanner `provision_hash`, so the NEXT full apply re-runs the (re-run-safe) scanner provisioner — expected, and it will NOT rewrite the live keep-if-absent `ais.env`/`ais.sh` (that's Task 5's live edit).

---

### Task 4: Deploy shipfeeder to .86 (terraform) + live feeders.env slots

**Files:**
- No repo edits. Remote: thebeast terraform apply; live append to `/etc/adsb-feeder/feeders.env` on .86.

**Interfaces:**
- Consumes: Tasks 1+2 (compose service, template slots).
- Produces: running `shipfeeder` container listening UDP :10110 — Task 5's relay target.

- [ ] **Step 1: Ship the tree to thebeast**

```bash
cd /home/rgardner/projects/platform && rsync -az terraform tools docs deploy@192.168.6.163:/home/deploy/platform/
```

- [ ] **Step 2: Targeted plan, then apply** (compose_hash trigger replaces only the provision resource; NO taint needed):

```bash
ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform plan -target=module.adsb_feeder.null_resource.provision'
```

Expected: `1 to add, 0 to change, 1 to destroy` — ONLY `module.adsb_feeder.null_resource.provision` (replaced by trigger change). If anything else shows, STOP and investigate. Then:

```bash
ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform apply -auto-approve -target=module.adsb_feeder.null_resource.provision'
```

Expected: provisioner output ends `==> adsb-feeder done.`; the existing containers keep running (`feeders.env present — keeping operator secrets`).

- [ ] **Step 3: Append the live feed slots on .86.** The live `feeders.env` is keep-if-absent, so the template block never reaches it — append it by hand. **Do NOT source (`.`) the live feeders.env** — it's docker env_file format and `ULTRAFEEDER_CONFIG` contains semicolons that bash would execute; `grep` the lat/lon out instead. Write a script locally and pipe it through both SSH hops (no escaping games):

Write `/tmp/claude-1000/-home-rgardner-projects-platform/1df483c7-2a60-4787-b239-15f07828cf59/scratchpad/append-slots.sh` on codeserver:

```bash
#!/usr/bin/env bash
set -euo pipefail
F=/etc/adsb-feeder/feeders.env
grep -q '^FEEDER_LAT=' "$F" && { echo ALREADY-PRESENT; exit 0; }
LAT=$(grep -oP '^READSB_LAT=\K.*' "$F")
LON=$(grep -oP '^READSB_LON=\K.*' "$F")
cat >> "$F" <<E
#
# --- shipfeeder (AIS multi-service fan-out) — blank slot = that feed is OFF.
# *_UDP_PORT: the service-assigned port number IS the station credential.
# aiscatcher.org sharing stays on .83 — AISCATCHER_SHAREDATA stays false.
STATION_NAME=RG-KCGI-AIS
FEEDER_LAT=$LAT
FEEDER_LONG=$LON
AISCATCHER_SHAREDATA=false
MARINETRAFFIC_UDP_PORT=
VESSELFINDER_UDP_PORT=
AISHUB_UDP_PORT=
MYSHIPTRACKING_UDP_PORT=
SHIPXPLORER_SHARING_KEY=
SHIPXPLORER_SERIAL_NUMBER=
APRSFI_FEEDER_KEY=
APRSFI_STATION_ID=
SHIPFINDER_SHAREDATA=
VESSELTRACKER_UDP_PORT=
SHIPPINGEXPLORER_UDP_PORT=
AISFRIENDS_UDP_PORT=
BOATBEACON_SHAREDATA=
HPRADAR_UDP_PORT=
RADARVIRTUEL_FEEDER_KEY=
RADARVIRTUEL_STATION_ID=
SDRMAP_STATION_ID=
SDRMAP_PASSWORD=
AIRFRAMES_STATION_ID=
E
echo APPENDED
```

Run it:

```bash
cat "$SCRATCHPAD/append-slots.sh" | ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.86 'bash -s'"
```

Expected: `APPENDED` (or `ALREADY-PRESENT` on re-run). Verify the lat/lon are real numbers: `grep -A2 '^STATION_NAME' /etc/adsb-feeder/feeders.env` (via the same two-hop ssh).

- [ ] **Step 4: Recreate shipfeeder with the new env**

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.86 'cd /opt/adsb-feeder && docker compose up -d --force-recreate shipfeeder && sleep 8 && docker inspect -f \"{{.State.Status}}\" shipfeeder'"
```

Expected: `running`.

- [ ] **Step 5: Verify listener + UI + quiet feeds**

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.86 '
  docker logs shipfeeder 2>&1 | tail -40
  curl -s -o /dev/null -w \"web UI: %{http_code}\n\" http://localhost:8101/'"
```

Expected: logs show AIS-catcher started with a UDP input on 0.0.0.0:10110, NO enabled upstream feeds (all slots blank), no crash-loop; `web UI: 200`. No NMEA yet — the .83 relay doesn't exist until Task 5.

---

### Task 5: Enable the .83 relay (live edit, matching Task 3's template)

**Files:**
- No repo edits. Remote: live `/etc/scanner-compute/ais.env` + `/opt/scanner-compute/ais.sh` on .83 (both keep-if-absent → template changes never reach them; this is the sanctioned live-edit drill, same as the 2026-07-17 UAT fixes).

**Interfaces:**
- Consumes: Task 4's listener on `.86:10110`.
- Produces: live UDP NMEA into shipfeeder.

- [ ] **Step 1: Check for live drift, then append the relay vars to the live ais.env.** First eyeball the live files (drift from the template is expected in this repo — preserve any live-only changes rather than blind-overwriting):

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 'cat /opt/scanner-compute/ais.sh; echo ---; cat /etc/scanner-compute/ais.env'"
```

Confirm `ais.sh` matches the pre-change template (Task 3 Step 2 "replace" text with `$$`→`$`). Then write `$SCRATCHPAD/patch-83-ais.sh` on codeserver:

```bash
#!/usr/bin/env bash
set -euo pipefail
grep -q '^AIS_RELAY_HOST=' /etc/scanner-compute/ais.env && echo ENV-ALREADY-PRESENT || cat >> /etc/scanner-compute/ais.env <<'E'
# UDP NMEA relay to the shipfeeder container on the adsb-feeder LXC (multi-
# service fan-out, see modules/adsb-feeder). Set AIS_RELAY_HOST empty to
# disable. Defaults (unset) = relay ON to 192.168.6.86:10110.
AIS_RELAY_HOST=192.168.6.86
AIS_RELAY_PORT=10110
E
echo ENV-DONE
```

Run: `cat "$SCRATCHPAD/patch-83-ais.sh" | ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 'bash -s'"` — expected `ENV-DONE`.

- [ ] **Step 2: Replace the live ais.sh with the new rendered content.** Write `$SCRATCHPAD/ais.sh` on codeserver — this is the RENDERED form of Task 3's template (single `$`), byte-for-byte:

```bash
#!/usr/bin/env bash
set -euo pipefail
. /etc/scanner-compute/ais.env
if [ "${AIS_INPUT_MODE:-rtltcp}" = udp ]; then
  # Decode happens upstream (AIS-catcher on the receiver Pi); ingest its NMEA.
  IN=(-x "${AIS_UDP_BIND:-0.0.0.0}" "${AIS_UDP_PORT:-10110}")
else
  IN=(-t "$AIS_SOURCE_HOST" "$AIS_SOURCE_PORT" -s "$AIS_SOURCE_RATE")
fi
# Relay decoded NMEA to shipfeeder on the adsb-feeder LXC (fire-and-forget
# UDP; .86 down never affects local decode). `-` default (not `:-`) so an
# explicitly EMPTY AIS_RELAY_HOST disables the relay, while a live ais.env
# that predates the var still relays.
RELAY_HOST="${AIS_RELAY_HOST-192.168.6.86}"
exec AIS-catcher "${IN[@]}" \
  -X "${AIS_COMMUNITY_SHARE:-off}" -N "$AIS_WEB_PORT" \
  ${RELAY_HOST:+-u "$RELAY_HOST" "${AIS_RELAY_PORT:-10110}"} \
  ${AIS_LAT:+LAT $AIS_LAT} ${AIS_LON:+LON $AIS_LON} \
  STATION "${AIS_STATION_NAME:-Cape Girardeau}"
```

Ship + verify it:

```bash
cat "$SCRATCHPAD/ais.sh" | ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 'cat > /opt/scanner-compute/ais.sh && chmod +x /opt/scanner-compute/ais.sh && bash -n /opt/scanner-compute/ais.sh && echo SYNTAX-OK'"
```

Expected: `SYNTAX-OK`. (NB the IMPORTANT `if`/`else` in the middle — the live file has both branches; keep them.)

- [ ] **Step 3: Restart + verify local decode unharmed**

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 '
  systemctl restart ais.service && sleep 10 && systemctl is-active ais.service
  ps -o args= -C AIS-catcher | tr \" \" \"\n\" | grep -A2 \"^-u$\"'"
```

Expected: `active`, and the `-u` / `192.168.6.86` / `10110` args present on the running process.

---

### Task 6: End-to-end verification + docs + PR

**Files:**
- Modify: `docs/session_notes.md` (new dated entry at top)
- Memory: update `~/.claude/projects/-home-rgardner-projects-platform/memory/indoor-sdr-datalink-stack.md` (AIS section) or add a pointer memory

- [ ] **Step 1: Confirm NMEA is flowing into shipfeeder**

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.86 'docker logs --since 5m shipfeeder 2>&1 | tail -30'"
```

Expected: AIS-catcher periodic stats showing a nonzero received-message rate (compare magnitude with the .83 UI at `ais.rg2.io` — station stats there). If 0 msgs: check `ss -ulpn | grep 10110` on .86 and re-check the `-u` args on .83.

- [ ] **Step 2: Confirm the .83 chain is untouched**

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://ais.rg2.io/          # expect 200
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 'systemctl is-active ais.service ais-watch.timer'"   # expect active, active
```

Also eyeball aiscatcher.org — the station should still be reporting (share stayed on .83).

- [ ] **Step 3: Docs + memory**

Add a dated entry to `docs/session_notes.md` (top): shipfeeder live on .86 (:8101 diag UI, UDP :10110 in), .83 relay via `AIS_RELAY_HOST/PORT` (live-edited + template), feed slots blank pending station registrations (priority: MarineTraffic/VesselFinder/AISHub — register on each site, fill the slot in `/etc/adsb-feeder/feeders.env`, then `docker compose up -d --force-recreate shipfeeder`). Update the `indoor-sdr-datalink-stack` memory's AIS line with the relay + where the slots live.

- [ ] **Step 4: Commit + PR**

```bash
cd /home/rgardner/projects/platform
git add docs/session_notes.md docs/superpowers/plans/2026-07-18-ais-shipfeeder.md
git commit -m "docs: shipfeeder AIS fan-out live — session notes + plan"
git push -u origin feat/ais-shipfeeder
gh pr create --title "AIS multi-service feeding via docker-shipfeeder (NMEA relay .83 -> .86)" \
  --body "$(cat <<'EOF'
## Summary
- New `shipfeeder` container (5th service in the adsb-feeder compose on .86): ingests UDP NMEA on :10110, fans out to MarineTraffic/VesselFinder/AISHub/ShipXplorer/... — blank env slot = feed off. Diagnostic UI on :8101 (no NPM host; ais.rg2.io stays canonical).
- `.83 ais.service` gains an env-tunable `-u` UDP NMEA relay to .86:10110 (`AIS_RELAY_HOST`/`AIS_RELAY_PORT`; empty host disables). Decode/UI/watchdog/aiscatcher.org share untouched.
- feeders.env + ais.env/ais.sh are keep-if-absent: templates updated here AND the live files edited on-host (expected live-vs-git drift pattern).

## Operator follow-up
Register stations (priority MarineTraffic/VesselFinder/AISHub), fill the slot in `/etc/adsb-feeder/feeders.env` on .86, then `cd /opt/adsb-feeder && docker compose up -d --force-recreate shipfeeder`.

Spec: docs/superpowers/specs/2026-07-18-ais-shipfeeder-design.md

🤖 Generated with [Claude Code](https://claude.com/claude-code)

https://claude.ai/code/session_019FPhUQEH6YSMEgExZ2eHmB
EOF
)"
```
