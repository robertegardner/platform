# platform

The acquisition + distribution tier of the SDR homelab. The Pi acquires raw
samples and serves them on the network; the rack does all DSP and serves all
streams. Authoritative design lives in `docs/` — read
`docs/PLATFORM_V2_ARCHITECTURE.md` and `docs/deployment_notes.md` before changing
anything (`docs/session_notes.md` is the quick "where were we" log). Since
2026-12-21 this is the ONE repo: the radio and scanner compute apps live here
(`terraform/modules/{radio-compute,scanner-compute}/app/`) beside the device
registry, the source/mount contracts, and the Terraform that stands the whole
thing up. The old `radio` and `scanner` repos are ARCHIVED - older notes below
that say "radio repo" / "scanner repo" are history.

## Current state (2026-11-17: Meteor DECOMMISSIONED; AIS paused / not running; P25 live talkgroup filter LIVE; full V2 platform otherwise LIVE)

- **2026-12-21: single-stack consolidation + security review ROLLED OUT to every host**
  (PRs #98, #100, #102, #103, #106, #107; `docs/session_notes.md` 2026-12-21). What changed
  for anyone working here:
  - **App code deploys from this repo:** `make deploy-radio` (.84 `/opt/sdr-tuner`) and
    `make deploy-scanner` (.83 `scanner_api.py` + `transcribe.py`). No checkout on the LXCs,
    no `deploy.sh`.
  - **sdr-tuner runs under Gunicorn** (1 worker, 4 threads) on .84.
  - **Write guards fail closed on a proxy trust list.** NPMplus is an HA pair - backends see
    **192.168.40.47 / .48**, never the .49 VIP - so `TRUSTED_PROXIES` in each write app's env
    file names both nodes (and .84 for the `/api/scanner` gateway). A new write app or a
    third NPM node needs the list updated, or LAN writes get refused.
  - **Writes must be JSON** (`Content-Type: application/json`, else 415) - the CSRF gate.
  - **Services run as their own users** (dashboard, goes, rfinv, comics; webcam fetch as
    www-data) and the acquisition hosts carry an nftables `sdr_guard` (source ports open to
    the Server VLAN + tailnet only); adsb-feeder has the same on its ingest ports.
  - **.83 and .85 are 4 GB.**
  - **Icecast burst:** voice mounts 8 KB, FM mounts 64 KB (since 2026-12-22) - see Known gotchas.
  - **2026-12-22 follow-ups** (`docs/session_notes.md` 2026-12-22): `/fm-duck.mp3` is 48 kHz
    stereo 192k (PR #104; classifier windows are scaled to the frame rate - never hard-code
    frame counts there); `radio-auth.py` runs again (PR #109); #101
    (`/api/fm-mode`) is a draft held until a UI calls it.
  - **2026-12-23:** `radio-auth.py harden` put the `X-Real-IP` strip on all 12 NPM hosts.
    The strip alone did not close the spoof: NPMplus's `http{}` trusts `X-Forwarded-For`
    from private ranges. `radio-auth.py` now also writes `set_real_ip_from 127.0.0.1;` per
    host (server-level, replaces the inherited list - `docs/npm-realip-hardening.md`); a
    managed host with a proxy in front of NPM needs that proxy's /32 instead.

- **2026-11-17: Meteor LRPT is DECOMMISSIONED (owner) — not paused; do not resume it.** Every
  Meteor / wxsat / ORBCOMM note further down is history. The registry seat `nooelec-wx` is
  `present:false` + `retired`, so the `wxsat` domain is empty and the Meteor code RETIRES
  instead of provisioning: `module.pi_wxsat.null_resource.retire["poolpi"|"radio"]` and
  `module.radio_compute.null_resource.wxsat_retire[0]` run `wxsat_retire.sh`, which only stops
  + disables `wxsat-*` units (unit files, env, `/var/lib/wxsat` and the decoded imagery in
  `.84:/var/lib/sdr-streams/wxsat` stay). **No apply re-enables Meteor** — the old "do not apply
  `pi_wxsat`" warning is gone. The SmarTee (74111838) is unplugged (on no platform host,
  2026-11-22); the antenna has been out since 2026-10-04. poolpi (.63) = T-Mobile WAN monitor +
  the NWR001 `/wx.mp3` source (`module.pi_source_poolpi` — untouched by any of this). The Meteor
  tile is off `home.rg2.io`; `radio.rg2.io/wxsat` (radio repo) still serves the image archive.
  **AIS is separate and only PAUSED** (`rtl-v4-ais-attic` `present:false` + `paused`): nothing of
  it was removed.

- **2026-10-20: home.rg2.io audio fixes (PR #59).** Tile players died ~6 s after play: the
  10 s `/api/dashboard` poll rebuilt every tile with `innerHTML`, replacing the `<audio>`
  (a media element removed from the document is PAUSED per spec). `updateCard` now carries
  the live `<audio>` across the rebuild. Second bug, NPM-side: **NPMplus proxy buffering**
  flushes ~50 KB blocks, so low-bitrate mounts (`/wx.mp3` 48k, `/ems.mp3` 32k) reached the
  browser in 5-12 s bursts → stall/catch-up. Fixed LIVE on NPM host **39** (`icecast.rg2.io`)
  advanced_config: `proxy_buffering off; proxy_request_buffering off;` (user-managed NPM,
  no repo artifact; `radio-auth.py` preserves it). **Any NPM host fronting a live stream
  needs `proxy_buffering off`.** Diagnose stalls by byte-ARRIVAL gaps (direct vs via NPM),
  never by throughput. Detail: `docs/session_notes.md` 2026-10-20.

- **2026-10-07: P25 live talkgroup filter LIVE** (spec/plan
  `docs/superpowers/{specs,plans}/2026-10-07-p25-live-talkgroup-filter*`; branches
  `feat/p25-live-tg-filter` in platform + scanner). ONE shared filter
  `/var/lib/p25-archive/live_filter.json` (`live_filter.py`: `default` play|mute + per-TG
  overrides; edited at ems.rg2.io P25 → **Filtered** → Filter drawer; off-LAN writes need
  `homelab-admin`). Browser **call-by-call** player polls `/api/archive/live` (plays each
  call as it finishes). Stream **`/ems-filtered.mp3`**: p25-recorder's **3 s** delay line
  (`P25FILT_DELAY_SEC`) decides each frame at emit time (tag lag absorbed — no leaked or
  clipped openings) → :23462/3 → `ems-filtered.service` (liquidsoap,
  `ems-filtered.liq` — always rewritten since 2026-11-20). Live `/ems.mp3` untouched (forward-first invariant tested). On-air
  A/B 10-07: 14/14 allowed-TG calls, 0/11 muted leaked, ~3-4 s behind live. **Rollback
  (durable):** `P25FILT_ENABLE=false` in `/etc/scanner-compute/p25-archive.env` + restart
  p25-recorder (`disable --now ems-filtered` alone is undone by the next apply).

- **2026-10-04: AIS + Meteor PAUSED; attic hub NIC disabled (PR #53).** The attic PoE USB hubs'
  built-in RTL8153 NIC (`0bda:8153`, unused) reset hub `3-2` with `r8152 -71` errors and stranded
  AIS001. It is now deauthorized by `/etc/udev/rules.d/60-disable-hub-nic.rules`
  (`pi-acquisition`). The hubs can't be removed: their ethernet is their power feed. AIS001 then
  failed to enumerate on hub port 3 even after a full root-power cut, so the dongle or port has
  failed → **move it to hub port 2** on the next attic trip. **Root power for the radio Pi + hubs
  = Attic Camera Flex 2.5G p8** (USW Flex Radio Attic p2 = the Pi only; its p3 = the hub link,
  PoE off).
  **PAUSED:** AIS = radio.srvr `rtltcp@rtl-v4-ais-attic` (masked; registry `present:false` +
  `paused`, so `pi-acquisition` no longer re-enables it) — resume steps are in that registry
  entry. Meteor was paused here too (poolpi `wxsat-{scheduler,rtltcp,orbcomm,downtime}`) and is
  now **decommissioned — see the 2026-11-17 bullet at the top; do not resume it**. Detail:
  `docs/session_notes.md` 2026-10-04.

- **2026-10-03: P25 talkgroup labeling LIVE at `ems.rg2.io/archive/talkgroups`** (spec/plan
  `docs/superpowers/{specs,plans}/2026-10-03-p25-talkgroup-labeling*`; merged to main —
  platform 9c6eb06, scanner 87a8e15; workflow in README). Precedence user > RadioReference >
  MOSWIN inference. `/opt/scanner-compute/moswin-tgid-tags.tsv` is now a SYMLINK to
  `/var/lib/p25-archive/tgid-tags.tsv` and is GENERATED by p25-archive (scanner-api
  hot-reloads it on the next call) — edit labels in the UI or
  `/var/lib/p25-archive/talkgroup_overrides.csv`, never the TSV. RR SOAP sync WORKS (creds in
  `/etc/scanner-compute/rr.env`, 0600 scanner): MOSWIN = RR sid **6847**, 1722 TGs, weekly
  auto-resync. 31 user labels (8 hand + 23 accepted from RR) committed via the deploy key
  (`/etc/scanner-compute/p25-deploy_key`, added to GitHub) to branch `talkgroup-overrides`
  and merged to main (`terraform/registry/talkgroup_overrides.csv`). Only unidentified heard
  TG: **4007** (not in RR — submission candidate). op25 runs `--nocrypt`; encryption comes
  from `trunk_update.encrypted`. **Fresh .83 recovery:** copy
  `terraform/registry/talkgroup_overrides.csv` → `/var/lib/p25-archive/`.

- **2026-10-02: P25 archive + timeline LIVE; P25 = discone default** (spec/plan
  `docs/superpowers/{specs,plans}/2026-10-02-p25-archive-timeline*`; platform + scanner
  + radio branches `feat/p25-archive-timeline`). `p25-recorder` taps op25's UDP audio
  (owns :23456/7 — op25 runs `-2`, one port per TDMA slot — and forwards FIRST to
  liquidsoap/audio.py, now on **:23460/1**; DB/disk problems never block forwarding) →
  per-call 16k MP3 clips tagged from scanner-api `/api/status.call`; `p25-continuous`
  segments `/ems.mp3` (start-time-named, 256 KB write bursts); `p25-archive`
  (127.0.0.1:8083) transcribes per call via gti-ai (replaces the 8 s window captions —
  `TRANSCRIBE_ALWAYS=false`; Whisper 5xx = host down → backfill later), prunes (7 d clips
  / 48 h continuous / 4 GB cap; incidents kept forever as copies) and serves
  **`ems.rg2.io/archive`** (talkgroup-lane canvas timeline, coverage strip with
  discone-mode bands, FTS search, Keep-as-incident) via scanner-api's proxy + write guard.
  **Auto-return:** `r2-return.timer` puts the discone back on P25 at boot/idle and 30 min
  after any other mode unless latched (checkbox on ems.rg2.io → `r2-latch.json`); atc-rec
  sends `hold_until`. `r2-mode.sh` is now platform-owned (always rewritten; state/history/
  flock). Data `/var/lib/p25-archive`. **Rollback:** `systemctl mask --now p25-recorder`
  FIRST (ems-stream `Wants=` it), restore `ems.liq.pre-archive` (`-u 23456`), restart
  ems-stream; `*.pre-archive` backups on .83/.84. Terraform note: the scanner_compute
  `null_resource.provision` was missing from state — the 10-02 apply re-created it.
- **2026-10-01: Authentik access control — all 12 radio hosts LIVE** (spec
  `docs/superpowers/specs/2026-10-01-radio-authentik-access-design.md`, plan in
  `docs/superpowers/plans/`). Off-LAN: `family` listens/views, `homelab-admin`
  controls; `scanner.rg2.io` admin-only; LAN + tailnet fully trusted (NPM access
  list `radio-lan` id 2, satisfy-any). **Gated:** rf, goes, home, ais, acars, adsb,
  p25, scanner, radio, ems, wx, icecast. radio + ems gated 2026-10-01 17:55 UTC, wx + icecast 19:23 UTC, after the radio-android Authentik sign-in (PKCE phone / device-code Wear, per-host token exchange; `radio-android` OAuth2 client pk 94 federated into every host provider) was device-verified. Public carve-outs: wx `/api/alert`, icecast `/wx.mp3`; goes keeps
  `/api/goes/{latest,image/}` public for the weather.bobgardner.org embed. Source
  of truth `terraform/registry/auth.json` → `tools/radio-auth.py plan|apply|disable
  <host>` (creds `~/.config/{npm-proxy,radio-auth}.env`; Authentik API =
  `https://authentik-vm.srvr:9443`). Write guards are LIVE on all four write apps
  (radio .84 `authz.py`, scanner_api .83, wx_alert .84, rf_inventory .92): an
  off-LAN write needs `homelab-admin`, keyed on NPM's `X-Real-IP` (LAN reaches NPM
  hairpinned as **192.168.6.1**, trusted) + `X-authentik-groups`. Every app serves
  `GET /api/whoami`. .84 app.py was patched LIVE onto `stream-health-debug` (not
  deployed from main); `*.pre-authz` backups on each host. Providers sit on the
  **embedded** outpost only (192.168.6.95:9443, NPMplus's auth upstream) — the second "NPM Forward"
  outpost was retired in Authentik and left `auth.json` on 2026-12-22.
  Gotcha: Authentik `core/applications/?slug=` list filter is unreliable — use the
  detail endpoint.
  All 12 hosts also strip client-forged `X-authentik-*` at NPM (`radio-auth.py
  harden`). p25.rg2.io's V1 UI forwards X-Real-IP/identity to .83 so the guard
  covers its proxied control POSTs (scanner repo `files/opt/scanner/app.py`, live on
  the Pi, `*.pre-authz` backup).
- **2026-07-13/14 (branch `feat/meteor-back-to-goes`, UNMERGED): ORBCOMM STX
  decode LIVE + SDR role churn.** Meteor moved BACK to **goes.srvr** (137 chain;
  `var.wxsat_host` default→.134). **FIRST ORBCOMM decode 2026-07-13** — 137.7125
  MHz → framed STX. Recipe: `orbcomm_predict.py` seeds the 17 OG2 TLEs
  (ivanstanojevic — browser UA + page-size ≤100) + predicts passes → record near
  a ≥45° pass TCA → offline `satdump orbcomm_stx` sweep of the channel plan. NEW
  **`wxsat-orbcomm.service`** (`modules/pi-wxsat` §5c) auto-decodes OG2 passes →
  MQTT `sdr/wxsat/orbcomm/*` + `orbcomm.json` (:8078) + an **ORBCOMM panel on
  `radio.rg2.io/wxsat`** (radio-repo branch `orbcomm-wxsat-panel`). sdr-fleet:
  ISM001↔DAVIS1 roles swapped (davis@attic, ism433@indoor); the **rtlamr window
  now follows the ism433 ROLE**, not a fixed serial. Detail:
  [[orbcomm-downtime-scanner]] + `docs/session_notes.md`.
- **2026-07-11 PM session (all merged to `main`):**
  - **METEOR moved to the attic `radio.srvr`** (PR #25). The user relocated the
    SmarTee (74111838) + Meteor antenna + Sawbird LNA en bloc from goes.srvr. Registry
    `nooelec-wx`: host→radio.srvr, rtl_tcp **port 1235** (1234 = AIS on this host);
    `var.wxsat_host` default→192.168.6.18. `module.pi_wxsat` re-applied (wxsat-rtltcp
    :1235 + Pi-local scheduler + http :8078); rack `.84` `wxsat.env` repointed to
    radio.srvr (keep-if-absent, edited live) + `id_wxsat` key authorised on
    rgardner@radio.srvr. **Gain now `WXSAT_GAIN_TENTHS=15` (1.5 dB)** — attic-specific:
    AGC rails here; it's the Sawbird's own ~42 dB gain, NOT a loud environment.
  - **All 4 radio.srvr SDRs served:** Airspy One (FM, dx-r2:55001), Airspy HF+ (AM,
    hf-plus:55002), RTL v4 (AIS001, rtltcp@rtl-v4-ais-attic:1234), SmarTee (Meteor,
    wxsat-rtltcp:1235). The Meteor SmarTee + a 2nd powered USB hub only enumerated
    after the user reseated the hub.
  - **AIS stall watchdog** (PR #26, `scanner-compute/ais_watch.sh` + `ais-watch.timer`
    on .83): auto-recovers the stale-rtl_tcp-handle stall (a USB re-enumeration leaves
    `rtltcp@` serving a dead handle → AIS-catcher loops `error 110`, dark ~5h on
    2026-07-11). Detects the journal error-storm, bounces the source via a **scoped
    forced-command key** (`id_ais_bounce` → `systemctl restart rtltcp@rtl-v4-ais-attic`,
    MANUAL authorized_keys entry like r2-bounce), restarts ais.service. 300s cooldown;
    verified (~8s recovery). See memory [[indoor-sdr-datalink-stack]].
  - **Meteor antenna DIAGNOSIS (open):** first attic pass (31° M2-4) = **0 dB SNR /
    NOSYNC / 0 CADU**, but the chain is PROVEN HEALTHY — `rtl_power` sweep shows the
    Sawbird POWERED (sharp **+42 dB** 137 passband), gain correct (0% clip), env clean.
    So it's a **sky-view/geometry** problem (attic blocks low passes; roof foil-free +
    ~RF-transparent), NOT gain/RFI/software. **Decisive test: the 74° overhead pass
    2026-07-12 02:43 UTC (21:43 CDT).** Memory [[wxsat-meteor-on-p24]].
  - **OPEN for tomorrow (memory'd):** (1) **pin SatDump versions** across hosts —
    per-host source builds drifted into incompatible CLIs [[satdump-version-drift]];
    (2) **ORBCOMM 137MHz downtime scanner** — `orbcomm_stx_auto` is LIVE-ONLY (won't
    decode files) so it needs a gated live SatDump run rack-side against radio.srvr:1235,
    TLEs seeded from tle.ivanstanojevic.me (**celestrak is IP-banned here**, never works)
    [[orbcomm-downtime-scanner]] [[tle-source-celestrak-banned]]. NOAA APT is dead (POES
    decommissioned mid-2025).

- **2026-07-11 attic RF reorg (live on hosts; provisioner reconcile still owed):**
  - **NOAA RETIRED from the discone/Airspy-R2.** Discone modes are now
    **P25/ATC/ACARS/VDL2 only**; the R2 rested on the last-used mode (superseded 2026-10-02:
    **P25 default, 30-min auto-return unless latched**) (scanner `scanner_api.py` commit 2292672: `noaa` dropped from
    `R2_UNITS`/`r2_set_mode`; `monitor_stop()` stops monitor → R2 idle instead of
    returning to noaa; GUI NOAA button is a view-only `/wx.mp3` player). `wx-on-r2`
    on .83 is disabled **and inert** (never-met `ConditionPathExists` drop-in;
    revive: `touch /etc/scanner-compute/discone-noaa-enabled`).
  - **NOAA is now the indoor whip** (NWR001 on sdr-indoor) publishing the canonical
    **`/wx.mp3`** (`.84` `wx-test-stream` retargeted `MOUNT=wx.mp3` + relabeled;
    `wx-stream`/HF+ retired + inert via a Condition drop-in). SAME→HA (`wx-alert`,
    reads `/wx.mp3`) + `wx.rg2.io` unchanged — house alerts now come off the whip.
  - **HF+ = YouLoop/AM** (no longer NOAA).
  - **Discone chain gained a Nooelec LaNA (+~20 dB) inline, NO 4-way splitter yet**
    → every R2 mode overloaded at the old max gain. Gains cut live on .83 (hand-tuned,
    NOT registry-rendered): P25 bridge `IQ_GAINS=LNA:3,MIX:9,VGA:9` (tsbks 0→5172),
    VDL2 `LNA:4,MIX:10,VGA:10`, ATC `LNA:4,MIX:10,VGA:11`, ACARS `26`, NOAA-on-R2
    MON_GAINS drop-in (moot). Adding the 4-way later (−7 dB) means nudge gains back up.
  - Airspy R2 was **physically unplugged** (attic work) → op25 `Unable to open AirSpy`
    + all discone modes dark; **reseat the USB** (a ganged-hub power-cycle can't
    recover an absent device). p24 relocated to the attic (antenna); AIS RTL now on
    the radio.srvr hub.
- **2026-06-29/30 platform expansion — all LIVE + merged to `main`:** unified
  dashboard `home.rg2.io` (LXC 906/.88, one MD3 tile per domain); weather2 Davis
  fold onto `weather-compute` (905/.87, `w`/`p.rg2.io`, report-only weewx via
  Litestream from the Pi Zero); GOES-19 archive + gallery `goes.rg2.io` (903/.85)
  off the dedicated decode Pi (EMWIN defaults to KPAH; loop GIF download fixed);
  ADS-B ultrafeeder hub `adsb.rg2.io` (904/.86) off p24; the **mode-centric
  scanner UI** at `ems.rg2.io` (NOAA/P25/ATC over the R2-mode coordinator — NOAA
  since retired from the discone 2026-07-11, see top; P25 running transcript); NWS-active alert surfacing on `wx.rg2.io` (catches
  long-fuse warnings with no SAME tone, e.g. Extreme Heat). Detail in the NPM proxy
  map + `docs/session_notes.md`. The 2026-06-14 radio bullets below remain current.
- **Attic link (2026-06-13): RESOLVED at gigabit (user). New port + cable on
  the Attic Camera Flex switch → eth0 1000FDX, autoneg ON, stable (0 new flaps
  over a ~6 h window incl. warm afternoon). The 100FDX force is gone. The user
  also moved the switch's uplink to a 2.5G port (10GE-capable, links 2.5G; 10G
  planned w/ fiber), lifting the shared-uplink ceiling 1G→2.5G.**
- **V2 RADIO CUT OVER 2026-06-14 — the 2026-06-13 root cause was WRONG.** The
  garble was NOT UDP packet loss: with the IQ forced onto **TCP** (provably — ss
  showed ESTAB/zero-UDP) FM was STILL garbled with dead RDS. Re-diagnosis (see
  session_notes 2026-06-14): the same TCP IQ, captured backpressure-free and
  demodded offline (`tools/demod-iq.py`), gave **336 RDS groups** — perfect. The
  bug is **`rx_fm` itself**: it mishandles SoapyRemote's small MTU-sized partial
  reads (~1006 samples/datagram), breaking FM demod continuity → clicks + dead
  RDS. (Same reason `am_stream.py` already replaced rx_fm for AM.) FIX =
  **`wbfm_stream.py`** (radio repo `files/opt/sdr-tuner/`): a SoapySDR WBFM+RDS
  client that reads IQ directly (phase-continuous), emits the same 250k MPX, and
  forces `remote:prot=tcp`. Bench-proven (rich RDS PI 0x211E / PS KGMO, clean
  audio, retune cycle) then cut over; user confirmed clean. **Lesson: a "clean
  transport" gate (0 overflow/timeout) is necessary-but-NOT-sufficient and can
  pass on a path the live client still wrecks — A/B the real client vs a
  known-good demod, and use RDS as the cheap pass/fail.**
- **Distribution (.82) gained two services (2026-06-12, both in the
  distribution module):** `fm-duck` — talk-ducking relay `/fm.mp3` →
  `/fm-duck.mp3` for GUI-less streamers (WiiM), server-calibrated classifier,
  validated on-air; `icy-pusher` — now-playing → ICY StreamTitle on both
  mounts, with a "<station> at commercial" marker on the duck mount while
  ducked (state via /run/fm-duck/state). Re-provisions no longer restart
  icecast2 unless its config is freshly written. NOTE: fm-duck is a permanent
  /fm.mp3 listener — wxsat's skip-when-listening (radio repo) now queries the
  RACK and discounts it.
- **RADIO = V2 (cut over 2026-06-14):** FM DSP runs **on .84** via
  `wbfm_stream.py` (NOT rx_fm) against the remote dx-R2 over TCP, 100.7 KGMO →
  .82 Icecast. .84 `sdr-fm@active`(enabled)+`sdr-tuner`+`sdr-captions`+
  `fm-watch.timer` all active+enabled. Pi `sdr-fm@active` **masked** (unmask only
  for rollback), `sdr-source@dx-r2` **enabled+active** (:55001), Pi
  `pi-fm-watch.timer` + `sdr-captions` **disabled**. `radio.rg2.io` →
  **192.168.6.84:8080**. Clean audio + rich RDS confirmed by the user. Rollback
  path (R): .84 disable the FM units; Pi unmask+start `sdr-fm@active`, disable
  `sdr-source@dx-r2`, re-enable `pi-fm-watch.timer`+`sdr-captions`; NPM
  radio.rg2.io → radio.srvr:8080.
- **P25 on scanner-compute** (LXC **901**, .83): op25 decodes the **Airspy R2**
  (discone) → rack `/ems.mp3`, LIVE. **Cut over from the interim `rtl-2838`
  2026-06-16** when the user moved the discone to the R2 and pulled the Nooelec.
  op25 does NOT read the R2 directly: gr-osmosdr can't sustain its 80 Mbps
  SoapyRemote stream (stalls; won't force prot=tcp; won't trunk from a file). So
  **`rtltcp-bridge.service`** (NEW, on .83) tight-loops the R2 over SoapyRemote
  (prot=tcp, `wbfm_stream.py` pattern) and re-serves it to op25 as **rtl_tcp CU8**
  (~40 Mbps); op25 runs `--args rtl_tcp=127.0.0.1:1234` (a tunable source, so
  trunk-following works). Gain is server-side in the bridge
  (`IQ_GAINS=LNA:15,MIX:15,VGA:15`, `/etc/scanner-compute/rtltcp-bridge.env`).
  op25-ems `Requires=rtltcp-bridge` (drop-in). Interim-dark:
  `/ems-{fire,police,interop}`, `/monitor.mp3`, EMS transcripts. Scanner
  rollback path (if ever needed): SCHEDULER_EMS_DEFAULT=true + disable
  sdr-source@rtl-2838 + stop op25-ems/ems-stream.
- **Distribution:** `icecast.rg2.io` → rack (.82) via NPM; both mounts
  rack-served (`/fm.mp3` published FROM the Pi, `/ems.mp3` from .83). The
  Pi's icecast2 is RETIRED (2026-06-14: stopped + disabled — SysV service; was
  idle, 0 inbound clients; retiring it left fm/ems/public audio unaffected). Its
  two relay blocks went with it.
  Pi wlan0 is OFF (ARP flux — never re-enable on this wired node).
  RDS on 99.3 is weak/sparse (station-side, not a defect).
- **Distribution:** rack Icecast on LXC **900** (.82) sources BOTH mounts.
  `icecast.rg2.io` proxies to the **Pi's** Icecast, which carries on-demand
  relays for `/fm.mp3` + `/ems.mp3` (marked `platform-cutover` in
  icecast.xml). NPM repoint to .82 is LAST — it retires the relays and the
  Pi's icecast2. (An early NPM repoint before the fm cutover 404'd the public
  radio — don't repoint until every mount is rack-sourced.)
- **Hardware (2026-06-16/17; NOAA/HF+ superseded 2026-07-11 — see top):** Airspy R2
  **DONE** (scanner cut over). Airspy HF+ **is now the YouLoop/AM receiver** (NOT
  NOAA — NOAA moved to the indoor whip on `/wx.mp3`; `wx-stream`/HF+ retired). **ATC
  airband** is on-demand on the R2 (one of the discone modes; no longer "preempts
  NOAA" — the discone returns to P25 after 30 min unless latched, 2026-10-02).
  **Still waiting:** RTL v4 (Meteor/NOAA path is DARK — dipole + Sawbird were
  pulled to the attic; wxsat-scheduler paused), and the HF+ YouLoop. Before any
  >5 Msps stream into an LXC: raise `net.core.{r,w}mem_max` on **thebeast** (host
  kernel — read-only inside unprivileged LXCs).
- codeserver now has `rsync` — prefer it over tar-over-ssh for thebeast syncs.

## Hosts & roles

- **codeserver.srvr** — Claude Code lives HERE (edit, git, validate). Has SSH to
  the Pi, thebeast, and the LXCs. This is the cockpit.
- **thebeast (192.168.6.163)** — Proxmox host. `terraform` runs here as the
  non-root `deploy` user; `terraform.tfvars` exists here only. Drive it over SSH
  from codeserver — **never run Claude Code interactively on thebeast.**
  remote-exec provisioners SSH out from here into each target.
- **radio (Pi, attic, Server VLAN)** — bare-metal acquisition node, user
  `rgardner`. The live radio host. Treat as production.
- **LXCs (Server VLAN):** `radio-compute`, `scanner-compute`, `distribution`.

Name-resolution quirks (codeserver): use **`radio.srvr` = 192.168.6.18** (bare
`radio`/`pi-attic` don't resolve); **thebeast only by IP** (192.168.6.163).
**`wol.srvr` (192.168.6.24) is a DIFFERENT, unrelated Pi 4** — an ARP/OUI sweep
finds it first; never provision it. NPMplus = 192.168.40.49 (the VIP of an HA pair: .47 primary, .48 standby, synced
primary → standby every 5 min; write to the VIP/primary only), DMZ VLAN 40 since 2026-10-04 (manual LXC, not
Terraform-managed). Ship the tree to thebeast with
`rsync -az terraform tools docs deploy@192.168.6.163:/home/deploy/platform/`.
LXC SSH goes through thebeast (`ssh deploy@163 'ssh -i ~/.ssh/id_ed25519_terraform
root@<lxc>'`) — codeserver only holds `id_ed25519`, which the LXCs don't
authorize.

All hosts are on the **Server VLAN → `vlan_id = 0`** (native untagged). The Pi
and LXCs are co-VLAN, so there's no routing between acquisition and compute.

## Repo layout

- `terraform/` — root (`main.tf` wires the modules) + `modules/{pi-acquisition,
  radio-compute,scanner-compute,distribution}`
- `terraform/modules/lxc` — the ONE container definition (UniFi IP check, the
  container, the IP reservation). Each LXC module calls it as `module "ct"` and passes
  name / description / tags / disk / cores / memory; nothing else differs between
  hosts except sdr-indoor's `unprivileged = false`. A new LXC = copy a small module
  (e.g. `rf-inventory`) and change those values; never paste a container resource.
  State address: `module.<host>.module.ct.proxmox_virtual_environment_container.this`.
- `terraform/modules/*/provision-*.sh.tpl` — bash provisioning rendered by
  `templatefile()`, run via `remote-exec` over SSH from thebeast
- `docs/` — `PLATFORM_V2_ARCHITECTURE.md`, `deployment_notes.md`, `session_notes.md`
- `terraform/registry/` — `devices.json` (device→antenna→filter→domain→endpoint;
  the provisioner iterates `present: true` only) and `mounts.json` (audio
  namespace + domain ownership)
- `tools/capture-iq.py` — remote-IQ capture/measure helper (the transport-proof
  harness)
- `tools/pi-burn/` — burn an SD card (or CM4 eMMC via rpiboot) that bootstraps
  a fresh Pi into the platform's SSH/provisioning contract; host identities in
  `terraform/registry/hosts.json` (recreate-any-host registry); runbook
  `docs/pi-bootstrap.md`; secrets in untracked `~/.config/pi-burn/secrets.env`
- container resource + Proxmox provider: copy the pattern from homelab-monitor's
  `module.monitoring` — do not re-derive the provider/token wiring

## Deploying

- `terraform` runs on thebeast as `deploy` (reuse the homelab deploy key). Its
  key must be authorized on the Pi (`rgardner`, passwordless sudo for installs)
  and in each LXC.
- **Key pairing:** `ssh_private_key_path` must pair with `ssh_public_key`
  (`~/.ssh/id_ed25519_terraform`, Terraform-only since 2026-12-26) — LXCs only authorize the injected key; the Pi
  happens to accept `id_ed25519` too, the containers do not.
- The deploy API token **lacks `Pool.Allocate`** — no Proxmox pool resources;
  platform LXCs carry the `platform` tag instead.
- Any module using bpg resources needs its own `required_providers` block
  (non-hashicorp provider source isn't inherited by name).
- Validate with `terraform validate`. **Never `terraform fmt -recursive`** — it
  reformats `.tfvars` and leaks the Proxmox token (homelab-monitor gotcha).
- Re-provision one target:
  `terraform taint 'module.scanner_compute.null_resource.provision' && terraform apply`.
- **`make check` before every PR** (CI runs the same thing — `.github/workflows/ci.yml`):
  registry validation (`tools/validate_registry.py`), template static checks
  (`tools/check_templates.py` — `bash -n`, unescaped `${VAR}`, unknown template vars),
  shellcheck, the `tests/test_*.sh` suites, pytest. `make tf-validate` needs terraform.
- **LXCs float between cluster nodes** (the user migrates them to reboot a host —
  e.g. 902/904 went thebeast → `proxmox` 2026-11-19). No module pins a node: root
  `main.tf` resolves each vmid's current node from the cluster (`local.ct_node`,
  falling back to `var.pm_node` only for a container that doesn't exist yet). But the
  provider READS a container at the node recorded in state, so after any migration
  run **`python3 ../tools/tf-follow-node.py [--apply]`** in thebeast's terraform dir
  BEFORE planning — it rewrites only `node_name` in state (state backed up first).
  Skip it and the plan shows "has been deleted" + a container CREATE: stop, never
  apply that. 908 (sdr-indoor) is the exception: its dongles are in beelink's USB ports.
- **Prefer targeted applies** (`-target=module.<x>.null_resource.provision`). As of
  2026-11-20 a full plan re-runs 14 stale provisioners (incl. `pi_acquisition`) —
  nothing destructive, but review it rather than letting it ride along.
- **Metrics = `module.observability`** (2026-11-20): every platform host (13 LXCs +
  radio/goes/p24; not weather2 or poolpi) runs the distro `prometheus-node-exporter`
  on `<server-vlan-ip>:9100` with the systemd collector (unit states, restart counts,
  timer last-trigger) and the textfile gauge `platform_timer_scheduled` (written each
  minute by `/usr/local/sbin/platform-timers`; 0 = a timer that is active but will
  never fire again, i.e. its state is `elapsed` - a timer caught mid-fire shows no next
  run for ~150 ms and must not count, which flapped the alert all of 2026-11-21). One host: `terraform apply
  -target='module.observability.null_resource.install["<name>"]'` — it never re-runs
  that host's provisioner. Scrape job `platform_node` + rules
  (`PlatformUnitFailed`, `PlatformServiceRestartLoop`, `PlatformTimerNotScheduled`, …)
  live in **homelab-monitor** (`monitoring/rules/platform.yml`); a host added to the
  module needs a target line there. Timers only count when their unit file is under
  `/etc/systemd/system` and they are active, so pausing a service never alerts.
- **Two cadences.** Infra / deps / units / container specs → `taint` + `apply`.
  Fast app-code iteration → `make deploy-radio` / `make deploy-scanner` from this repo
  (`tools/deploy-{radio,scanner}.sh`: tar over SSH through thebeast, install, restart the
  UI/API only - the FM chain and op25 keep running). Don't `terraform apply` per code change.
- **`module.pi_weather` needs `weather_cutover = true`** (in thebeast's tfvars since
  2026-12-21). The variable defaults to false, and the provisioner's STAGED branch stops +
  disables `litestream-replicate` on weather2 - a plain apply did exactly that on 12-21.
  The plan output must say `cutover=true`.
- **A moved disk does not rebuild a container:** `modules/lxc` ignores
  `disk[0].datastore_id` (902/904 were moved local-lvm → zfs-replicated and the provider
  wanted destroy + create, PR #106).

## Hard rules

- **Never** `pct exec` or root SSH to thebeast. All ops go through the Proxmox
  API token or SSH into the target.
- **The Pi has NO container resource.** It's bare metal — `null_resource` +
  `remote-exec` only. Never destroy/recreate it. It's the live radio host.
- **Everything is `vlan_id = 0`** (Server, native untagged). Never `vlan_id = 1`
  (`vmbr0` carries `bridge-vids 2-4094`).
- **Vendor SDR drivers live on the Pi ONLY.** Compute LXCs get SoapySDR core +
  the SoapyRemote *client* — never sdrplay/airspy drivers.
- HCL allows **no semicolons**; block args are newline-separated.
- Never commit `terraform.tfvars` or any secret.
- Compute modules do **NOT** `depends_on` `pi-acquisition` or `distribution` — a
  down source/Icecast is a runtime concern, and hard ordering blocks `-target`
  re-provisions.

## The Pi target (pi-acquisition module)

- `null_resource` + `remote-exec` to `radio` over SSH. No container.
- **Everything install-if-absent.** SoapySDR + SoapySDRPlay3 are already built
  from source on the Pi — never rebuild them. Add SoapyRemote *server*,
  SoapyAirspy, SoapyAirspyHF, SoapyRTLSDR only if missing.
- Brings up one source server per device (`sdr-source@.service`) on the ports in
  the device registry, and the platform agent.
- **The platform agent sets the RTL v4 bias-tee** (powers the Sawbird) Pi-side —
  not the SatDump client. **wxsat captures on the dx-R2 Antenna B**
  (`wxsat_capture.sh` borrows the device, not a dedicated RTL v4 yet). **V2
  device handoff (2026-06-14):** the dx-R2 is held by `sdr-source@dx-r2` (serving
  rack FM), so the capture script now **stops `sdr-source@dx-r2` before `rx_sdr`
  and restarts it after** (the `radio` user has a NOPASSWD sudoers grant for it;
  the masked `sdr-fm@active` stop/start are no-ops). After a pass the .84
  `sdr-fm@active` self-heals onto the fresh source via `Restart=always` +
  `fm-watch.timer` (~1–2 min FM gap). Validated by a test capture 2026-06-14.
  **Bias-T:** the `rx_sdr` line passes **no bias-T**, so the Sawbird+ NOAA LNA on
  Antenna B needs external power (the user powers it; or add
  `-d "driver=sdrplay,biasT_ctrl=true"`). Symptom of an unpowered LNA: full
  baseband captures but SatDump decodes 0 CADU (SNR 0 dB, NOSYNC).
- **AM (dx-R2 Antenna C) diagnostic:** `am_stream.py` runs a 5 s noise-floor /
  station-SNR scan on every start → `/run/sdr-streams/rfi_status.json` (+ the
  `sdr-fm@active` journal). `station_snr_db` near/below 0 with only off-grid
  birdies above the floor = no antenna signal (feed/connector fault), NOT a
  receiver bug — HDR/DAB-notch are on and broadcast `rfnotch` is correctly OFF.
- The **device registry** (`docs/` / config) is the source of truth for
  device→antenna→filter→band→domain→endpoint. It replaces the dead RF switch.

## Editing `*.sh.tpl` (templatefile)

- `${var}` — substituted from the module's `templatefile(...)` map.
- `$${VAR}` — escaped → literal `${VAR}` for the runtime shell. Use for every
  brace-syntax shell variable.
- `%{ if cond }` / `%{ for x in y }` … `%{ endif }` / `%{ endfor }` — directives.
- Heredocs `<< 'EOF'` (quoted) so the shell doesn't expand `$`; `templatefile()`
  still substitutes `${var}` inside.

## Known gotchas (these bite when editing provisioning)

- **op25 (boatbod), SatDump, and csdr are source builds** — guard each with
  build-if-absent or a re-apply rebuilds them (minutes each). Mirror
  homelab-monitor's "install the binary only if absent."
- **SatDump v1.2.2 (goes.srvr) CLI:** takes the device **serial** as
  `--source_id` (an index silently opens the WRONG dongle) and wants
  **space-separated `--opt value`** (`--opt=value` is 2.0-alpha, silently
  ignored). Its **live** decoders don't stop cleanly (SIGKILL → buffered frames
  lost) — for ORBCOMM, **record baseband then decode file-mode**: `satdump
  orbcomm_stx baseband <f> <dir> --samplerate 64000 --baseband_format f32`. The
  loud fixed 137.6 carriers are local **RFI** (0 Hz/s drift over a pass), not
  sats — trust the DECODER, not spectrum peak-tracking. [[satdump-version-drift]]
- **gr-osmosdr must carry the `soapy` plugin** in `scanner-compute` — it's the
  only path to the remote Airspy R2. There is **no rtl_tcp fallback** (the R2
  isn't RTL).
- After rewriting service configs use **`systemctl enable` + `systemctl restart`**
  — **never `enable --now`** (won't restart a running unit; leaves new config
  unloaded).
- **Provisioners must be re-run safe.** Write CONFIG (`*.env`, secrets, UI state)
  only if absent (don't clobber UI/manual state). **CODE is the opposite: always
  rewritten** — scripts/`.py`/`.liq` on .83 and .84 go through `put_managed`
  (2026-11-20), which converges the box on the repo, skips unchanged files and keeps
  the old copy as `<file>.prev`. A hand edit to a script on the box is drift and the
  next apply erases it: change the repo, put tunables in the env file. Still
  hand-tuned by design: `goes.service` (pi-goes) and p24's readsb rc (pi-adsb).
  `icecast.xml` is guarded by a `platform-managed`
  marker comment (the package ships a default file, so existence alone can't
  gate it). Because that file is kept, its passwords can be older than tfvars: the
  distribution provisioner reads the logins for `fm-duck.env` / `icy-pusher.env` from the
  RUNNING `icecast.xml` (2026-11-22: rendering them from tfvars 401'd `/fm-duck.mp3` off
  air). Thebeast's tfvars Icecast passwords do not match the live ones - a fresh source
  client rendered from tfvars on another host would be refused.
- **Multi-station FM = `fm-multi.service` on .84 (2026-11-21, opt-in).** ka9q-radio's
  `radiod` (built into `/opt/ka9q` from a pinned commit + our SoapyRemote-TCP patch) is the
  dx-R2's single client on ONE 8 Msps slice; `fm_multi.py` publishes one mount per station
  (primary stays `/fm.mp3`, others `/fm-<freq>.mp3`), runs `redsea | rds_watcher.py` per
  station (same `now_playing*.json` files the tuner app reads) and serves the station grid
  on **`http://192.168.6.84:8092`** (public: `fm.rg2.io`, NPM host 89). **`fm-mode multi|single|status`**
  switches; the unit `Conflicts=` `sdr-fm@active`, so an old-UI tune or a band scan drops
  back to single mode. Station list/primary: UI or `/var/lib/radio-compute/fm-multi.json`.
  The slice is 8 Msps = ~7.5 MHz (default since 2026-11-21; `FM_MULTI_SAMPRATE=6000000` = ~5.6 MHz,
  radiod ~73% of a core vs ~82%) - the 2026-11-20 "8 Msps is noise" result was the fixed-gain fault below. fm-watch stands down in multi
  mode: the supervisor exits on a dead radiod / 30 s of no audio.
  **radiod started DEAF with a fixed tuner gain** (2026-11-21: 3 of 4 production starts
  heard no station at all, every mount was hiss for 7 min). With the SDRplay AGC left on
  and no gain line (`FM_MULTI_TUNER_AGC=yes`, the default) 4 of 4 starts heard the band;
  the mechanism is not understood, and the 8 Msps result was probably the same fault. Deaf guard: no mount opens until the best station's raw-channel SNR holds
  >= `FM_MULTI_DEAF_SNR_DB` (8; noise reads 1-3); a deaf start exits unpublished and
  retries, and 3 deaf starts in 15 min exit 75 -> `fm-multi-fallback.service` ->
  `fm-mode fallback` (Pi source bounce, single-station chain, ntfy `sdr-critical`). Same
  check on air (60 s). radiod's own output is in `journalctl -u fm-multi`.
  **A dead SOURCE takes the same exit** (2026-11-26): the Pi's SoapySDRServer :55001 wedged
  (accept queue full) and fm-multi retried a failed connect every 8 s for 32 h, FM dark, no
  alert - not a "deaf" start, and fm-watch stands down in multi mode. Now
  `FM_MULTI_DEAD_TRIES` (10) no-sample starts in 15 min also exit 75 -> fallback, whose Pi
  source bounce cures the wedge; the ntfy text comes from `fm-multi.giveup`.
  **A station's audio could start as digital silence** (2 of 4 starts, random channels,
  raw channel + RDS fine): radiod's stereo decoder divides by |pilot|^2, and a zero sample
  puts a NaN in its de-emphasis state for good. Our build patches `wfm.c` (patch p2 -
  `KA9Q_BUILD` in the provisioner; bump its suffix to force a rebuild). Backstop: 20 s of
  all-zero audio on the PRIMARY counts as a bad start (restart, 3 = fallback); a silent
  side station is only logged and flagged `silent` in `/api/stations`.
  **A weak station arrives in MONO**: radiod drops to one channel when it sees no stereo
  pilot and flips payload type as the pilot comes and goes; `fm_multi.py` works out
  channels per payload type from the RTP timestamps and doubles mono packets (fed as
  stereo they played at double speed - that, not the squelch, was the "half rate" audio).
  **Titles:** `fm_multi.py` pushes each SIDE mount's now-playing as its StreamTitle
  (Icecast `/admin/metadata` with the source login, on change only; `FM_MULTI_TITLE_SEC=0`
  = off). `/fm.mp3` + `/fm-duck.mp3` stay with icy-pusher on .82, which re-sends the title
  when a mount's source reconnects (its `stream_start` in `status-json.xsl` moved - Icecast
  drops the title with the source). **The mode that is off
  reads `inactive`, not `failed`:** ffmpeg exits 255 when signalled, so every stop of
  `sdr-fm@active` used to end `failed` (hidden by the instant restart of a tune, permanent
  in multi mode) - the unit now has `SuccessExitStatus=255` and `fm-mode multi|single`
  `reset-failed` the other unit (`fallback` does not: fm-multi giving up stays visible).
  **Proxied as `fm.rg2.io`** (see the NPM proxy map): `:8092` serves `/api/whoami` and guards its POSTs like
  rf-inventory (off-LAN needs `homelab-admin`); over HTTPS the page plays
  `<own origin>/<mount>`, so its NPM host forwards `/fm` to Icecast (auth.json `proxy_paths`).
- **NWR001 (NOAA `/wx.mp3`) lives on poolpi (192.168.6.63) since 2026-11-21**, not
  sdr-indoor: it kept dropping off beelink's USB port 1-3 and would not re-enumerate.
  `module.pi_source_poolpi` (`modules/pi-source`, bare metal) runs
  `sdr-source@nooelec-nwr` on the same port 55006 and restarts it only when its unit/env
  changed; the client address is `SOAPY_ARGS` in the keep-if-absent
  `/etc/radio-compute/wx-test.env` on .84. When `/wx.mp3` is down, look at poolpi first.
  `sdr-source-watch.timer` there (`pi_source_watch.py`, 1 min) restarts a hung/crash-looping
  source, runs stop + `usbreset` x2 + start on a connected-but-silent dongle (10 min cooldown)
  and pushes `sdr-critical`; it also restarts a source that holds over half a core for 5 checks
  (`WATCH_CPU_MAX_PCT`) - SoapySDRServer leaks a stream thread per client reconnect that spins on
  `recv()==0`, and five of them had poolpi thermal-throttling on 2026-11-27 with `/wx.mp3` fine; a dongle off the bus is alert-only. poolpi is in
  `module.observability`. Older notes that say "NWR001 on sdr-indoor" are history.
- **A healthy mount can still be pure static.** 2026-11-20: the NWR whip lost the
  transmitter (carrier ~6 dB over the floor) and `/wx.mp3` was FM hiss for hours with
  every watchdog green — no SAME burst could have decoded. `wx_alert.py` now runs a
  second ffmpeg reader that classifies 30 s windows by how much the 100 ms level moves
  (speech 4-7 dB std, static <1): static or silent for 5 min → ntfy `weather-cape` +
  `sdr-critical` (self-hosted), a line on `wx.rg2.io`, and `quality` in `/api/alert`.
  Tunables are `WX_QUALITY_*` in `wx-alert.env`. It is an antenna/RF alarm — restarting
  services does not cure it; measure the carrier with `rtl_power` at the dongle.
- **A crash-looping unit is `activating`, not `failed` or `active`** — every watchdog
  gate must treat `activating` across several checks as a stall (fm/wx/goes/r2-return
  learned it earlier; op25-watch only on 2026-11-20, after P25 sat dark 5 days behind a
  wedged Pi SoapySDRServer). `op25-watch.timer` is enabled at boot and always running
  now (it used to start only from `r2-mode.sh p25`); it stands down while
  atc/acars/vdl2 holds the discone.
- **One client per device source.** The scanner scheduler holds one persistent
  client to the R2 and retunes in place — it does not open/close repeatedly.
- **Restart a source FRESH before connecting a live client to it.** A
  `sdr-source@*` instance that's just been hammered by `capture-iq` / IQ
  testing (repeated open/close + rate changes) can be left in a degraded
  state that serves subtly-bad IQ — clean amplitude (mean|IQ|≈0.2, 0% clip)
  but audible demod distortion downstream. Bit the 2026-06-13 FM cutover
  (live rx_fm was connected to the post-IQ-gate source). Cure = the ordered
  bounce. Lesson: `systemctl restart sdr-source@<dev>` after any test window,
  before the live client attaches.
- **Wire format:** CS16 for dx-R2/Airspys, CU8 for the RTL v4; set client-side at
  connect (in the registry). Hold dx-R2 **≤8 Msps** on a single USB hub.
- **Unprivileged LXCs** — no USB passthrough, no device nodes (samples arrive
  over the network). Don't request privileged containers.
- **Retired, do not reintroduce:** the wxsat skip-when-listening gate (Meteor is
  on its own RTL v4 — no contention), the scanner's satellite-preemption job
  (Meteor is radio-domain now), and any RF/GPIO antenna switch.
- **`/fm.mp3` and `/fm-duck.mp3` run a 64 KB Icecast burst** (~4 s head start; set by hand
  in the live `icecast.xml` on .82 on 2026-12-22, matching the template; voice mounts 8 KB).
  At 64 KB a browser takes ~5 s to start playing, and that is why `radio.rg2.io/radio`
  stuttered on 12-21/22: the page's stall watchdog allowed 4 s and re-opened the stream just
  as audio began, every 6 s. Fixed in `radio.html` (PR #110): a connection that has not
  played yet gets `START_GRACE_MS` (15 s); only a mid-stream stall gets 4 s. **Any page that
  plays these mounts with its own stall/reconnect timer needs the same allowance.** A tab
  loaded before a page fix keeps the old script - an Icecast access log showing one browser
  reconnecting every ~6 s means "reload the page", not "the fix failed". Rollback is the
  burst size: 262144 on both FM mounts + `systemctl reload icecast2`.
- **NPM must not buffer live audio.** NPMplus's default proxy buffering flushes ~50 KB
  blocks: fine at FM bitrates (~1 s), but 32-48 kbps mounts arrive in 5-12 s bursts and
  the browser underruns (counter freezes, audio resumes where it left off — looks like
  source trouble, isn't). Put `proxy_buffering off; proxy_request_buffering off;` in the
  advanced_config of EVERY NPM host that proxies a stream (icecast.rg2.io, fm.rg2.io and -
  since 2026-12-21 - radio.rg2.io host 38, whose `/fm.mp3` location is what `/radio` plays,
  have it; `radio-auth.py` adds it to any host with `proxy_paths`, PR #107). NPMplus
  location objects have no nginx field - it must go in the HOST's advanced_config. A 20 s
  `curl` byte count passes on a bursty path — measure per-chunk arrival gaps instead.
- **Icecast is rack-side** (`distribution`, 192.168.6.82) but **`icecast.rg2.io`
  still proxies to the Pi** until the per-domain cutover (runbook in
  `deployment_notes.md`). End-state: audio never traverses the Pi link — only
  outbound samples do. The rack Icecast reuses the Pi's source password so
  cutovers change only the host.
- **SoapyRemote needs ~100 MB socket buffers** or 8 Msps streams stall after
  ~6 s — its own sysctl drop never applies post-boot. `provision-pi.sh.tpl`
  persists+applies it; don't remove that block.
- **Remote clients must pass `remote:driver=...`** (e.g. `remote:driver=sdrplay`
  from the registry `soapy_args`) — bare `driver=remote` makes the server open
  its first enumerable device (the busy RTL on the Pi).
- **Default gain saturates the dx-R2 ADC** at 8 Msps (`mean|IQ|≈0.98`) — compute
  clients set sane gain at connect (source contract #4).
- **`sdr-source@{dx-r2,airspy-r2,hf-plus}` are enabled at boot** (post-cutover:
  the rack compute LXCs are their only clients). `sdr-source@rtl-2838` is
  **disabled+stopped** (Nooelec removed 2026-06-16). The old rule — sources
  disabled because the Pi radio claimed the dx-R2 — is retired along with
  `sdr-fm@active` (now masked; unmask only for rollback). Devices remain
  single-client: never point a second consumer at a served device.
- **`remote-exec` inline runs WITHOUT `set -e`** — always chain
  `script && rm -f script` in one line or failures are masked as success.
- **`grep -q` after a pipe + `pipefail` = SIGPIPE race** (fails on genuine
  matches). Use `grep ... >/dev/null` in provisioning checks.
- **op25:** gain element names are device-specific and wrong names are silently
  ignored → deaf receiver. The retired RTL2838's R820T was `TUNER`; the **Airspy
  R2 is `LNA`/`MIX`/`VGA` (0–15 each)** — `run-op25.sh` is platform-managed
  (always rewritten) and carries NO gain: op25 reads the local rtl_tcp bridge, so gain
  is `IQ_GAINS` in the keep-if-absent `/etc/scanner-compute/rtltcp-bridge.env`. audio to Icecast goes via liquidsoap + audio.py (`mksafe` —
  op25 emits UDP PCM only during calls; bare ffmpeg stalls and drops the
  mount); needs `python3-setuptools` on noble.

## Bring-up order (state 2026-06-30 — all tiers LIVE)

1. ✅ `pi-acquisition` — dx-R2 / HF+ / Airspy-R2 served over SoapyRemote; new
   devices join by flipping `present: true` in the registry + re-apply.
2. ✅ `distribution` — rack Icecast live; `icecast.rg2.io` → .82; all mounts
   rack-served (`fm-duck` + `icy-pusher` too).
3. ✅ `scanner-compute` — op25 P25 on the Airspy R2 → `/ems.mp3`; `ems.rg2.io` is a
   **mode-centric UI** (P25 / ATC / ACARS / VDL2 — NOAA retired 2026-07-11, see top)
   driving the R2-mode coordinator (`r2-mode.sh`); P25 panel = talkgroup + `/ems.mp3`
   + running transcript + console link. Discone returns to P25 after 30 min unless latched (2026-10-02).
4. ✅ `radio-compute` — V2 FM (`wbfm_stream.py` over dx-R2/TCP) + NOAA `/wx.mp3`
   (indoor-whip-sourced since 2026-07-11; HF+ NOAA retired) + `wx-alert` (SAME decode
   **and** NWS-active poll); `radio.rg2.io`
   → .84. Remaining: stereo mux + HD/AM rack-side (radio repo v2); optional 256k.
5. ✅ `goes-archive` (903/.85) — pulls GOES-19 HRIT products off the dedicated
   decode Pi; gallery + EMWIN browser (defaults to local office **KPAH**) + the
   weather2 Cape-crop headline; `goes.rg2.io`.
6. ✅ `adsb-feeder` (904/.86) — sdr-enthusiasts ultrafeeder hub off p24 (Beast/UAT
   in → FA/FR24/ADSBx/MLAT + tar1090); `adsb.rg2.io`.
7. ✅ `weather-compute` (905/.87) — report-only weewx + Belchertown, archive DB
   replicated from the Pi Zero collector via Litestream; `w`/`p.rg2.io`.
8. ✅ `dashboard` (906/.88) — unified landing page, one MD3 tile per domain;
   `home.rg2.io`.

**Open / remaining:** radio stereo mux + HD/AM (radio repo v2); the HF+ YouLoop AM
survey. **2026-07-03 PM: goes.srvr is POWERED DOWN (user) pending a COOLING
replan — GOES + Meteor are both intentionally DARK.** The GOES XTR (47360874)
wedged at 07:16 CDT and is presumed heat-killed (2nd dongle death in 3 days in
the pool-side box; enumeration fails -110/-62 through reboot/usbreset/
xhci-rebind/uhubctl-power-cycle/replug). The 6.5 h silent outage exposed a
watchdog blind spot: goes-watch counted the rack-touched `.last-pull-ok`
dotfile as a fresh product — FIXED (find excludes dotfiles) live + in
`provision-goes.sh.tpl`. `uhubctl` is now on goes.srvr (Pi 5 per-port power:
hub 1 port 1 = GOES dongle, port 2 = Meteor). When the Pi returns: goes.service
self-recovers (serial-guard retry loop), but restart `.85 goes-pull.timer`.
**Meteor LRPT was REVIVED 2026-07-01 on the GOES Pi** (branch
`meteor-lrpt-goes-pi`): a tuned Meteor antenna + powered LNA + the Nooelec
(22012952) went on goes.srvr; `pi-wxsat` repointed there (`wxsat_host`→.134),
`goes.service` serial-pinned to the SMArTee (47360874, `--source_id=<idx>` EQUALS
syntax), Pi 5 USB cap raised (`usb_max_current_enable=1` — two dongles tripped the
600mA over-current) so both stream on the PoE HAT; rack scheduler (.84) un-gated off
`goes.srvr:1234` rtl_tcp, ntfy → meteor-cape, ☄️ tile on home.rg2.io.
**2026-07-02: FIRST METEOR IMAGE** — after the user reoriented/relocated the
V-dipole (fiberglass diving board over the pool) + re-added the Sawbird (powered
by the XTR's always-on bias tee), the 78° M2-3 pass decoded full MSU-MR imagery
through the Pi-local pipeline; chain also proven via ORBCOMM Doppler tracks.
E4000 gain MUST stay AGC (`WXSAT_GAIN_TENTHS=` empty — any manual gain rails the
ADC behind the Sawbird). M2-3's transmit antenna is weak (defective) — low M2-3
passes will fail; M2-4 is the reliable target. **ntfy = the SELF-HOSTED
`ntfy.bobgardner.org` for the ENTIRE stack (shared with homelab-monitor), NEVER
ntfy.sh** — the self-host's iOS upstream forwarding consumes ntfy.sh's per-IP
anonymous daily quota, so direct ntfy.sh pushes 429 (every push 07-01→07-02 was
silently lost this way, incl. the first image; wxsat_notify.py now retries
429/5xx). See [[wxsat-meteor-on-p24]]. (NOAA-sat/RTL v4 path stays DARK.)

## NPM proxy map (user-managed; TARGET state for the Android app — see
## deployment_notes "Android app integration")

- `home.rg2.io` → **192.168.6.88:8080** (the unified platform landing page on the
  NEW **dashboard** LXC — vmid 906, `modules/dashboard`). A stdlib-Python
  `http.server` (`dashboard.py`) rendering one Material-Design-3 (dark) tile per
  domain (Radio/Scanner/Satellite/Weather/ADS-B/Distribution): live status + rich
  preview + a dive-in link. **WHY it aggregates server-side:** the page is HTTPS but
  every backend status API is plain HTTP on the Server VLAN, so a browser can't
  `fetch()` them (mixed-content) — a background thread polls them all and the page
  reads ONE same-origin `/api/dashboard`. The GOES thumbnail is proxied via
  `/api/proxy/goes-latest.png` (the gallery returns an absolute `https://goes.rg2.io`
  URL → normalize to path, fetch via the internal `goes_base`); `/fm.mp3` plays from
  the already-TLS `icecast.rg2.io`. Tile sources: radio `.84/api/stack-state`
  (`streams[]` → FM freq + RDS title), scanner `.83:8081/api/status` + `/api/r2/state`
  (`mode`), GOES `.85:8095/api/goes/latest` (`age_sec`), weather `.84:8090/api/alert`
  (EAS) + HEAD `.87`, ADS-B `.86:8080/data/aircraft.json` (count + msg-rate delta),
  Icecast `.82:8000/status-json.xsl` (mounts + listeners). Backend bases are env-tunable
  (`/etc/dashboard/dashboard.env`, keep-if-absent). LIVE 2026-06-30: NPM host **#62**
  (built fresh, not cloned) + LE cert **#77** (empty-meta POST `/api/nginx/certificates`
  — note LE may transiently 500 "Service busy"; retry — then PUT `certificate_id` +
  `ssl_forced`; do NOT clone, which carries the source's cert).
- `fm.rg2.io` → **192.168.6.84:8092** (the fm-multi station grid, 2026-11-21). NPM host **89** / cert 177
  (issued in the NPM UI by Cloudflare DNS challenge — the HTTP challenge fails here: Let's Encrypt's
  secondary validators time out on port 80, and the API needs the Cloudflare token per request).
  advanced_config carries `proxy_buffering off; proxy_request_buffering off;`; `auth.json` proxies `/fm`
  (every `/fm*.mp3` mount) to the rack Icecast so the page plays its own origin. Only up in multi mode.
- `icecast.rg2.io` → 192.168.6.82:8000 (rack Icecast — all public audio). NPM host **39**;
  advanced_config carries `proxy_buffering off; proxy_request_buffering off;` (2026-10-20 —
  without it NPMplus bursts low-bitrate mounts in 5-12 s blocks and browsers stall) plus
  the radio-auth `X-authentik-*` strip. Keep both if you ever rebuild the host.
- `scanner.rg2.io` → 192.168.6.83:8080 (op25 console; legacy page is the
  data-complete one under single-receiver rx.py)
- `radio.rg2.io` → **192.168.6.84:8080** (V2 tuner API+UI on radio-compute — the
  Android app's radio backend; repointed here at the 2026-06-14 V2 cutover.
  **Do NOT clean up the Pi's sdr-tuner — it is the wxsat BACKEND.** wxsat is
  Pi-side (the scheduler needs the SDR), so the .84 tuner proxies every
  `/api/wxsat/*` call to the Pi via `WXSAT_UPSTREAM=http://radio.srvr:8080`
  (radio repo 2026-06-14). Keep the Pi sdr-tuner running.)
  **`radio.rg2.io/dash` is the unified whole-stack control surface** (2026-06-18,
  radio `unified-gui`): source tabs FM/AM/NOAA/P25/ATC over `/api/stack-state`;
  `/api/scanner/<path>` proxies scanner-api (.83) → one origin. NOAA/P25/ATC switch
  the single-tuner discone via the **R2-mode coordinator** (`r2-mode.sh` on .83 —
  stop-all → Pi source bounce → start; modes P25/ATC/ACARS/VDL2, **rests on the
  P25 default since 2026-10-02: 30-min auto-return unless latched** — NOAA retired from the discone 2026-07-11).
  `stack-state` reads `r2_role` from the coordinator (`.83 /api/r2/state`), NOT the
  mksafe-padded mounts (`/ems.mp3` + `/scanner-atc.mp3` stay published when idle).
  Extras: **live A/B antenna compare** (HF+ `/am-a.mp3` vs dx-R2/B `/am-b.mp3`,
  instant toggle; `am-compare-a/b.service`); **editable ATC presets**
  (`/var/lib/sdr-streams/atc_presets.json`); **ATC recording/scheduling** —
  `/api/atc-rec/*` + the `atc-rec` 1-min timer tunes ATC for a window, records
  `/scanner-atc.mp3` to `/var/lib/sdr-streams/atc-rec/`, returns to NOAA, prunes
  past N days (one recording at a time; preempts P25/NOAA). 🛠 debug window =
  live `/api/debug-log`. Headless `/dash` screenshots: chromium + puppeteer-core
  on codeserver.)
- `ems.rg2.io` → **192.168.6.83:8081** (scanner-api bridge — the Android
  app's scanner backend; deployed from the scanner repo). Also serves a human
  **EMS captions UI at `/`** (live caption + transcript log from
  scanner-transcribe, via `/api/transcribe` + `/api/transcript`); JSON service
  descriptor moved to `/api`. The page `/` is a **mode-centric scanner UI**
  (2026-06-30 redesign, scanner repo `v2/scanner_api.py` `CAPTIONS_HTML`): a
  `NOAA · default / P25 / ATC` segmented switcher reading `/api/r2/state` (active =
  green dot), with a per-mode panel — **NOAA** `/wx.mp3` player; **P25** live
  talkgroup (`/api/status`) + `/ems.mp3` player + a **running transcript**
  (`/api/transcript`, auto-scroll) + links to the full log and the op25 console
  (scanner.rg2.io sets X-Frame-Options, so it opens in a NEW TAB — NOT embeddable
  in an iframe; the dangling header link is still gone); **ATC** the amber-LCD airband tuner
  (`/api/monitor/{tune,stop}`). One click POSTs `/api/r2/mode {mode}` (P25/NOAA) or
  tunes (ATC) → `r2-mode.sh`, with a "switching ~15s" state. ATC/airband is one of
  the discone modes; stopping it leaves the R2 idle → back to P25 within a minute (r2-return, 2026-10-02). The retired per-freq
  `atc-listen@<freq>` / `/api/atc/*` path is GONE (superseded by `monitor.service`
  via the coordinator; the provisioner removes the old units). NEVER point it at
  the Pi's old scheduler — its MOSWIN job USB-resets the dongle.
- `wx.rg2.io` → **192.168.6.84:8090** (`wx-alert.service` on radio-compute — a
  NOAA Weather Radio page: `/wx.mp3` player + a live **SAME/EAS alert banner**.
  Decodes alerts off `/wx.mp3` (`ffmpeg | multimon-ng -a EAS`); on an alert fires
  a webhook (`HA_WEBHOOK_URL` in `wx-alert.env` → Home Assistant, for house
  speakers/push) + logs. **ALSO polls api.weather.gov** (`nws_poll_loop`, every
  `WX_NWS_POLL_SEC`=120s, point `WX_NWS_POINT`) for alerts ACTIVE over the home
  point, filtered to the active county set — this catches LONG-FUSE events that
  carry NO dedicated SAME tone on the NWR (heat/air-quality/some flood-wind; e.g.
  an Extreme Heat Warning has SAME eventCode `NWS`, so the audio decoder never
  hears it). NWS-sourced alerts are tagged `source:nws`, tier from NWS severity,
  and are **DISPLAY-ONLY (no webhook)** — the on-air SAME burst stays the house
  trigger; a still-valid SAME alert of ≥ tier wins ties. This is what flows the
  active alert to the dashboard weather tile (which reads `/api/alert`). NPM host
  created (clone of radio.rg2.io). DNS resolves
  via the `*.rg2.io` wildcard, but **needs a per-domain TLS cert** (cloned host
  serves radio.rg2.io's cert). `POST /api/test` injects a test alert. The HA
  webhook needs a non-default `User-Agent` — Cloudflare 403s `Python-urllib`.
  **Embedded into `weather.bobgardner.org`** (weewx 5 / Belchertown skin on
  `weather2.srvr` = 192.168.6.32, ssh `rgardner`): `tools/wx-embed.html` is the
  drop-in widget (top alert bar + minimal player, consumes `/api/alert` CORS).
  weewx gotcha — include the `.inc` with **`#include raw`** (else Cheetah parses
  the JS `$()` → "cannot find 'i'", report aborts), and weewx caches the compiled
  template by the parent `.tmpl` mtime, so after editing `touch` the `.tmpl` +
  `weectl report run`. Details: [[weather2-weewx-belchertown-wx-widget]] memory.)
- `w.rg2.io`, `p.rg2.io` → **192.168.6.87:80** (the weather2 Belchertown site on the
  **weather-compute** LXC — vmid 905, `modules/weather-compute`. The Pi Zero
  `weather2.srvr` still COLLECTS + uploads (Vantage DMPAFT only works over the local
  BT serial) and replicates its archive DB here via **Litestream**; this box runs
  report-only weewx (`weectl report run` Belchertown+Seasons on a 10-min timer, weewxd
  MASKED) + nginx + the local-webcam fetch (`weather-webcam.timer`). LIVE 2026-06-30.
  `weather.bobgardner.org` (Cloudflare tunnel) + NPM host 1 `bobgardner.org` are
  USER-managed repoints → .87. Gotchas: rack needs a real locale (`LANG=C` breaks the
  Belchertown MQTT live tiles) + TZ America/Chicago. Details:
  [[weather2-platform-fold-todo]] memory.)
- `goes.rg2.io` → **192.168.6.85:8095** (`goes-gallery.service` on the NEW
  **goes-archive** LXC — vmid 903, `modules/goes-archive`). Browsable GOES-19 HRIT
  gallery + `/api/goes/{latest,captures,image,space}`. The Pi `goes.srvr`
  (192.168.6.134, dedicated Pi 5) DECODES live (SatDump `goes_hrit`; GOES is
  geostationary so decode stays on the Pi — `modules/pi-goes`, goes.service
  keep-if-absent + 24h SD prune); the LXC rsync-PULLS the products (no --delete),
  keeps 7 days, and serves them. **`/api/goes/latest` is the weather2 headline** =
  Full Disk **cropped to a Cape box** (Clean Longwave IR, 24/7), falling back to a
  Mesoscale sector when one is fresh + local (scan-angle vs Cape from the sector's
  `projection_cfg`; needs cbor2). NPM host id 60 (built via the API — NPMplus
  rejects `access_list_id` on POST/PUT, so don't clone it in; cert 73 issued +
  attached, ssl_forced). `tools/goes-embed.html` is the weather2 widget (same
  `#include raw` + touch-.tmpl gotcha as wx). Details:
  [[goes-archive-integration]] memory.)
- `adsb.rg2.io` → **192.168.6.86:8080** (tar1090 on the NEW **adsb-feeder** LXC —
  vmid 904, `modules/adsb-feeder`). The standalone ADS-B Pi **p24** (192.168.6.141)
  is now DECODE-ONLY (`readsb` 1090 serial 00001090 + `dump978-fa` 978 serial
  00000001; `modules/pi-adsb`; SDR enumeration order REVERSED → select by serial)
  and ships Beast/UAT to the rack. The LXC runs the sdr-enthusiasts **ultrafeeder**
  3-container stack (ultrafeeder + piaware + fr24) as the single hub: aggregates,
  serves the map, fans out to FlightAware/FR24/ADSBx + MLAT, and re-serves Beast
  30005 + SBS 30003 for local consumers. Docker installed via **apt** (the LXC
  template has no curl). Secrets + receiver location in keep-if-absent
  `/etc/adsb-feeder/feeders.env` (NEVER committed; needs a global `UUID=` or
  ultrafeeder's MLAT stays disabled). darthsideous's old FR24 Docker retired;
  scoreboard.srvr (LED matrix, `flightradar.rg2.io`) still pulls p24:30003.
  **978 UAT gotchas (2026-07-19):** p24's `skyaware978.service` is
  `WantedBy=dump978-fa.service` (RETIRED unit) so reboots leave it dead —
  fixed live via `add-wants multi-user.target` (hand-state, not provisioned).
  FR24 UAT feeds under its OWN key (`FR24KEY_UAT`, can't reuse the ADSB key;
  radar id T-KCGI8); regenerate headless on .86 — `--signup --uat` one-shot
  container, but the wizard reads /dev/tty (pipe answers through
  `script -qec` and hold stdin open: EOF = infinite re-prompt spin). Scope
  feeders.env-change restarts with `compose up -d --no-deps <svc>`.
  Details: [[adsb-p24-platform-fold]] memory.)
- `ems.rg2.io` now serves the **V1-style amber-LCD tuner** at `/` (NFM/AM presets
  NOAA WX/Marine/EMS/KCGI-Tower-125.525/Memphis-Center, squelch, direct tune) →
  `/api/monitor/{tune,stop}` → `monitor.service` (NFM/AM on the R2 → `/scanner-atc.mp3`;
  stop → R2 idle → P25 within a minute (r2-return, 2026-10-02), no NOAA on the discone since 2026-07-11).
  Supersedes the per-freq `atc-listen@` template. (This is the ATC panel of the
  mode-centric UI — see the `ems.rg2.io` entry above.)
- `p25.rg2.io` → radio.srvr:8081 (the V1 scanner UI in READ-ONLY mode:
  /listen plays the live op25 feed with captions + the V1 archive pages.
  `SCANNER_UI_READONLY=true` makes it proxy the .83 bridge — it cannot
  reach the old scheduler. Created via tools/npm-proxy.py; note NPMplus
  cert API quirk: POST /api/nginx/certificates takes NO meta keys, and a
  cloned host serves the SOURCE's cert — issue a per-domain cert and PUT
  certificate_id after cloning.)
- `ais.rg2.io` → **192.168.6.83:8100** (AIS-catcher web UI/map on scanner-compute
  — STANDALONE 24/7 `ais.service` reading the **RTL v4** (serial `AIS001`) — MOVED
  2026-07-11 to the **attic Pi `radio.srvr`**, served via `rtltcp@rtl-v4-ais-attic`
  on `radio.srvr:1234` (registry `rtl-v4-ais-attic` present:true; ais.env
  AIS_INPUT_MODE=rtltcp, AIS_SOURCE_HOST=radio.srvr) at 1536k;
  161.975/162.025, community-feeding aiscatcher.org with the user's key + station
  coords. Config `/etc/scanner-compute/ais.env` (keep-if-absent; QUOTE every
  value — it is bash-SOURCED). NPM host 65 / cert 80. Debug: AIS at 0% CPU with
  the socket ESTAB = stalled — restart `rtltcp@rtl-v4-ais-attic` on radio.srvr,
  then `ais.service` (AIS-catcher does NOT reconnect rtl_tcp after a source bounce
  — a pi-acquisition re-apply restarts the rtltcp@, so restart ais.service after);
  verify flow by decoder CPU (~10%/core @1536k) or fresh AIVDM, never by
  "connected". Added 2026-07-04 (LXC 908 = `modules/indoor-acquisition`, the ONE
  sanctioned privileged container — USB passthrough; also hosts the **dedicated NOAA
  receiver** `NWR001` on the 162.5 whip → NBFM 162.550 → canonical **`/wx.mp3`**
  (`.84` `wx-test-stream` served, promoted from audition 2026-07-11; drives the
  `wx-alert` SAME→HA pipeline — watch the first real alert to confirm SAME decodes)).
- `acars.rg2.io` → **192.168.6.86:8342** (**ACARS Hub** — 4th container in the
  adsb-feeder compose: local ACARS display + history DB + tar1090 correlation.
  Ingests acarsdec JSON UDP :5550 from .83's `acars-on-r2` (r2-mode `acars` on
  the discone — 130.025/130.450/131.125/131.550 in one 2.5 Msps slice, station
  RG-KCGI-ACARS) and RELAYS upstream to airframes.io (`FEED=true`) — acarsdec
  has a single net output, the hub makes local-display + feeding coexist.
  acarsdec = airframesio fork built from the platform-patched
  `acarsdec-soapy.c` (vendored in modules/scanner-compute: forced TCP stream
  arg + retry on SoapyRemote's instant zero-reads — upstream dies on the first
  one). ALSO ingests **VDL Mode 2** (UDP :5555, `ENABLE_VDLM=external`) from
  .83's `vdl2-on-r2` — r2-mode **`vdl2`**: `vdl2_feed.py` polyphase-resamples
  the R2's 2.5M → 2.1M (dumpvdl2 REQUIRES a multiple of 105 kHz; bit-exact
  scipy upfirdn streaming, vendored in modules/scanner-compute) piped to
  `dumpvdl2 --iq-file - --sample-format S16_LE` (NB: help says S16LE, parser
  wants the underscore), 4 US channels around center 136.8125, station
  RG-KCGI-VDL2. VDL2 traffic ≈ 10x classic ACARS here. Discone coordinator
  menu = noaa/p25/atc/**acars**/**vdl2** (AIS left the rotation for its
  dedicated dongle 2026-07-04). NPM host 64 / cert 79.)
- `rf.rg2.io` → **192.168.6.92:8080** (the **rf-inventory** LXC — vmid 910,
  `modules/rf-inventory`. **LIVE 2026-07-09** (branch `feat/rf-inventory`, PR #18):
  NPM host **68** / LE cert **86** (built fresh via API, not cloned; SSL forced),
  GitHub write **deploy key id 156762594** generated ON the LXC at
  `/etc/rf-inventory/deploy_key` — `/api/commit` push to branch `rf-inventory`
  verified. A living RF-chain
  registry: a stdlib-Python `http.server` (`rf_inventory.py`) with a **Node-RED-
  style editor at `/`** (drag components, wire port-to-port, edit properties) and
  an **offline phone schematic at `/view`** (auto-rendered SVG, exported to
  `docs/rf-inventory.html`). Data lives in NEW **`terraform/registry/rf_inventory.json`**
  — antennas/LNAs/filters/splitters/hosts + the wires between them, the RF GRAPH
  that flat `devices.json` can't express (one antenna → splitter → two SDRs). SDR
  nodes REFERENCE a `devices.json` key; **devices.json is UNCHANGED** and the app
  flags **drift** both ways (present:true device with no node = unplaced; live node
  → absent/present:false device = stale; staged nodes excluded). `/api/commit`
  commits `rf_inventory.json` + the phone page and pushes to a **dedicated branch
  `rf-inventory`, NEVER main** via the deploy key (keep-if-absent — degrades to
  save-to-disk without it). Renderer is WYSIWYG off the editor node x/y; 14 unit
  tests. Seeded from the full current collection incl. the staged attic build-out.
  Design spec: `docs/superpowers/specs/2026-07-09-rf-inventory-design.md`.)
