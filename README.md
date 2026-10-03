# platform

Acquisition + distribution tier of the SDR homelab. Start with `CLAUDE.md`
(current state + rules) and `docs/` (architecture, deployment notes,
session log, network health).

## TODO — network port fixes (attic/rack visit, ~few days)

From the 2026-06-11 audit (`docs/network_health.md`); re-run the V2 rollout
gates after these, ideally across a warm afternoon:

- [ ] **Attic:** swap the Pi's cat6 patch cable — residual thermally-correlated
      link flaps survive the EEE-off + port-auto fixes (clean cool night,
      flaps return with morning heat)
- [ ] **Attic (while there):** try a different port on the camera flex for the
      Pi — isolates switch-port vs cable if flaps persist after the swap
- [ ] **Rack — PRIORITY:** "USW Aggregation Server Rack Right" **port 1 = the
      uplink to the UDM-SE gateway**, taking active frame errors (~40 rx/5 min,
      72k lifetime). All north-south traffic crosses it — likely behind
      historical network flakiness. Reseat/replace the SFP+ DAC/transceiver
      (and re-check counters after: `tools/unifi-port-audit.sh`)
- [ ] **UniFi config:** set BASE-T autoneg-off ports to AUTO — Flex-Office p5,
      Flex Living Room p1, Flex Pool Outside p2 + p5 (the Pi's-port landmine
      class: gigabit requires autonegotiation)
- [ ] **UniFi config:** confirm the forced-100 ports are deliberate and forced
      on BOTH ends (Garage p4, Front Walk p2) — else half-duplex fallback
- [ ] **Then:** re-run gates (`docs/network_health.md`) → if green, execute the
      V2 radio re-rollout (`docs/deployment_notes.md` runbook) — it's all
      staged; the NPM repoint is one `tools/npm-proxy.py` line

## P25 talkgroup labeling (ems.rg2.io/archive/talkgroups)

Labels resolve **your override > RadioReference > MOSWIN inference > `TG n`**;
every label shows its source. Workflow:

1. **Sync** — Export tab: *Sync now* (needs `RR_USER`/`RR_PASS`/`RR_APP_KEY` in
   `/etc/scanner-compute/rr.env` on .83) or *Import CSV* (RadioReference's talkgroup
   download or a trunk-recorder `talkgroups.csv`). RR never overwrites your labels.
2. **Listen to unknowns** — Unknown tab, most-heard first: ▶ recent calls, top radio
   IDs + their inferred county, ⚠ when the RIDs disagree with the TG's county prefix.
   On the timeline, tap any talkgroup name → Filter / Only this / Edit.
3. **Label** — *Accept guess*, *Accept RR*, or *Edit*. Saves go to
   `/var/lib/p25-archive/talkgroup_overrides.csv` and the generated tags TSV within
   seconds. Live labels in scanner-api (`/api/status`, the ems.rg2.io P25 panel) need
   the scanner-api TSV hot-reload (scanner repo change); until that is deployed,
   scanner-api picks new labels up only when it restarts. Hand edits to the CSV are
   picked up on the next 30 s tick.
4. **Export** — *diff vs RR* CSV = your labels RR lacks or disagrees with, with evidence.
5. **Submit** — paste into an RR database submission / the MOSWIN forum thread, then
   *mark as submitted*. *Commit overrides to git* pushes the CSVs to branch
   `talkgroup-overrides` (merge when you like).
