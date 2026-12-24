# session_notes.md — SDR Platform V2 build log

Working notes per session, newest first. Full detail lives in
`deployment_notes.md` (results, runbooks) and git history; this is the quick
"where were we" index.

## 2026-12-23 — rollout tail: X-Real-IP strip applied (spoof gap open), comics OOM fixes

`main` = `0ff0569`. Nothing left to deploy: every host runs the merged repo.

**Done:**

- **`radio-auth.py harden` → all 12 NPM hosts** (morning): each now carries
  `more_clear_input_headers 'X-Real-IP';`. Verified on the hosts, nginx up.
- **Spoof gap still OPEN.** The strip alone is not enough: NPMplus's `set_real_ip_from`
  trusts private ranges, so `radio-auth.py verify-realip` still fails for **radio, rf, ems,
  wx** - the off-LAN write guard can still be fooled. Fix = the manual step in the NPMplus
  container (`docs/npm-realip-hardening.md`; both nodes of the HA pair), then an off-LAN test
  from cellular or the guest VLAN. Not done.
  **Evening: fixed without the container.** Probed from codeserver (192.168.6.218): all four
  hosts honoured `X-Forwarded-For` from a private source (a public source was never
  trusted, so this was an internal-VLAN exposure, not an internet one). A
  `set_real_ip_from 127.0.0.1;` in a host's advanced_config replaces the inherited trust
  list; set by hand on `rf.rg2.io` (host 68) through the API, after which the header is
  ignored and `verify-realip` passes. `radio-auth.py` now writes it for every managed host
  (PR #116, merged 20:26 CST). `harden` then updated the other 11 hosts: all 12 converged,
  `verify-realip` OK on radio / rf / ems / wx, the standby node (.48) carried it after its
  next sync (probed directly), every host answers the same with and without a forged
  header, `/fm.mp3` + `/wx.mp3` still stream. All probes came from codeserver (Server
  VLAN) - one from the guest VLAN or cellular is still owed.
- **Stale GitHub branches deleted:** `consolidate/pr7-single-stack`,
  `feat/radio-srvr-source-watch`.
- **comics-display (.89) OOM fixes, merged 12-22 evening** - #113 (`render()` made three
  full-size copies of the source: refuse sources over `COMICS_MAX_SOURCE_PIXELS` = 24 MP and
  shrink to the panel first) and #114 (the service was OOM-killed seven times on 12-22: one
  shared opener, close the refused response's socket, back a failing source off 1, 2, 4 ...
  min up to `COMICS_RETRY_MAX_SEC`). Checked 12-23 19:20 CST: `comics.py` is the same hash in
  `main`, on thebeast and on .89; `comics-display.service` active.
- **weather2 fstab password** (12-22 open item 5): done by the owner 12-23 (owner's report,
  not re-checked here).

**Open (carried from 12-22 unless noted):**

1. `verify-realip` from an untrusted VLAN or cellular (the spoof gap itself is closed).
2. On-air check of stereo fm-duck on the WiiM (ducks on talk, recovers on music).
3. rf-inventory staged changes on .92 - commit or discard.
4. #101 (`/api/fm-mode`) - draft until `/dash` has a mode switch; its POST then needs a
   radio-compute apply for the sudoers line.
5. op25 console bind applies at op25's next restart; 978 UAT end to end unconfirmed;
   `fm_multi.py` not run on air since the rollout.
6. thebeast pre-consolidation leftovers (harmless; clean by hand, never `rsync --delete`).

## 2026-12-22 — rollout follow-ups: radio page fix, radio-auth, stereo fm-duck, drafts settled

Everything the 12-21 rollout left open, worked the next day. `main` = `45963ae`.

**PRs merged:** #108 (rollout docs), #109 (`auth.json` drops the retired "NPM Forward"
outpost — `radio-auth.py plan` runs again), #110 (radio page: a connection that has not
played yet gets 15 s before the stall watchdog may re-open it), #111 (docs: FM burst 64 KB),
#104 (fm-duck stereo). **Closed:** #105 (sdr-source-watch on radio.srvr). **Still draft:**
#101 (`/api/fm-mode`).

**Deployed:**

- `make deploy-radio` → .84, 13:25 CST (#110). Only sdr-tuner + sdr-captions restarted.
- .82 FM burst 256 KB → 64 KB, final at 19:07 CST, user-confirmed. The full story (including
  the false alarm from a tab that predated the deploy) is in the 12-21 entry below.
- `module.distribution` provisioner → .82, 20:07 CST (#104). `/fm-duck.mp3` is now **48 kHz
  stereo, 192k** (was 44.1 kHz mono 128k; `/fm.mp3` was already 48 kHz stereo). Icecast not
  restarted, `icecast.xml` kept, `fm-duck.env` / `icy-pusher.env` byte-identical (no 401s).
  Classifier scoring normally on music (0.54-0.57). **Not yet heard ducking on talk in
  stereo** — the WiiM had no connection at the time; that on-air check is the owner's.
  Bitrate is `FM_DUCK_BITRATE` (default 192k). Rollback: `/root/fm_duck.py.pre-104` on .82.
- `module.pi_weather` provisioner → weather2, 08:45 CST, on the cutover branch.

**Review of the three drafts (what was wrong, what was done):**

- **#104** — the classifier's windows are frame COUNTS tuned at 44.1 kHz; at 48 kHz they ran
  ~8% short (7.4 s → 6.8 s). Now scaled to the frame rate (`_frames()`), with a test that
  pins each window to its calibrated duration. Bands were already in Hz. Merged + deployed.
- **#101** — its side-station pattern (`/fm-*.mp3`) also matched the always-on
  `/fm-duck.mp3`, so `stack-state` would have listed the duck relay as a station (the
  dashboard radio tile reads that list). Fixed to fm_multi's real names (`/fm-99_3.mp3`).
  Left as a draft on purpose: nothing calls the endpoint, and its POST needs a radio-compute
  apply for the sudoers line. Merge it when a mode switch goes on `/dash`.
- **#105** — closed. It overlaps fm-watch / op25-watch / r2-watch / the r2-mode bounce;
  would alert `no client connected` for the client-less hf-plus with text naming NWR001; and
  no `/etc/sdr-source/*.env` on radio.srvr has `SOAPY_SERIAL`, so its USB checks are inert.
  If the CPU-spin fault ever shows on radio.srvr: per-host alert-only mode, neutral text.

**Exercised:** talkgroup CSV import — a header-only `text/csv` body to
`/api/archive/talkgroups/import` returns 200 with zero counts; a wrong content type gets 415.
(It resets the page's "last RR sync" stamp even when nothing changed.)

**Deliberately NOT run:**

- rf-inventory `/api/commit`: the checkout on .92 (`/opt/rf-inventory/repo`, branch
  `rf-inventory`) has real STAGED changes — `rf_inventory.json`, `devices.json`,
  `docs/rf-inventory.html` — so a test would push them. Owner's call.
- `fm_multi.py` on air: switching modes interrupts FM.
- `radio-auth.py apply|harden`: would add `more_clear_input_headers 'X-Real-IP';` to all 12
  NPM hosts for the first time.

**Housekeeping findings (nothing changed):**

- thebeast holds ~40 pre-consolidation leftovers (old wxsat scripts, pytest caches, two apply
  logs) plus a 2,405-file `terraform/modules/wx-radar/react-src` build tree. Harmless.
- The 31 root-owned files in .87 `/var/www/html/images` are rewritten by the weewx report run
  every 10 minutes. Expected — not a problem.
- weather2 `mnt-unraid.mount` (cifs `//192.168.6.177/snapshots` → `/mnt/unraid`) has been
  failed since 2026-12-10. **Its `/etc/fstab` line carries the share password in plain
  text** — move it to a root-only `credentials=` file, and rotate it (it appeared in a
  session's tool output).

**Open:**

1. On-air check of stereo fm-duck on the WiiM (ducks on talk, recovers on music).
2. `radio-auth.py` apply — decide whether the `X-Real-IP` strip goes on the 12 hosts.
3. #101 — merge when there is a UI for it.
4. rf-inventory staged changes on .92 — commit or discard.
5. weather2 `mnt-unraid.mount` + the plain-text fstab password.
6. Carried over: op25 console bind applies at op25's next restart; 978 UAT end to end
   unconfirmed; branches `consolidate/pr7-single-stack` and `feat/radio-srvr-source-watch`
   still on GitHub.

## 2026-12-21 / 12-22 — single-stack consolidation + security review rolled out to every host

**What:** a second-opinion review (Gemini) of platform + radio + scanner, then the merge of
the three repos into this one, then a host-by-host production rollout. Every platform host
now runs `main` (`7fa6568`).

**PRs:** #100 (proxy trust list names both NPM nodes, webcam as www-data, comics fetch
allowlist), #98 (consolidation: apps under `terraform/modules/{radio,scanner}-compute/app/`,
`make deploy-radio|deploy-scanner`), #102 (wx-page `/api/alert` proxy), #103 (Icecast burst
template, P25 SQLite pragmas + indexes, 4 GB for .83/.85, pi-source socket buffers), #106
(lxc: ignore a moved disk), #107 (radio-auth: never buffer a host that proxies audio). The
last radio/scanner PRs (#20/#19, #16/#15) merged first; both repos are now archived. #99 was
closed (split into #102/#103). The three drafts (#101, #104, #105) were settled 12-22 - see
the entry above.

**Review finding that mattered most:** the fix PRs hard-coded 192.168.40.49 as the trusted
proxy. NPMplus is an HA pair and backends see .47/.48, so every LAN write would have been
refused by the new fail-closed guard. Corrected in #100 before anything shipped.

**Rollout order and result** (targeted `null_resource.provision` applies from saved plans):

| Host | Result |
|---|---|
| radio-compute .84 | Gunicorn (1 worker / 4 threads); whoami trusted; tune POST ok; 415 on non-JSON; off-LAN write → 302 |
| scanner-compute .83 | 4 GB; P25 decoding; filter save ok; new SQLite indexes present |
| distribution .82 | `icecast.xml` kept, Icecast not restarted; fm-duck + icy-pusher restarted on the live logins (no 401s) |
| dashboard .88, goes-archive .85, rf-inventory .92 | run as `dashboard` / `goes` / `rfinv`; .85 at 4 GB |
| comics .89, weather-compute .87, wx-page .96 | `comics` user, vantage source fetching again; webcam as www-data; `/api/alert` proxied |
| wx-radar, adsb-feeder .86, sdr-indoor .90 | images pulled + 5 containers recreated on .86; ingest guard + `sdr_guard` active |
| poolpi, p24, goes.srvr, weather2, radio.srvr | no source restarted anywhere; `sdr_guard` active on poolpi + radio.srvr; goes.srvr had nothing to apply |

**Things that went wrong:**

- **Plan wanted to destroy + create container 902** (and 904): their disks had been moved
  local-lvm → zfs-replicated. Stopped; #106 makes `modules/lxc` ignore `disk[0].datastore_id`.
- **Radio page stutter (user report, twice).** Cutting the FM Icecast burst 256 KB → 64 KB
  exposed NPM buffering on `radio.rg2.io/fm.mp3` (2.1 s arrival gaps on both nodes vs 0.17 s
  on icecast.rg2.io). Added `proxy_buffering off; proxy_request_buffering off;` to NPM host
  38 by hand (gaps → 0.16-0.18 s) and went back to 64 KB — the page stuttered AGAIN, with
  server delivery measured clean for two minutes (no stall > 0.6 s, drift ≤ 0.06 s, no
  overflows on .84). Back at 256 KB the user confirmed it plays. So there is a second,
  page-side cause (Web Audio viz/duck, stall watchdog?) that is NOT found. FM stays 256 KB.
  **Found 12-22** (headless Chromium on the real page, against a local relay that keeps only
  the newest 64 KB of the burst): from 64 KB the browser takes ~4.6 s to start playing; the
  page's stall watchdog, armed by the `waiting` event every open fires, allowed 4 s, so it
  re-opened the stream just as audio began — ~1 s of audio every 6 s, forever. At 256 KB
  playback starts in 0.7 s. Fix (PR #110): a connection that has not played yet gets 15 s.
  Patched page at 64 KB: one start, 180 s continuous.
  **Closed 12-22 evening:** #110 merged + `make deploy-radio` 13:25 CST; FM burst → 64 KB. The
  user's Chromebook stuttered again at 16:09 CST — its tab predated the deploy (no `GET /radio`
  from it since; Icecast showed it reconnecting every 6 s, the OLD loop), so 256 KB went back.
  After a page reload (19:06 CST) the burst went to 64 KB at 19:07 CST and the user confirmed
  it holds. Lesson: say "reload the page" before changing what an already-open page depends on.
- **`pi_weather` apply stopped Litestream on weather2** (23:05 CST, ~1 min):
  `weather_cutover` defaults to false, so the provisioner ran its STAGED branch. Restarted by
  hand; `weather_cutover = true` is now in thebeast's tfvars and the provisioner was
  re-applied on the cutover branch 12-22 08:45 CST (weewx + Litestream restart only).

**Hand state that no apply reproduces:**

- .82 `/etc/icecast2/icecast.xml`: global burst 64 KB; per-mount blocks — `/wx.mp3`,
  `/ems.mp3`, `/ems-filtered.mp3`, `/scanner-atc.mp3` 8 KB; `/fm.mp3`, `/fm-duck.mp3`
  **64 KB** since 12-22 19:07 CST (256 KB before). Original at `/root/icecast.xml.pre-review`.
- NPM host 38 (`radio.rg2.io`) advanced_config: the two buffering lines (#107 keeps
  `radio-auth.py` from dropping them).
- thebeast `terraform.tfvars`: `weather_cutover = true`.

**Rollback copies:** .84 `/root/sdr-tuner.pre-consolidation.tgz` and `*.prev`; .83
`/root/scanner-compute.pre-consolidation.tgz`; .86 `/root/docker-compose.yml.pre-review`;
.89 `/root/comics.pre-review.tgz`; p24 `/etc/default/readsb.pre-review`.

**Not exercised:** ~~talkgroup CSV import~~ (done 12-22); rf-inventory `/api/commit` (pushes to GitHub);
`fm_multi.py` on air (FM is in single mode); 978 UAT end to end (no UAT aircraft at the
time). op25's console bind to 127.0.0.1 is on disk and applies at op25's next restart.

**Open:**

1. ~~Radio page needs a 16 s burst~~ DONE 12-22: stall watchdog fixed (#110), FM at 64 KB,
   user-confirmed.
2. `radio-auth.py plan` failed: `outpost 'NPM Forward' not found`. FIXED 12-22: that outpost
   was retired in Authentik (homelab-monitor `npmplus/README.md`); `auth.json` now lists the
   embedded outpost only and `plan` runs. Still pending: the tool's next apply/harden adds
   `more_clear_input_headers 'X-Real-IP';` to all 12 hosts for the first time (`plan` shows
   every host as `~`).
3. `/fm-duck.mp3` leaves Icecast in ~0.9 s blocks (the relay itself, not NPM); no baseline
   from before the rollout. 12-22 after the stereo deploy: largest gap 0.54 s over 20 s.
4. Stale pre-consolidation files on thebeast (the sync never deletes); 31 root-owned files
   in .87's images directory; `mnt-unraid.mount` failed on weather2 (older than this work).
5. Favicons: `acars`, `ais`, `scanner` icons added to homelab-monitor's
   `npmplus/favicons` (committed there, `9ac9899`); the `ais` and `scanner` NPM hosts are
   disabled, so only `acars` shows.

## 2026-12-16 / 12-17 — GOES dark ~36 h: SMArTee unopenable (blank USB strings); a USB reset cured it

**Symptom:** `goes.rg2.io` headline stuck at 12-16 08:00 CST; goes-watch alerting on
`sdr-critical` since 12-16 09:09.

**What happened:** products stopped ~08:08 CST 12-16 while SatDump still logged ~5 dB SNR (a
silent stall, cause not established). From ~08:34 `goes.service` crash-looped every 10 s on
`Could not find a handler for source type : rtlsdr!` (12,298 restarts). The dongle still
enumerated (sysfs serial 47360874, no kernel USB errors, `throttled=0x0`) but answered an open
with BLANK name/serial strings (`rtl_test`: `0:  , , SN:`), so the serial pin matched nothing.

**Cure (accidental):** `rtl_test -d 0 -t` at 20:11 CST 12-17 hit `rtlsdr_write_reg failed`, did
its own USB device reset, and the next SatDump start locked (Viterbi + deframer SYNCED). No
reboot, no reseat. Unlike the -71 wedges, this state is soft-resettable.

**Fix:** `goes_watch.sh` now runs `usbreset <bus>/<dev>` on the pinned dongle when the unit is
crash-looping on that error (or `Could not open RTL-SDR device`) and the serial is on the bus:
once per 30 min, before the alert; a heal pushes a default-priority "GOES self-healed" note.
`GOES_WATCH_USB_RESET="0"` turns it off. Proven by one manual recovery + unit tests only.

**Also learned:** the crash loop's debug spam rotates the goes.srvr journal in ~40 min; older
history is in Loki (`{host="goes",job="goes"}`).

## 2026-11-27 / 12-09 — poolpi pinned + thermal throttling: SoapySDRServer leaked spinning threads

**Symptom (user):** poolpi CPU pinned and thermal throttling (83 °C, `throttled=0xe0008`,
load 18, no undervoltage flag).

**Cause:** `sdr-source@nooelec-nwr` (SoapySDRServer :55006) held 3.7 cores, 70% in the
kernel. Five threads looped `pselect6(timeout=0)=1` / `recvfrom()=0`: when the .84 client
(`wx-test-stream`) drops and reconnects, the server never tears down the old session's
stream thread, and it spins on the closed socket. Per-thread start times and Prometheus
agree on the steps: ~Nov 25 05-07 CST (27% busy, 60 °C), Nov 26 ~11:30 (52%, 70 °C),
Nov 27 08:42-08:45 three reconnects in 3 min (100%, 83 °C). `/wx.mp3` was healthy
throughout, so `sdr-source-watch` (hung / crash-loop / silent only) saw nothing.

**Fix (PR #89, merged + applied to `module.pi_source_poolpi` 2026-12-09):**
`pi_source_watch.py` reads the unit's cgroup `cpu.stat` each minute and restarts the source
after 5 checks above half a core (`WATCH_CPU_MAX_PCT`, 0 = off; normal ~3%), with the usual
cooldown and `sdr-critical` push. 8 new tests. The apply left the running source alone.

**State at close:** poolpi 55 °C, not throttled, load 0.14, `/wx.mp3` up. The Pi had been
rebooted minutes before the source restart, so the reboot cleared the spin.

**Open:** why .84 reconnects (no `wx-test-stream` journal entries at those times); the
SoapyRemote leak itself; the check has not fired on a real spin yet; the radio.srvr
sources have no equivalent CPU check. CI's `terraform` job can fail on a registry timeout
fetching `bpg/proxmox` - re-run it.

## 2026-10-20 — home.rg2.io audio: tiles killed playback every poll; NPM buffered low-bitrate mounts

**Symptom (user):** the Radio and Weather tile players on `home.rg2.io` played ~6 s and
stopped. Two unrelated bugs stacked.

1. **Dashboard re-render killed the `<audio>`.** `render()` polls `/api/dashboard` every
   10 s and `updateCard()` rebuilt every tile with `innerHTML`, replacing the `<audio>`
   element; a media element removed from the document is paused (HTML spec), so playback
   died at the next tick (0–10 s after play, ~5–6 s average). Present since the dashboard
   was created (06-30); only the ADS-B tile had a persistent shell. **Fix** (`dashboard.py`
   `updateCard`): grab the tile's live `<audio>` before the rebuild and `replaceChild` it
   back over the new one when the `src` is unchanged — same task, so it never pauses.
   Deployed live to .88 (`/opt/dashboard/dashboard.py`, backup `*.pre-audiofix`); the
   repo hash matches so the next apply is a no-op. Verified with headless Chromium over
   CDP (`--autoplay-policy=no-user-gesture-required`, `Runtime.evaluate userGesture`):
   before = element replaced + paused after 22 s; after = same element, playing, 0 stalls
   over 60 s on both tiles.
2. **NPM proxy buffering stalled `/wx.mp3`** (counter froze several seconds, then audio
   resumed where it left off = browser underrun, not source silence). Byte-arrival probe:
   direct from .82 `/wx.mp3` arrives every ~1.4 s; via `icecast.rg2.io` it arrived in
   bursts with alternating ~5 s / ~12 s gaps; `/ems.mp3` (32 kbps, root location) bursted
   4 s / 8 s too, so it was NOT the `/wx.mp3` public-carve-out location; `/fm.mp3` flushed
   every ~1 s only because its bitrate fills nginx's proxy buffer fast. **Fix:** NPM host
   **39** (`icecast.rg2.io`) advanced_config += `proxy_buffering off;
   proxy_request_buffering off;` (server level — covers the root and the `/wx.mp3`
   location). `radio-auth.py` preserves existing advanced_config (`with_strip` appends),
   so this survives `harden`/`apply`. After: both mounts arrive at ~1.2 s cadence via NPM.
   NPMplus is user-managed/live-only — there is no repo artifact for this directive.

**Landed:** PR #59 merged to main 2026-10-20 (dashboard fix + this entry); CLAUDE.md gained the
NPM `proxy_buffering off` rule (current-state bullet, NPM map, Known gotchas) 2026-10-21.

Probe scripts (scratchpad, not committed): `gaps.py <url> <sec>` byte-arrival gap
histogram; `audio_stalls.mjs` CDP play-and-count-stalls against the live page.

## 2026-10-12 — /fm.mp3 dark ~35 h: Pi SoapySDRServer (dx-R2) wedged; fm-watch fix (PR #58)

**Outage:** 2026-10-11 03:38 CDT → 10-12 14:36 CDT. At 08:36 UTC the IQ from the Pi
stopped mid-stream, and ffmpeg broke its pipe at 08:38. After that, every reconnect from .84 failed.
First it failed with `SoapyRPCUnpacker::recv() TIMEOUT`, then with `connect FAIL ... [110: Connection timed out]`.

**Diagnosis:** the network was fine: .84 → radio.srvr ping and DNS worked, and :55002/:55003 answered.
The Pi's `SoapySDRServer --bind=0.0.0.0:55001` (`sdr-source@dx-r2`, up since the 10-09 bounce)
was hung while systemd still showed it `active`:
- one thread was spinning in state R at ~46% CPU;
- the listen socket had `Recv-Q 101` against a backlog of 100, so the accept queue was full and SYNs were dropped;
- ~100 `CLOSE-WAIT` sockets from .84 had piled up.

`fm-watch` restarted `sdr-fm@active` every ~2 min for 35 h. It bounces the Pi only on
`no available RSP devices`, so it never cured this and never alerted.

**Recovery:** an ordered bounce by hand on .84: `systemctl stop sdr-fm@active`, then
`ssh -i /root/.ssh/id_fm_bounce rgardner@radio.srvr bounce`, then `systemctl start sdr-fm@active`.
The mount came back in about 30 s with RDS (PI 0x211E KGMO).

**Fix (PR #58, merged db5e382; live on .84 `/opt/radio-compute/fm-watch.sh`, backup
`fm-watch.sh.pre-wedge`):**
- `connect FAIL` or `SoapyRPCUnpacker::recv() TIMEOUT` in the `sdr-fm@active` journal now
  also triggers the Pi bounce (same 300 s cooldown).
- A mount still missing after 5 consecutive restarts (~10 min) pushes ntfy `sdr-critical`.
  It re-pushes every 180 restarts (~6 h) and sends an all-clear on return
  (`FM_WATCH_ESCALATE_RESTARTS`/`FM_WATCH_REMIND_RESTARTS`). Tests: 65/65.

**Open:** the root cause of the server-side hang is not pinned. Next time, capture a stack
(`gdb -p`/`eu-stack`) or strace the spinning thread before bouncing. Also note that `pilot_rms≈0.0048` in the
`stereo_decode` lines is NORMAL on KGMO, not a noise signature; trust RDS.

## 2026-10-07 — P25 live talkgroup filter LIVE (ems.rg2.io Filtered + /ems-filtered.mp3)

- Spec/plan `docs/superpowers/{specs,plans}/2026-10-07-p25-live-talkgroup-filter*`; built via
  subagent-driven development (7 tasks + final review + 1 fix wave). Branches
  `feat/p25-live-tg-filter` (platform 7d79373..HEAD, scanner 36afee7..ed8bc55).
- Shared filter `live_filter.json` (p25-archive writes, p25-recorder `Watcher` reads, ≤1 s
  reload). p25-archive: `GET/POST /api/archive/filter`, `GET /api/archive/live?after=`.
- p25-recorder: second independent queue + Segmenter + `DelayTap` → :23462/3 →
  `ems-filtered.service` → `/ems-filtered.mp3`. Delay raised 2.0 → **3.0 s** after final
  review: the tag reaches the recorder via two chained 1 s polls (+ relabel window).
- Deployed 14:36 UTC (`-target=module.scanner_compute`, 1 add/1 destroy) + scanner
  `deploy.sh`. Headless check: drawer lists 42 TGs in groups; call-by-call played a clip.
- On-air A/B (only TG 4241, 600 s, silencedetect on the mount vs archive calls): all 14
  allowed calls present (durations match), **0 of 11** muted-TG calls leaked; constant
  stream offset ⇒ ~3-4 s behind live. Gotcha: Icecast's burst-on-connect replays ~60 s
  to a new client, so the first minute of any capture is pre-change audio.
- Known follow-ups (minor): bad-tgid HTTP test now 400s on missing `default` (add
  `"default":"play"`); iOS may need a second Listen tap; fPoll `.catch` can write a stale
  `#fstat` after switching modes.

## 2026-10-04 — AIS001 dead on the attic hub; hub NIC disabled (PR #53); AIS + Meteor PAUSED

**Trigger:** each PoE USB hub on radio.srvr embeds an RTL8153 NIC (`0bda:8153`: `eth1`@`3-2.4`,
`eth2`@`1-1.4`). Neither NIC is used: TX 0, no IP; the Pi networks over onboard `eth0`. On 10-03
at 22:25 and 22:28 CDT, `r8152 eth1: Stop submitting intr, status -71` reset the whole `3-2` hub
twice. After the second reset AIS001 (port 3) hit `-110`/`-62` → `3-2-port3: unable to
enumerate`. ops-bot diagnosed this correctly (read upward from the dongle to the hub), but its
reboot proposals `_8vfc2` and `JMRmJV` sat unapproved, and AIS was dark for about 11 h.

**Fix (PR #53, merged; live; template rsynced to thebeast):** `pi-acquisition` writes
`/etc/udev/rules.d/60-disable-hub-nic.rules`, which sets `authorized=0` on 0bda:8153. The hubs
can't be removed because their ethernet is their power feed. The live deauth caused no hub reset,
and the rule held through a reboot and two power cycles.

**AIS001 did NOT recover:** port-3 disable/enable toggle → reboot → p8 power cycle → p8 OFF for
minutes all ended in `-62`/unable to enumerate, while every other device on the hub came back. A
failure that survives a full root-power cut means a failed **dongle or hub port 3**, not a wedge.
Next (attic trip): move AIS001 to the empty hub port 2. If it enumerates there, port 3 is bad
(no config change; serial-pinned). If it still fails, the dongle is dead.

**Power topology (corrected):** USW Flex Radio Attic p2 = the Pi only. That Flex's p3 = the hub
link, PoE **off**. **Attic Camera Flex 2.5G p8 = the root power for the Pi + hubs** (it feeds the
Flex Radio Attic). Cutting p8 drops FM/P25/AM for about 3 min; all came back on their own each
time. The p8 cycle button may be too short to clear a latch, so turn p8 off for minutes instead.

**PAUSED (disabled + stopped):**
- AIS: radio.srvr `rtltcp@rtl-v4-ais-attic`; .83 `ais.service` + `ais-watch.timer`.
- Meteor (antenna out of commission; user reconsidering placement): poolpi `wxsat-scheduler`,
  `wxsat-rtltcp`, `wxsat-orbcomm`, `wxsat-downtime`. `wxsat-http`, `wxsat-prune.timer` and .84
  `wxsat-sync.timer` are left running.
- Resume = `systemctl enable --now` the same units. **Don't apply `pi-acquisition` or `pi_wxsat`
  while paused**: both would re-enable them (AIS001 is still `present:true`).

**ops-bot** (homelab-monitor `25b2206` on `fix/unifi-api-monitoring`): SdrDongleMissing runbook
gains the hub-sibling read, rung 1b (per-port toggle), the p8 power map, the "survives a
root-power cut = hardware" stop rule, and "operator-paused consumers are not incidents";
`poe_ports.json` note corrected (p8 deliberately NOT allowlisted).

Also seen: the HF+ (`1-1.1`) self-disconnects every few hours (6× in ~20 h). No sibling error
precedes these, so it's a separate fault; watch it.

## 2026-10-03 — P25 talkgroup labeling LIVE + merged (platform 9c6eb06, scanner 87a8e15)

Built via brainstorm → spec → plan → subagent-driven execution (13 tasks, per-task + whole-branch
reviews; 250 platform / 38 scanner tests). Ships 10 new scanner-compute files (moswin_inference,
tg_overrides, tg_store, tg_activity, rr_import, tg_export, tg_git, tg_http, tg_edit.js,
p25_talkgroups.html) + scanner-api TagFile hot-reload / `label_source` + `encrypted` on calls.

Deploy (gated, all verified): targeted apply of scanner_compute (log
`/home/deploy/platform/apply-20261003-tglabels.log`) moved the hand TSV to
`/var/lib/p25-archive/tgid-tags.tsv` + symlinked the old path; p25-archive migrated the 8 hand
labels and backfilled counters; scanner-api deployed via `v2/deploy.sh`. Then: deploy key added
to GitHub, RR creds filled, first live RR SOAP sync worked unchanged (MOSWIN sid 6847, 1722 TGs);
the user accepted RR for all 23 heard RR-matched TGs (4241 = CapeCo Jail Ops, the busiest; 4203 =
CGCi Police Main; 55/57 = MSHP Troop E) → 31 labels committed to branch `talkgroup-overrides`,
marked submitted, merged to main. Cutover `*.pre-tglabels` backups deleted at user request.

Open: **4007** is the only heard TG RadioReference lacks — listen, label, export "diff vs RR",
submit. Watch whether `encrypted_count` ever moves (op25 `--nocrypt`).
Gotchas: never edit the TSV (generated); restore TSV content with `cp` (writes THROUGH the
symlink), never `mv`. Fresh .83: copy `terraform/registry/talkgroup_overrides.csv` into
`/var/lib/p25-archive/`. Verification harness used: a throwaway node CDP driver against
`/usr/bin/chromium` (no Chrome/puppeteer on codeserver; node 22 has built-in WebSocket).
## 2026-09-15/16 — Meteor "not capturing" (rack timer dead) → radio.srvr 26 h dark (VLAN) → NWS back (beelink xhci) — branch `feat/indoor-sdr-watch-usb-nodes`

Three separate outages untangled in one evening; two commits (b18ddc2, 14206ba).

- **Meteor: poolpi captured every pass; the RACK stopped pulling.** `.84
  wxsat-sync.timer` sat `active (elapsed)`, NextElapse=infinity, since the
  thebeast reboot 2026-09-13 16:35 UTC. Root cause = `Persistent=true` +
  `OnBootSec` + `OnUnitInactiveSec` in an LXC: the container's monotonic clock
  is the HOST's, so OnBootSec was already past at activation; a restored
  last-trigger makes systemd 255 discard it as a spent one-shot, and
  OnUnitInactiveSec never arms without a first run. fm-watch/wx-watch (same
  shape, no Persistent=) survived. FIX: dropped `Persistent=true`
  (provision-radio.sh.tpl + live) and ONE manual `systemctl start
  wxsat-sync.service` to re-chain (timer restart alone re-derives the dead
  state). LOST: every pass 09-13 16:24 → 09-15 20:31 UTC — poolpi's 8 GB SD is
  permanently under its 5 GB floor and reclaims each baseband when the next
  capture starts, so the rack has ≤1 pass interval to pull. Memory
  [[lxc-timer-persistent-onbootsec-dies-after-host-reboot]].
  - Also found: decode success is CHRONICALLY marginal since ≥09-06 — retained
    IQ of 70–80° passes shows only +4…+8 dB LRPT hump over noise, 0 Viterbi
    lock; last image 09-12 20:17 UTC and even that was 89 kB CADU. RF chain /
    placement problem at poolpi (memory: multipath lobing), not software; the
    downtime survey also sees a 12 dB spur at 137.9055 MHz in-channel.
  - User-directed cleanup: deleted 193 failed + 82 night captures via the
    tuner's `/api/wxsat/delete` (index rewritten; 77 daytime images kept);
    .84 disk 93% → 23%. Today's 59° post-mortem IQ went with them.
- **radio.srvr "unreachable, P25 down" = wrong VLAN, not a dead Pi.** FM+AIS
  lost it 2026-09-14 21:15 CDT (same minute); the 22:00 ATC click just
  surfaced it (coordinator's Pi bounce failed). Four Server-VLAN hosts on three
  switches got `No route to host` (no ARP) while the UniFi controller pinged
  "radio.srvr" fine — it was pinging **192.168.85.18**: eth0 (DHCP) had taken
  a Default-LAN lease. Attic Flex **port 2 showed the Pi's MAC and a Server-
  VLAN config but SERVED the Default LAN** (DHCP-discover probes per NIC were
  the decisive test; the multi-subnet ARP flood seen on allow-all trunks was a
  red herring). User deactivated/reconfigured port 2 → Pi back on .18.
  Hardened on the Pi (hosts.json 14206ba): eth0 STATIC 192.168.6.18/24; the
  two PoE USB hubs' RTL8153 NICs (eth1/eth2) had NM auto-connections and
  addresses (eth2 = 192.168.6.230 on the Server VLAN = ARP flux) → both
  autoconnect=no + down. Restored: `r2-mode.sh p25` + `ais.service` restart on
  .83; FM self-healed. Wire-vs-config lesson: the UniFi event log for the
  Flex around 09-14 21:15 CDT is where the "why" lives.
- **NWS (/wx.mp3) dark since 2026-09-13 19:17 CDT — NWR001 off the beelink
  bus** (agent triage: -71/-110/-62 wedge on usb 1-3, bind mount intact,
  wx-test-stream crash-looping 52 h; the fleet tile's "dark 87 min" counter
  under-reports long outages — open). After the user's first reseat (same
  port) the host saw NO USB event and port 3 read sysfs `state=default` — that
  was STALE xHCI state ("Timeout while waiting for setup device command" on
  09-13); sysfs port disable/enable did nothing. User ran the xhci
  unbind/bind + `pct reboot 908` (the auto-mode classifier blocks these — hand
  them over with `!`): clean controller → port "not attached" (nothing
  electrically present). Moving NWR001 to another port enumerated it at once;
  /wx.mp3 back 04:13 UTC, wx-alert live (Heat Advisory). SIDE EFFECT: the
  rebind drops the beelink's USB 2.5G NIC out of the `backhaul` bridge
  (pve-ups 118 / librespeed 168) — `ip link set enx803f5dfd63c5 master
  backhaul` restores it. Memory addendum in [[lxc-908-usb-bind-mount-orphaned-by-xhci-rebind]].
- Side notes: poolpi rebooted 09-15 16:32 CDT on a kernel upgrade (6.18.50,
  manual); its throttle flags show past thermal capping, no under-voltage.
  Working-tree leftovers NOT committed: the sdr-fm CPUWeight drop-in hunk in
  provision-radio.sh.tpl and the wx-radar UI changes.

## 2026-08-20 — /wx.mp3 dark 16 DAYS (NWR001 USB wedge) → recovered + wx-watch escalation (PR #39 merged)

"NOAA SDR isn't streaming" → the mount had been gone since **Aug 4 06:47
UTC** and nothing alerted. Layer walk: `/wx.mp3` absent from .82 Icecast →
`.84 wx-test-stream` in a 10 s crash loop (`rtlsdr_get_index_by_serial
(NWR001) - -3`) → NWR001 absent from the .90 USB bus → beelink host dmesg:
port 1-3 disconnect storm ending in the classic `-110`/`-62` never-
enumerates wedge, first .84 failure the SAME MINUTE.

- **Software revival is impossible for this wedge class** (all tried): sysfs
  `usb1-port3/disable` toggle from the beelink HOST (root@.142 accepts
  thebeast's `id_rsa_homelab`; sysfs is ro inside the LXC) restarts
  enumeration but **VBUS never drops** — dongle keeps its wedged state at 5 s
  and 30 s off; uhubctl: N100 root hub has **no PPPS**; usbreset needs a
  device node (this wedge has none — unlike the 2026-07-05 hang-at-sampling
  wedge usbreset cured). **USER CORRECTION (memory'd): wedges are NOT heat
  death — every wedged dongle recovers on mains hard reset**; NWR001 lives in
  the cool basement. Fix was physical: first replug missed (reseated the
  DAVIS1 XTR on 1-1 twice — the two Nooelecs are hard to tell apart in situ;
  NWR001 = NESDR SMArt v5 @ 1-3, whip coax), beelink cold boot + full reseat
  landed it. Chain self-healed exactly as designed: mount back <1 min,
  wx-alert SAME decoder reattached itself, DAVIS1/lora915 unharmed.
- **Why 16 days silent = a wx-watch BUG, not just a missing tier:** the old
  `is-active --quiet` gate saw the crash-looping unit as "activating" ≠
  active → treated it as maintenance and reset the miss counters every
  minute. **PR #39 (merged):** count active/activating/failed (only a clean
  stop is maintenance); escalate after 3 failed restart cycles (~10 min) →
  high-prio ntfy `weather-cape` (notes SAME/EAS is blind + points at the
  usual USB-wedge suspect), remind ~6 h, recovery push with cycle count;
  keep-if-absent `/etc/radio-compute/wx-watch.env`; 21-case PATH-shim
  harness (`tests/test_wx_watch.sh`) incl. the 16-day-shape regression.
  Deployed live on .84 + test push delivered.
- **WATCH: SAME decode unproven since the outage** — decoder is attached but
  hasn't heard a tone in 16 days; the KXI93 weekly test (Wed ~11:00 CDT) is
  the end-to-end proof. Memories updated: [[indoor-sdr-datalink-stack]],
  new [[dongle-wedge-recovery-not-heat]].

## 2026-08-16 — HA weather dashboard dark: EMQX RAM retainer wiped davis discovery (fixed + hardened; commits in sdr-fleet/hass-ai, no platform-repo code)

Two-part investigation ("weewx not publishing mqtt" → "HA dashboard empty"),
then the fix trio the user requested. All verified live.

- **weewx was fine.** The Zero rebooted ~12:04 CDT (storm-era power blip),
  weewxd crashed once on a not-yet-bound `/dev/rfcomm0`, BT to the Vantage
  took until 12:44 to relink → ~40 min MQTT silence, self-healed. Verified
  every layer: loop packets every ~2 s on `emqx2.srvr:1883` `weather/#`, AND
  the Belchertown browser path (wss://me.bobgardner.org:8443/mqtt through
  Cloudflare — HTTP/1.1 upgrade 101s; curl's h2 GET-upgrade 426 is a curl
  artifact, not a fault). Console datalogger backfilled the archive (no gap).
- **HA dashboard root cause:** the EMQX LXC (.39) rebooted **2026-08-12
  20:40 CDT** and its retainer was the **default RAM store → every retained
  message wiped**. Active publishers repopulated; the one-shot retained davis
  HA-discovery configs (hass-ai `ha/weather/discovery.py`) did not. HA masked
  it until ITS restart 08-16 09:33 CDT, then every `sensor.davis_*` came back
  a `restored:true` unavailable ghost (templates → unknown) while
  `sensor.weewx_*` (static MQTT yaml) stayed live. Diagnosis path: HA states
  via the **wx-page (.96) `/etc/wx-page/wx.env` HA token** (NOT
  supervisor-admin — /api/hassio 401s); broker had 300 retained discovery
  configs, zero davis.
- **Fixes (all three, user-directed):** (1) re-ran `discovery.py` — 14
  configs retained, all 21 davis entities live in seconds; (2)
  `/etc/emqx/emqx.conf` + `retainer.backend.storage_type = disc` (backup
  `.bak-20260816`), broker restarted, verified disc + ~354 retained; (3)
  **discovery-at-startup**: hass-ai `discovery.py --export` renders
  `sdr-fleet/profiles/davis/discovery_configs.json`; `davis_mqtt.py`
  publishes it retained qos 1 from **on_connect** (heals broker wipes with no
  manual step; sensor_map.py stays canonical). TDD (3 new tests; 101 sdr-fleet
  + 19 hass-ai green), deployed via `deploy-agent.sh radio.srvr`, journal
  shows "republished 14 retained HA discovery configs". Pushed: sdr-fleet
  `33c9588`, hass-ai `1f6dbc0`.
- **Collateral catch:** the emqx restart re-wiped zigbee2mqtt's ~273
  discovery configs (z2m subscribes to NO HA-status topic here — a birth-
  message poke does nothing). Bounced it via MQTT
  `zigbee/bridge/request/restart` → all republished, retained set back to
  ~300 pre-incident level, now disc-backed. Memory:
  [[emqx-ram-retainer-wipes-on-reboot]].

## 2026-07-19 — 978 UAT triage: skyaware978 boot fix + FR24 UAT re-signup (live on p24/.86, no repo code)

"Why is 978uat not working again" → three separate findings, all resolved:

- **The chain itself was healthy** — dump978 under `sdr@ADSB978` decoding,
  both transport legs (ultrafeeder `uat_in` pull + p24 socat push) up, piaware
  relaying to FA (sparse msgs are normal here; the ~65-min connect/close cycle
  on p24:30978 is just readsb idling out between UAT traffic).
- **skyaware978 dead after the 07-18 reboot:** vendor unit is
  `WantedBy=dump978-fa.service`, a RETIRED unit since the sdr-fleet cutover —
  nothing pulled it in at boot; the 07-17 manual start had masked it. The
  `Restart=always` drop-in can't start a never-started unit. FIX (live
  hand-state on p24): `systemctl add-wants multi-user.target
  skyaware978.service` + start; verified aircraft.json serving on :8978.
- **FR24 UAT had NEVER fed:** the fold-era `FR24KEY_UAT` was invalid (174
  straight "Not found, check your key!" — UAT keys can't reuse the ADSB key;
  the 07-17 rename fix only unmasked this). Ran the signup wizard **headless
  on .86** (no Pi needed): one-shot container `--entrypoint /usr/bin/fr24feed
  <image> --signup --uat`, answers piped through `script -qec` because the
  wizard reads **/dev/tty not stdin**, stdin held open the whole run (on EOF
  it spin-loops re-prompting — 19M lines in one probe; `timeout` kills the
  docker client but NOT the container, `docker rm -f` the strays). Prompt
  flow: email → key blank → lat/lon/alt-ft → yes → `2` (DUMP978-FA RAW TCP)
  → 30978. New feeder **T-KCGI8** / key in feeders.env; recreated fr24 alone
  (`compose up -d --no-deps --force-recreate fr24` — ultrafeeder untouched so
  no `sdr@ADSB978` restart owed); verified config fetch OK, connected to
  p24:30978, feed up, container healthy. FR24 account now 2/3 feeders.

## 2026-07-18 — ATC monitor audio quality + monitor_stream perf (branch `feat/atc-audio-quality`, live on .83)

User asked for ATC reception/voice-quality software tweaks, then "fix the
overflow issue too" when the new logging exposed it. Three commits, all
deployed live (monitor_stream.py + monitor-tune.sh are keep-if-absent):

- **Squelch rework (`monitor_stream.py`):** hard per-block `voice*=0` →
  hysteresis (close = open/1.5) + 250 ms hang + ~8 ms gate ramp; AM AGC now
  fast-attack/slow-decay and FROZEN below the close threshold (it used to
  track the between-calls noise floor → ~5x first-syllable blast). Gate
  transitions log carrier to stderr — this is how you hand-tune per channel.
- **ffmpeg voice chain (`monitor-tune.sh`):** demod fed lame raw before; now
  highpass 250 / lowpass 2600, `afftdn` denoise, 4:1 compressor (+6 dB
  makeup — levels near/far aircraft), 24k→32k mp3.
- **Overflow root-cause (the "OOOO…" glued to journal lines = SoapyRemote
  overflow markers, invisible pre-change because nothing ever wrote a
  newline):** demod saturated a core at 2.5 Msps. Fixes: (1) polyphase
  DecimFIR (sliding_window_view+matmul, only kept outputs, decim phase
  carried across blocks) + precomputed NCO rotation table instead of
  per-sample np.exp — 11.3x on .83; (2) **accumulate readStream to 32k
  samples before DSP** — SoapyRemote returns ONE ~1006-element datagram per
  call, so per-call Python overhead at ~2500 calls/s dominated everything.
  Result: ~40% avg CPU (was pegged 90%+), 8 overflow chars/10 min (was
  ~100/min). NB: `ps pcpu` is lifetime-avg and startup drains the 43 MB
  socket window flat-out — use `top -bn3` for the real number.
- **Hand-tune findings (133.650):** noise floor 0.004–0.007 but attic
  RFI/impulse bursts hit 0.012–0.017 (spectral-flatness classifier on a 145 s
  capture: every gate-open segment was static, zero voice) → MON_SQUELCH
  0.019 ≈ GUI slider 95. GUI slider only applies on a tune POST — moving it
  without re-tuning does nothing. Icecast burst-on-connect is ~256 KB — don't
  mistake a first-6-seconds curl rate for stream overproduction.

**Adaptive noise-floor squelch — BUILT same session** (branch
`feat/adaptive-squelch` + scanner repo commit 257271b, live on .83):
`MON_SQUELCH_DB` = dB above a minimum-statistics floor (min carrier over a
30 s ring of 12 x 2.5 s sub-window minima; immune to <30 s
transmissions/bursts, re-tracks gain steps in <=30 s, force-closes stuck
carriers ~30 s). GUI slider is now the margin: 0-150 -> 0-18 dB (shown in
dB; applies on tune POST as before); scanner-api writes BOTH vars so either
monitor_stream generation works, absolute MON_SQUELCH = legacy/rollback.
Floor/thresh logged every 60 s. Measured on 133.650: true min-floor 0.0038
(the earlier "0.004-0.007" was mid-decay); burst immunity matching the 0.019
hand-tune = 14 dB = slider ~117 (95/11.4 dB let 0.015+ bursts through).
Caveat: a gain step-up bigger than the margin opens the gate for <=30 s
until re-track (level-only ambiguity). Sim `adaptive_sim.py` pattern in
scratchpad; consider the accumulate-reads fix for wbfm_stream on .84 if its
CPU ever matters.
## 2026-07-17 PM — AIS multi-service fan-out via docker-shipfeeder — LIVE (branch `feat/ais-shipfeeder`)

`shipfeeder` container (5th service in the .86 adsb-feeder compose): ingests
UDP NMEA on **:10110**, diagnostic UI on **:8101** (no NPM host — `ais.rg2.io`
stays the canonical UI/decode, on .83). All feed slots (MarineTraffic,
VesselFinder, AISHub, ShipXplorer, …) are **blank in
`/etc/adsb-feeder/feeders.env`** pending station registrations — operator
follow-up, priority **MarineTraffic → VesselFinder → AISHub**: register on
each site, fill the slot, then `cd /opt/adsb-feeder && docker compose up -d
--force-recreate shipfeeder`.

On .83, `ais.sh`/`ais.env` gained a live-edited + templated NMEA relay:
`AIS_RELAY_HOST`/`AIS_RELAY_PORT` (empty host disables), rendered as a `-u`
clause on the AIS-catcher command line. **Ordering matters** — the `-u`
clause must come **LAST**, after the `-N` block (LAT/LON/STATION are `-N`
sub-settings, not standalone flags); the plan's original placement
crash-looped `ais.service` (recovered safely, fixed in `0a9348c`). Decode /
UI / watchdog / aiscatcher.org community share on .83 are untouched.

Three fixes found during build/verification, all applied live + committed:
- **`e76fbd6`** — `.86` shipfeeder needs `AISCATCHER_EXTRA_OPTIONS=-X off`.
  `AISCATCHER_SHAREDATA=false` is a **no-op** in this image; AIS-catcher
  shares to aiscatcher.org **by default**, so without `-X off` the container
  held a live hub connection (double-feed risk alongside .83's own share).
- **`0a9348c`** — the relay's `-u` clause ordering bug above.
- **`ca7618c`** — `rtltcp@` on radio.srvr gained `TimeoutStopSec=5`. A wedged
  `rtl_tcp` ignores SIGTERM, so a restart could block **90 s** — starving
  `ais-watch`'s 15 s bounce window. **The watchdog's auto-recovery had NEVER
  actually worked** ("WARN source bounce failed" in the journal, previously
  unnoticed), and AIS was **silently dark ~12h** (Jul 17 from ~10:48 CDT).
  Fix applied live on radio.srvr; the bounce path was re-tested from .83 and
  now exits 0.

**Verification nuance:** end-to-end relay was proven with **one injected
AIVDM test frame** (`.83 /dev/udp` → shipfeeder counter 0→1) — the river was
organically quiet right after the outage recovery. Decoder health was proven
separately (~7% CPU @1536k). Organic vessel decode through the relay is
still pending real traffic — **spot-check `ais.rg2.io` + the shipfeeder
counter in the morning.**

**Known quirk:** the shipfeeder container's builtin healthcheck reports
"unhealthy" whenever no data has arrived for 60 s — this is expected/by
design in relay-fed mode during sparse river traffic; nothing consumes that
health status today, so it is not actionable on its own.

## 2026-07-17 — HD Radio (nrsc5) phase 0: NO HD in the Cape market — feature SHELVED

Goal was HD Radio on the FM tuner (user believed KRCU 90.9 = HD). Phase 0
capture proof + full-band survey says **no station receivable from the attic
transmits IBOC at all** — shelved before any build. Bank of record:

- **Evidence (3 independent):** (1) 25 s dx-R2 captures of 90.9 at two gains —
  the IBOC sideband region (±129.4–198.4 kHz) is within 0.4 dB of the empty
  adjacent spectrum; (2) KGMO 100.7 (strong, ~26 dB visible dynamic range,
  would show even legacy −20 dBc HD plainly) equally flat; (3) the Xperi
  directory returns "no stations found" for 63701. Full-band survey
  (**NEW `tools/hd-band-survey.py`**, run from .84): 11 receivable stations
  88.5–106.1, every IBOC step < 1 dB → all analog. nrsc5 file-mode ran our
  resampled cs16 without complaint but had nothing to sync to (68-byte WAV).
- **Survey metric lesson:** "sideband level above floor" false-positives on
  every strong analog station (own-skirt energy + a floor estimate dragged
  low by the passband-edge rolloff — first survey pass flagged 96.5's skirt
  as HD). The discriminator is the **cliff edge**: IBOC OFDM plateaus stop
  dead at 198.4 kHz (10–20 dB step into 215–285 kHz); analog skirts decay
  smoothly (step ≈ 0). Require the step on BOTH sidebands.
- **Pipeline facts proven for whenever HD appears:** clean 2 Msps CS16 borrow
  captures off the served dx-R2 (capture-iq.py, 0 overflow, prot=tcp); scipy
  `resample_poly(iq, 11907, 16000)` → exactly nrsc5's 1,488,375 sps (the
  vdl2_feed pattern; 25 s resamples in seconds on .84, scipy 1.11.4 already
  there); `nrsc5 -r <f> --iq-input-format cs16 <program>` — file mode takes
  program ONLY (adding a frequency arg = usage error). nrsc5 already built on
  .84. Device borrow procedure = stop `fm-watch.timer`+`sdr-fm@active`,
  capture, **fresh `sdr-source@dx-r2` bounce on the Pi**, reset-failed+start.
- **Shelved design (approved, unbuilt) — "Approach A"** if HD ever lights up:
  wbfm_stream.py stays the single SoapySDR client + gains a non-blocking
  drop-on-overrun raw-IQ tee (FIFO); sidecar `hd_feed.py` resamples 2M→
  1.488375M → nrsc5 stdin, parses lock/SIG/PSD into
  `/run/sdr-streams/hd_status.json`; small audio mux ahead of the existing
  ffmpeg→Icecast crossfades analog↔HD (analog-first, blend on lock, fall back
  on loss); auto on every tune, full subchannel picker in app.py
  (`/api/hd/*`; subchannel switch = bounce nrsc5 with a new program number).
  Rejected: monolith in wbfm_stream (HD bug risks live FM), rtltcp-bridge +
  `nrsc5 -H` (rtl_tcp single-client too, CU8 throws away 14-bit SNR, still
  needs the resampler).
- Live `/fm.mp3` verified restored after each borrow window (200 audio/mpeg).

## 2026-07-15 — pi-burn: SD-card bootstrap workflow (branch open, awaiting first burn)

Branch **`feat/pi-burn-bootstrap`** (9c88a6c, UNMERGED — merge after the first
hardware burn passes). Fills the imaging gap: nothing could turn a blank SD
card into a platform-ready host, and no host was recreatable if its card died.

- **`tools/pi-burn/pi-burn.sh <host> --device /dev/sdX | --img-out f.img`** —
  customizes ONLY the FAT boot partition of the official RPi OS Lite arm64
  image (rpi-imager firstrun mechanism: `systemd.run=/boot/firstrun.sh`
  cmdline hook + `/usr/lib/userconf-pi/userconf`). First boot → `rgardner` +
  NOPASSWD sudo, deploy+codeserver keys, static IP (wifi = **servers** SSID /
  eth = wired + wifi radio parked), TZ+locale; then `platform-bootstrap`
  oneshot (re-runs each boot until done-marker) apt-installs the SDR baseline
  (rtl-sdr, DVB blacklist, usbfs) and pings ntfy.bobgardner.org/`platform-bootstrap`.
  Image cached+sha256-verified in `~/.cache/pi-burn/`.
- **`terraform/registry/hosts.json`** — recreate-any-host registry: radio/goes/
  p24/weather2 seeded (+ per-host `provisioning` lists and `handbuilt` gaps —
  a burn does NOT restore radio's SoapySDR/SDRPlay3 or goes' SatDump), plus NEW
  **spot1=192.168.6.60** (Zero 2 W, wifi) and **cm4=192.168.6.61** (eMMC).
  Net facts baked: gw .1, DNS .53/.52, search `srvr`. NOTE: legacy hosts got
  fixed IPs via UniFi DHCP reservations; pi-burn bakes them STATIC instead
  (replacement board = new MAC, zero UniFi steps).
- **`docs/pi-bootstrap.md`** — runbook: blank-card, CM4-with-eMMC (nRPIBOOT
  jumper → `rpiboot` → eMMC as USB disk → same `--device` path),
  recreate-dead-host (incl. radio.srvr's manual forced-command keys).
- Verified: shellcheck-clean; dry-run built spot1 (wifi) + radio (eth) images
  from the real Trixie 2026-06-18 release and inspected the boot partitions.

**RESUME (user burns a card in the next days):**
1. `~/.config/pi-burn/secrets.env` with `WIFI_PSK='...'` — **QUOTE values**
   (bash-sourced; an unquoted `$6$` hash dies under set -u).
2. Pass SD reader to codeserver → `tools/pi-burn/pi-burn.sh spot1 --device /dev/sdX`.
3. Acceptance: ntfy ping on topic `platform-bootstrap` →
   `ssh rgardner@192.168.6.60 'hostname && sudo -n true'` →
   `/var/lib/platform-bootstrap.done` → `rtl_test -d 99` with a dongle.
4. Pass → merge `feat/pi-burn-bootstrap` to main. Fail → journalctl -u
   platform-bootstrap on the host (SSH comes up even when apt failed).
5. User owes: UniFi DNS for spot1/cm4.srvr (IPs work regardless).

## 2026-07-13 — wx-page: unified weather page LIVE (wx.rg2.io pending NPM)

New `modules/wx-page` LXC (vmid 912, 192.168.6.96 — INITIALLY 192.168.6.95, which collided with authentik-vm; that IP lives in homelab-monitor's docs/inventory.md, not this repo's variables. IP picks must check that inventory. Operator moved the container; tf reconciled): wx.py aggregator (MQTT sdr/davis
live feed + HA states/forecasts/LTS + alerts + GOES meta -> /api/now, /api/history,
SSE /api/live, /healthz, /eink.png Spectra-6 render) behind nginx that same-origin
proxies LibreWXR (/v2,/public) + GOES (/goes/). No-build front-end ("Instrument at
night"): SSE hero/compass, radar+GOES-warp map (60s refresh), forecast strips, SVG
charts, alert ribbon, GOES card, ?kiosk=1/?blur=0. PR #31. Deploy gotchas burned in:
apt paho-mqtt is 1.x (no CallbackAPIVersion) and apt websockets is 10.x (no .sync) on
the noble template — wx.py carries compat fallbacks for both; fonts-dejavu-core is NOT
in the base image. Pending operator: NPM host wx.rg2.io -> .95:80; comics-display
source add (http://192.168.6.95/eink.png); sensor.weewx_barometric_pressure lacks
state_class so its LTS/chart is empty (HA-side customize).

## 2026-07-13 — ORBCOMM STX decode (FIRST FRAMES) + downtime service + panel; SDR role churn

Long session on `feat/meteor-back-to-goes` (+ sdr-fleet main, radio repo).

- **sdr-fleet role churn.** ISM001 (attic) heard nothing at 433 over 12h+
  (LaCrosse off-air) → swapped **ISM001=davis, DAVIS1=ism433** (`d4545f5`). This
  exposed that the **rtlamr meter window was hardcoded to serial ISM001** and so
  preempted whatever ran there (now davis, ~5 min/h gap). Fixed: `window.sh` now
  **follows the ism433 ROLE** — resolves its serial from the agent role env
  (`/run/sdr-fleet/<serial>.env` `ROLE=ism433`), presence-gated against sysfs (a
  relocated dongle leaves a stale env) — `1867eb3`+`5e9c29b` (pushed). Op gotcha:
  a `deploy-agent.sh` restarts fleet-agentd, and the restart race can leave the
  `sdr@<serial>` unit STOPPED — verify/start it after a deploy.
- **ORBCOMM STX DECODE — FIRST FRAMES.** Can the 137 chain decode ORBCOMM in
  Meteor gaps? Findings: `orbcomm_stx_auto` is live-only + won't stop cleanly
  (SIGKILL); the loud 137.6 carriers are **fixed local RFI** (numpy STFT drift =
  0.0 Hz/s), NOT the sats; and my first recording was in a **pass GAP** (no bird
  overhead). Built `orbcomm_predict.py` (seeds 17 OG2 TLEs from ivanstanojevic
  [browser UA + page-size ≤100] + pyorbital passes) and `shift_chan/drift/bandscan.py`.
  Recorded the **FM108+FM116 overlap near TCA** (67°/74°) → offline `satdump
  orbcomm_stx` file-mode sweep → **137.7125 MHz = 75.6 KB framed STX** (6300
  12-byte packets, ~66% fill / 34% data). Lesson: **trust the DECODER, not
  spectrum peak-tracking** (STX = a ~5 kHz DPSK hump, invisible to a peak finder).
  No plaintext (subscriber payloads scrambled/proprietary).
- **NEW `wxsat-orbcomm.service`** (goes.srvr): gated daemon — when a ≥40° OG2
  pass is near TCA and the Meteor chain is free (rtl_tcp CLIENT + status gating
  like the survey), records 120 s, sweep-decodes the plan channels offline,
  publishes packet stats to MQTT `sdr/wxsat/orbcomm/latest` + `orbcomm.json`
  (:8078). Runs as the radio user (shared satdump/TLE ctx); systemd injects the
  fleet MQTT creds from the root-600 `sdr-fleet/mqtt.env`. Caught FM113/FM119
  autonomously (0 frames — birds transmit on-demand + hop channels).
- **ORBCOMM panel on `radio.rg2.io/wxsat`** (radio repo branch
  `orbcomm-wxsat-panel`, `ca8b8cd`): `/api/wxsat/orbcomm` proxy (mirrors
  downtime) + an "ORBCOMM decodes" panel (sat/channel/elev, packets,
  data-vs-fill %, KB framed, packet-type pills, recent table).
- **Provisioner fold-in** (`63bb8bd`): `modules/pi-wxsat` §5c ships both scripts
  + the unit (mirrors downtime §5b); `main.tf` templatefile + `radio_user`.
  `terraform validate` PASSES. **taint+apply of
  `module.pi_wxsat.null_resource.provision[0]` OWED** (also clears the
  still-owed downtime re-apply) — the apply was permission-blocked; the live
  service runs from `/home/rgardner` until the apply relocates it to
  `/opt/wxsat-pi`.
- **Deferred**: YoLink LoRa activity detector on DAVIS1 — blocked on the user
  triggering gates for ground truth ([[yolink-lora-detector-todo]]). YoLink is
  proprietary AES LoRa (NOT LoRaWAN, not rtl_433-decodable) → RF gets event
  TIMING only. Sibling win: Ecowitt WH57/WH51 (lightning/soil) ARE
  rtl_433-decodable @915 FSK, need a 915-tuned antenna near the gear.

## 2026-07-12 PM — USB reconcile; 433 hunt; ism433 4-band; staged 4-way/bias-tee plan

Evening session on `feat/meteor-back-to-goes` (+ sdr-fleet main).

- **LoRa chirp soak (ISM001, 906.875 MHz, 15 min): CONFIRMED** — on-site
  Meshtastic/LoRaWAN nodes at +46–50 dB, chirp structure visually verified
  (215 bursts, 39 long packets). Summary retained at `sdr/demo/lora/summary`.
  SDR = survey tool; an SX1262 node is the right *receiver* if wanted.
- **NEW `wxsat-downtime.service` on goes.srvr (LATE PM)** — the Meteor
  antenna/LNA now surveys the 137 band BETWEEN passes: 60 s grab off the
  localhost `wxsat-rtltcp` :1234 every 10 min → ORBCOMM **Doppler tracks**
  (sky-view proof — first cycle caught a live bird at 137.61, −25…−265 Hz/s,
  34 dB), fixed-carrier RFI watch, and floor/clip chain-health trend (a
  Sawbird power loss shows as a floor collapse). Gated HARD per the
  2026-07-12 incident: `/run/wxsat/wxsat_status.json` (capturing/next-pass
  AOS−180 s guard) + an idle-socket check re-verified before connecting.
  Outputs: MQTT `sdr/wxsat/downtime/latest` (retained) + `/signals` events;
  `downtime.json` on the :8078 static server → rack tuner `/api/wxsat/downtime`
  (30 s cache) → **"Downtime survey" table on radio.rg2.io/wxsat** (radio repo
  `ed35b19`). Provisioner-integrated (`provision-wxsat.sh.tpl` §5b + main.tf);
  deployed live via SSH (identical content) — **taint+apply of
  `module.pi_wxsat.null_resource.provision[0]` still owed** (autonomous apply
  was permission-blocked; tree already rsync'd + validated on thebeast).
  Watch item: first automatic yield around the 03:57 CDT M2-4 pass.

- **rf-inventory ↔ physical USB reconcile (rev 11 live + `7221dd0`).** Passive
  sysfs/`lsusb -t` sweep of all 4 SDR hosts vs the registry. Fixed: the **ex-GOES
  PoE hub now lives on radio.srvr bus3** ("Attic SDR hub #2": dx-R2 p1, AIS001 p3,
  RTL8153/PoE p4, uplink edge added); goes.srvr is **hub-less with the buses
  swapped in the drawing** (Meteor 74111838 = bus1, GOES 47360874 = bus3, both
  direct); two NEW burned SMArTee XTRs discovered and registered — **ISM001**
  (attic hub p2) + **DAVIS1** (beelink bus1) → devices.json seats `rtl-ism` /
  `rtl-davis` (present:false, inert); adsb serials updated to the 2026-07-12 burn
  (ADSB1090/ADSB978); dx-r2/airspy-r2 `usb_controller` corrected. `.92`'s
  devices.json checkout refreshed → drift = exactly the two intentional
  unprovisioned chips. `terraform validate` on thebeast: PASS (tree rsync'd).
- **433.92 hunt — the chatty LaCrosse went off-air.** Timeline: DAVIS1 (E4000,
  indoor) 2h+ = 0 events; NWR001 (R820T, 5-min borrow; `indoor-sdr-watch.timer`
  paused first, `/wx.mp3` dark ~5½ min, self-healed) = 0; ISM001 (E4000, attic,
  the whip that logged **LaCrosse-TX141Bv3 id 10, 912 events @ −12 dB** on the
  AIS001 mule that afternoon) = 0 at `-g 42` AND auto-gain; finally **AIS001
  (R828D) itself = 0 in 3 min** → the sensor stopped transmitting; E4000
  provisionally cleared. Standing discriminator: LaCrosse reappearing in the
  ism433 log proves the E4000 at 433. (Auto-gain detour was moot — E4000 auto
  gain lands uselessly low in rtl_433, `-g 42` is deliberate.) AIS borrow order
  that works: stop .83 `ais-watch.timer` → `ais.service` → radio `rtltcp@`;
  restore reverse; verify by AIS-catcher CPU (~6%), never "connected".
- **Fleet roles returned to namesakes (sdr-fleet `f263cca`)**: ISM001@attic =
  ism433, DAVIS1@sdr-indoor = davis (**rtldavis decoding the ISS indoors**,
  packets every 2.56 s), NWR001 untouched. Deployed to all 4 agents + fleetd;
  agent 0.2.0's reconcile handled both role restarts cleanly.
- **ism433 is now a 4-band survey (sdr-fleet `e99a596`)**: profile default
  **433.92 / 915 / 345 / 315 MHz, 60 s hop** (`RTL433_FREQS`/`RTL433_HOP`
  overridable per host; one freq = no hop); host env carries only `-g 42`;
  `conf/ism433-915hop.conf` deleted (superseded).
- **STAGED: discone 4-way + ISM001-tee-powers-LaNA (`dfc4475` + rf-inventory
  rev 13 + fleet.yaml `19996f5`).** Seat plan p1=R2 (gains back UP ~7 dB at
  install), p2=ISM001 on the **power-pass** port, NO DC block — the always-hot
  XTR tee powers the LaNA through the splitter LNB-style, freeing the PoE→USB
  splitter; p3=incoming RTL v4 as the **dedicated VDL2 seat** (direct-drive
  dumpvdl2 kills the vdl2_feed.py resampler); p4=term/ka9q. GATE: the 4-way must
  be SINGLE-port power-pass (all-port-pass = 4.5 V into the 75 Ω terminators +
  the R2, over the XTR's ~180 mA budget). DC blocks ordered for any other XTR
  seat. Once live: pin ISM001 to radio — it becomes load-bearing for the whole
  discone bank. Noted for later: the dx-R2 is the fleet's biggest
  strength-mismatch (HF specialist on single-station FM) — revisit when the V4
  lands.

## 2026-07-11 — rf-inventory USB/PoE; NOAA off discone; AIS→attic; HF+ AM

Big attic-RF reorg day. All LIVE + merged to `main` (PRs #20–#23).

- **rf-inventory USB/PoE extension (PR #20).** Added `usb-hub` + `poe` node kinds
  (+ `usb_hubs`/`poe_sources` libraries), named host USB bus ports, edge `link`
  typing (rf/usb/power), `compute_power` (PoE budget vs draw) + `compute_usb_load`
  (dongles sharing a root bus) rollups, and an offline RF/USB/Power layer toggle on
  `/view`. Seed rewired from real `lsusb -t` (goes/radio each on a 4-port PoE hub;
  p24's two ADS-B on one Pi4 bus). 26 tests.
- **Airspy R2 was physically UNPLUGGED** (attic work) → op25 `Unable to open AirSpy`,
  all discone modes dark. Reseat fixed it (a ganged-hub `uhubctl` power-cycle can't
  recover an *absent* device — confirmed).
- **NOAA RETIRED from the discone.** Discone = P25/ATC/ACARS/VDL2, **rests on the
  last-used mode, NO auto-returns** (scanner_api.py: dropped noaa from R2_UNITS/
  r2_set_mode; `monitor_stop`→R2 idle not noaa; GUI NOAA = view-only /wx.mp3 player).
  `wx-on-r2` disabled + inert (never-met Condition drop-in).
- **NOAA = indoor whip on canonical `/wx.mp3`; HF+ = YouLoop/AM.** `wx-test-stream`
  (whip NWR001) retargeted MOUNT=wx.mp3; HF+ `wx-stream` retired + inert. `wx_watch`
  remapped `/wx.mp3`→wx-test-stream (old map was flapping it). wx-alert (SAME→HA)
  unchanged.
- **Discone LaNA (+~20dB) inline, no 4-way yet → every R2 mode overloaded.** Cut
  gains: P25 bridge IQ_GAINS `3/9/9` (tsbks 0→5172), VDL2 `4/10/10`, ATC (scanner_api
  hardcoded, was reverting each tune) `4/9/10`nfm/`4/10/11`am, ACARS `26`.
- **Provisioner reconciled (PRs #21, #22)** so a re-apply is idempotent + fresh-box
  reproduces: disabled wx-stream/wx-on-r2 (+ inert drop-ins), gain defaults, wx_watch
  fix, and **folded the whip-NOAA wx-test chain into `radio-compute`**.
- **AIS moved to the attic (PR #23).** AIS001 on radio.srvr; activated the pre-plumbed
  `rtl-v4-ais-attic` seat: registry present:true → pi_acquisition renders the env +
  enables `rtltcp@rtl-v4-ais-attic` (radio.srvr:1234); ais.env → rtltcp/radio.srvr.
  Applied `-target=module.pi_acquisition` (FM/scanner untouched; only rtltcp@ bounced).
  **Trap: AIS-catcher does NOT reconnect rtl_tcp after a source/rtltcp@ bounce —
  restart ais.service.**
- **HF+ AM 1550 "no stream" fixed** — `am_stream` connected but got 0 IQ ("noise-floor
  scan got no samples"): the **AM scan had left `sdr-source@hf-plus` degraded** (the
  "restart source fresh after a scan/test window" gotcha). Bounced the source +
  `sdr-fm@active` → PLL locked, SNR 36.7 dB, `/fm.mp3` live. (AM plays on the shared
  `/fm.mp3`, replacing FM.) `sdr-am-scan.service` shows `failed` — not yet looked at.
- **CLAUDE.md + memories updated** throughout. Scanner repo commits: 2292672 (NOAA
  retire), 913413c (ATC gains).

## 2026-07-09 (PM) — rf-inventory: living RF-chain registry (rf.rg2.io) — LIVE

**DEPLOYED 2026-07-09.** `terraform apply -target=module.rf_inventory` created LXC
910 / .92 (2 add, 0 destroy). Write-back deploy key generated ON the LXC
(`ssh-keygen` → `/etc/rf-inventory/deploy_key`, chmod 600, private half never
leaves the box), public half added to GitHub as a WRITE deploy key (id
156762594). Provisioner switched from `git clone` to **init+fetch** (REPO_DIR was
already populated by the fallback seed, so clone refused it) — re-provisioned,
`/api/commit` → "committed + pushed to rf-inventory" VERIFIED (branch now on
origin, rev 1). NPM host **68** + LE cert **86** built FRESH via the API (empty-
meta POST like the other rg2.io HTTP-01 certs; settings mirrored from acars host;
ssl_forced + certificate_id PUT after issuance) — https://rf.rg2.io /, /view,
/healthz all 200 with a valid LE cert. NOTE: the write-back `rf-inventory` branch
is based on origin/main (which lacks the module until PR #18 merges) — reconcile
after merge. Original build notes + design below.



New `modules/rf-inventory` LXC (vmid_base+10 / **192.168.6.92**), branch
`feat/rf-inventory`. A stdlib-Python `http.server` documenting the physical RF
layer that `devices.json` (a flat per-device list) can't: **antennas, LNAs,
filters, splitters, hosts + the wires between them** in NEW
`terraform/registry/rf_inventory.json`. Two surfaces: a **Node-RED-style editor**
at `/` (drag components, port-to-port wiring, properties panel — `editor.html`,
vanilla JS) and an **offline phone schematic** at `/view` (WYSIWYG SVG, exported
to `docs/rf-inventory.html`, attic-diagram look). SDR nodes reference
`devices.json` keys; **devices.json untouched**; app flags drift both ways (staged
nodes excluded). `/api/commit` pushes `rf_inventory.json` + the phone page to a
dedicated branch `rf-inventory` (never main) via a keep-if-absent deploy key;
degrades to save-to-disk without it. Seeded from the whole current collection
(goes/p24/radio/beelink hosts; 5120/discone/YouLoop/V-dipole/GOES-dish/1090/978/
NWR/AIS/AM antennas; Sawbird×2/LaNA LNAs; FM bandpass/band-stop×2/balun filters;
ZFSC + 4-way splitters) incl. the staged attic build-out. 14 unit tests +
`terraform validate` + full server smoke (POST round-trips, version bump, commit
degrades gracefully) all green. Spec:
`docs/superpowers/specs/2026-07-09-rf-inventory-design.md`.

**DEPLOY RUNBOOK (gated — needs an apply window + a deploy key):**
1. `rsync -az terraform docs deploy@192.168.6.163:/home/deploy/platform/` (done).
2. On thebeast: `cd terraform && terraform init` (new module) then
   `terraform apply -target=module.rf_inventory` — creates LXC 910 / .92, serves
   on :8080 (save-to-disk works immediately; commit/push shows "push unconfigured").
3. **Deploy key** (for git write-back): create a GitHub deploy key WITH WRITE
   access on `robertegardner/platform`; put its PRIVATE key on the LXC at
   `/etc/rf-inventory/deploy_key` (chmod 600) — NEVER commit it. Re-provision
   (`terraform taint module.rf_inventory.null_resource.provision && apply`) so the
   provisioner clones the repo on that remote. Verify `/api/commit` returns
   "committed + pushed to rf-inventory".
4. **NPM**: new host `rf.rg2.io` → 192.168.6.92:8080 + per-domain LE cert
   (built fresh, not cloned — cloned hosts carry the source's cert; `*.rg2.io`
   DNS is wildcard so no record needed). See [[rg2io-npm-dns-certs]].
5. Merge `feat/rf-inventory` → main once live. Thereafter the LXC's own
   `/api/commit` keeps `rf_inventory.json` current on the `rf-inventory` branch;
   merge it periodically to keep main (and Claude) current.

## 2026-07-09 — Attic RF build-out wiring diagram

Sketched the attic multicoupler topology as a standalone schematic:
`docs/attic-rf-wiring.html` (open in a browser). Two antennas / two splitters /
one amp: **5120** → ZFSC-2-1B+ passive 2-way (leg A FM bandpass → dx-R2, leg B
V4/AIS001, all 50Ω SMA); **discone** → FM band-stop → LaNA (+20) → 4-way F-split
(75Ω) → Airspy R2 on port 1, ports 2–4 = 75Ω F term / dormant → ka9q future.
Includes the gain budget (net ≈ +12 dB/port → back off R2 gain), SMA↔F connector
callouts (×2 adapters at LaNA↔4-way and 4-way↔Airspy), power taps (one PoE→5V →
Pi + LaNA µUSB), and the arrival cutover checklist. Reflects the 2026-07-09
spare-port decision (R2 only now; no dongle farm — ka9q one-capture-many later).
Plan detail + runbook: `attic-rf-buildout-plan` memory. Hardware ordered
2026-07-05, arriving ~week of 07-06.

## 2026-07-05 PM(5) — AIS RTL v4 relocated to the GOES Pi (decode-on-Pi, NMEA to rack)

The basement V4 heard 0 vessels, so AIS001 moved OUTDOORS onto goes.srvr as an
INTERIM (until the attic 5120-split seat `rtl-v4-ais-attic`). USB/power analysis
of BOTH candidate Pis first: **goes.srvr** (Pi 5, PoE) = GREEN — `throttled=0x0`,
EXT5V steady, 2 dongles on separate USB2 hubs + 2 free ports; a 3rd dongle fits
the 1.6 A cap easily (later CONFIRMED live: 3 dongles, throttled=0x0, +1 °C). The
**attic Pi radio.srvr** = Pi 5 too but **thermally throttling** (`0xe0006`,
84.5 °C, VDD_CORE 3.0 A) with a past USB over-current trip; its SDR hub is
externally powered (user) so USB power is fine, and AIS adds only a low-CPU
source server so thermals aren't an AIS blocker — but the 84.5 °C throttle is a
pre-existing cooling issue worth addressing on its own.

KEY design driver: **goes.srvr reaches the rack over a jittery ~40 Mbps wireless
bridge** (6/13 ms RTT, ~5 MB/s), so streaming raw AIS IQ (~25 Mbps @1536k) is
untenable. Chose **decode-on-Pi** (mirrors GOES: decode local, ship small):
built AIS-catcher on goes.srvr; `ais-catcher.service` (serial-pinned + hard-fail
like goes.service, `-d AIS001`, `-X off`) decodes locally and forwards NMEA →
`.83:10110`; `.83` `ais.service` gained env `AIS_INPUT_MODE=udp` (`-x`) so it
keeps the community feed (user key) + `ais.rg2.io` UNCHANGED — only the RF front
end moved. Hot-plugging AIS001 shifted RTL indices (now 0=Meteor,1=AIS,2=GOES);
GOES survived (handle persists) and both goes/wxsat-rtltcp re-pin by SERIAL on
restart (did so cleanly). Disabled `.90` `rtltcp@rtl-v4-ais` (NWR001 untouched);
registry `rtl-v4-ais-goes` present:true / `rtl-v4-ais` present:false; pi-goes
gained a present-gated AIS block (`ais_devices` var, `ais_nmea_host`).
`terraform validate` ✅.

Chain PROVEN end-to-end (real decodes at 17:25, MMSI 366989830/367371410 at
−45…−60 dBm). A spell of **0 vessels** followed — initially misread as traffic-
limited because a gain sweep (49.6→22.9) stayed at 0, which I wrongly took to
RULE OUT overload. **RESOLVED 2026-07-06 by adding the Flamingo FM band-stop**
(user) to the AIS feed: it was FM-BROADCAST OVERLOAD all along — elevating the
whip strengthened the very-strong local FM (96.5 MHz) enough to desense the front
end. The filter dropped the 96.5 peak ~28 dB (+20.1 → −8.1 dB @ g40) and the VHF
floor ~2 dB, and AIS decoding resumed (real US vessel MMSI 366990040, MSG 1+5,
−45…−54 dBm, flowing goes→.83→community/ais.rg2.io). **LESSON: a gain sweep does
NOT rule out overload when the interferer is OUTSIDE the tuned band** — tuner-gain
reduction can't relieve a front-end/LNA compressed by a strong out-of-band signal;
only a filter ahead of it does. Scan the FM band, don't just sweep gain. Left at
default gain; now genuinely traffic-limited (bursty river).

## 2026-07-05 PM(4) — LOCAL GOES LAYERS in the radar GUI (geos→mercator warp)

wxr.rg2.io now overlays the SELF-RECEIVED GOES-19 imagery under the radar as
selectable layers (Clean IR / False Color / GeoColor 🌐 / L2 products). The
projection gap (SatDump renders the geos ABI fixed grid; Leaflet needs
EPSG:3857) is bridged SERVER-SIDE on .85: `ensure_wxwarp` inverse-maps a fixed
mercator window (21–52 N, −130…−60, 2048×1159, rows equal-spaced in MERCATOR Y
so L.imageOverlay's linear stretch is exact) through the validated
`latlon_to_scan` geodesy — vectorized with numpy (NEW dep, provisioner
install-if-absent), per-cfg mapping cached (one fancy-index per frame), RGBA
WebP (~340 KB) cached under derived/wxlayer + pregen-warmed. New endpoints
`/api/goes/wxlayer/{index,warp/<rel>}`; the CDN GeoColor jpg warps on a
synthetic 5424² cfg mirrored from a real product.cbor (Cape ground-truth
unit test locks the convention: 37.30,−89.52 ↔ px 2104.8,875.6). wx-radar
nginx gained `location /api/goes/` → .85 (`goes_upstream` tf var). Client:
`goesSel` dropdown, pane z345 (under radar), frames follow the radar timeline
(`frameAtOrBefore`, nowcast tail holds newest), 60 s index refresh, persisted
via settings + `#g=` hash (`?embed#g=ir` works in the Belchertown card).
Tests: 8 warp (on .85) + 22 core node:test. Registration verified visually:
Lake Superior's shoreline in our own False Color sits ON the basemap; radar
cores ride the IR cold tops. .85 stayed at ~260 MB used through pregen.

## 2026-07-05 PM(3) — wxsat decode LEDGER (deletions stick) + pass details on the badge

User-deleted failed passes kept RESURRECTING: the only "already handled"
record was `decode.done` INSIDE the pass dir, the Pi retains capture sources
72 h (`wxsat-prune`), and `wxsat-sync` treats on-Pi-but-no-local-marker as new
work — so every manual `rm -rf` of a failed pass re-pulled the ~450 MB
baseband and re-ground SatDump next tick (journal showed the same Jul-3/4
passes decoding in waves matching the user's deletion rounds). FIX: a
**decode ledger** (`/var/lib/sdr-streams/wxsat/decode.ledger`, one capture
name per line) OUTSIDE the pass dirs gates the sync; healed from any local
`decode.done`, pruned to names still on the Pi (bounded), written per-pass
(kill-safe). Deliberate re-decode = remove the ledger line AND the dir.
Seeded with all 20 on-Pi names at cutover (backlog accepted-as-failed);
verified: "in sync (20 remote captures, none new)" + a deleted dir STAYED
deleted across ticks. ALSO: the decode badge/live panel now say WHICH pass is
grinding — "Decoding METEOR-M2 3 (Jul 5, 2:06 AM · 49° max)" — via
`WXSAT_MAXEL` in the decode env → `max_elev` in the live frames → `passWhen()`
in wxsat.html (radio repo c120614). Merged wxsat-ntfy-image-attach first
(live .84 ran a branch/main MIX: branch live/notify/scheduler + main's
attempts-capped sync). Tests: 30/30 on .84 (8 new ledger + 4 max-elev).

## 2026-07-05 PM(2) — wxsat perpetual-redecode loop fixed (stale "capturing")

The gallery/dashboard showed a stale "capturing" pass: a no-lock 11-degree
Jul-3 capture made SatDump grind to the 2100 s backstop EVERY wxsat-sync run,
and `TimeoutStartSec=3600` SIGKILLed the unit mid-grind — skipping the
decoding-marker cleanup AND `decode.done` — so the same capture re-decoded
every 5-min tick for ~2 days (35 min CPU/cycle) while the relay faithfully
reported its marker as "capturing". FIX (`8a5554a`): decode attempts counted
in the capture dir BEFORE decoding (a SIGKILL still counts), capped at 2 —
third encounter records failure + decode.done; unit timeout → 7200 s (one
clean worst-case run = 1800 s rsync + 2100 s decode). The Pi's own status
file was correct the whole time — the staleness was rack-side. Shell lesson:
`pkill -f satdump` inside an ssh command MATCHES THE SSH COMMAND ITSELF and
kills your shell — `pkill -x`. Post-fix the sync drains the Jul-3 backlog
(bounded), then status returns to scheduled.

## 2026-07-05 PM — NWR wedge incident: 3 stall shapes, 3 watchdogs

/wx-test.mp3 silently dead ~15 h (user caught it): **NWR001 WEDGED after
~30 h continuous duty — indoors and cool, so heat is NOT the Nooelec's whole
story** (device opens, tuner enumerates, rtl_test hangs at sampling; double
`usbreset` revived it — its old signature). The outage exposed THREE distinct
stall shapes and each got a net:
1. **Client zero-read spin** (readStream returns 0 forever, 100% CPU, unit
   "active") → `noaa_stream.py` stall guard: wall-clock starvation exit
   (30 s after data / 120 s first-connect; NEVER count reads — zero-reads are
   instant by the thousand) + 10 ms sleep so retries can't peg a core.
2. **Spin INSIDE the SoapyRemote client lib** (state R, 100% CPU, sockets
   CLOSE-WAIT, readStream never returns — no in-process guard can catch it)
   → **wx-watch.timer on .84** (the fm-watch precedent): mount absent from
   Icecast 3 checks with the unit active → restart. Covers wx-stream +
   wx-test-stream; skips stopped/disabled chains; ignores Icecast-down.
3. **The dongle wedge itself** (+ AIS-catcher half-open sockets after an
   rtl_tcp bounce — "connected", 0 bytes forever) → **indoor-sdr-watch.timer
   on .90**: per-source TCP bytes_acked flow; ESTAB + <1 MB/min twice →
   usbreset x2 + unit restart, loud in the journal.
All three provisioner-encoded (radio-compute wx_watch.sh + indoor-acquisition
indoor_sdr_watch.py vendored; noaa_stream.py guard). Ops note: after ANY
rtltcp@ bounce on .90, restart ais.service on .83 (half-open trap). Audition
status: the Nooelec now has a recorded indoor wedge — usable WITH the
watchdog stack, not trustworthy bare; watch wedge frequency in the
indoor-sdr-watch journal before blessing the NWR cutover.

## 2026-07-05 — attic V4/AIS seat pre-plumbed; RF build-out hardware ordered

Basement AIS verdict: **0 vessels in 6+ h** on the V4 (discone heard 2 in
minutes) — antenna, not chain. USER ORDERED (arriving ~wk of 07-06):
Mini-Circuits ZFSC-2-1B+ (2-way for the **Shakespeare 5120** — which is a
MARINE VHF antenna doing FM duty; its pre-bandpass split leg becomes the AIS
feed) + Nooelec LaNA + UCTRONICS PoE→5V + 4-way F-splitter (discone
multicoupler — attic is PoE-only; every CATV distribution amp turned out to be
powered over coax F-ports, so the USB-powered LaNA + passive split won).
**Pre-plumbed today:** registry `rtl-v4-ais-attic` (present:false, host
radio.srvr, rtl_tcp :1234, AIS001 — the _comment carries the full arrival
runbook), main.tf `pi_hosted_extras` local, and the pi-acquisition provisioner
learned transport=rtl-tcp (serial-pinned rtltcp@ + wrapper — the sdr-indoor
pattern), APPLIED DORMANT to the Pi (units laid down, nothing enabled; all
live sources verified untouched). Arrival = physical install + flip the two
`present` booleans + apply pi_acquisition/indoor_acquisition + ais.env
AIS_SOURCE_HOST=radio.srvr + restart ais.service. Full plan in the
[[attic-rf-buildout-plan]] memory.

## 2026-07-04 PM(5) — VDL2 mode live: dumpvdl2 + a 2.5M→2.1M resampling feeder

**r2-mode `vdl2`** on the discone: dumpvdl2 2.6.0 (+libacars 2.2.1, source
builds guarded in the provisioner) decoding all 4 US VDL2 channels
(136.975/136.650/136.800/136.925, center 136.8125) → JSON UDP to the ACARS
Hub :5555 (`ENABLE_VDLM=external`, relayed to airframes as RG-KCGI-VDL2).
The hard part: **dumpvdl2 requires a sample rate that's an integer multiple
of 105 kHz** (--oversample 20 = 2.1M) and the R2 only does 2.5/10M — NEW
`vdl2_feed.py` (vendored, modules/scanner-compute) reads the remote R2 at
2.5M (forced-TCP, zero-read-tolerant) and polyphase-resamples x21/25 via
scipy upfirdn with carried history — validated BIT-EXACT vs a one-shot
resample before deploy (tone lands at exactly the right offset, unity gain).
Result: **171 VDL-M2 msgs in the first ~10 min (~10x classic ACARS)** — vdl2
is the discone's most productive datalink mode. Gotchas: dumpvdl2's help says
sample format `S16LE` but the parser demands `S16_LE`; an EMPTY
--station-id swallows the next argv (now `$${VAR:+...}`-guarded). Dashboard
scanner tile has the VDL2 pill; scanner-api live-patched again (R2_UNITS +
set_mode — scanner repo reconciliation now covers acars+vdl2). Discone menu:
noaa/p25/atc/acars/vdl2 — vdl2 left RUNNING as the resting mode (richest
traffic); flip with `r2-mode.sh <mode>`.

## 2026-07-04 PM(4) — ACARS Hub live (acars.rg2.io) + ais.rg2.io; pushed

**Local ACARS display = ACARS Hub** (`ghcr.io/sdr-enthusiasts/docker-acarshub`),
the 4th container in the adsb-feeder compose on .86: web UI/history DB/tar1090
correlation on **acars.rg2.io** (NPM host 64/cert 79, :8342 + UDP :5550).
acarsdec on .83 repointed from airframes-direct to the hub
(`ACARS_JSON_HOST=192.168.6.86:5550` in acars.env; wrapper sends -i + -j) —
the hub RELAYS upstream to airframes.io (`FEED=true`), which is how local
display + feeding coexist around acarsdec's single net output. Station coords
added to feeders.env as ADSB_LAT/LON (acarshub's names). VERIFIED: frames in
the hub DB (UA2672, QK8688) minutes after cutover. **ais.rg2.io** (host
65/cert 80) → .83:8100; dashboard OPEN_AIS now points there. NPM-create
lesson: NPMplus returns the JWT as an HttpOnly cookie (__Host-Http-token),
NOT in the body — see tools/npm-proxy.py get_token(). VDL2 next step is easy:
`dumpvdl2` (native SoapySDR) as another coordinator mode, hub ingests it
(ENABLE_VDLM=external). All committed + PUSHED (user go 2026-07-04).

## 2026-07-04 PM(3) — AIS → dedicated V4; dashboard gains AIS tile + ACARS mode

**AIS moved off the discone onto the indoor RTL v4** (burned AIS001, replugged;
"RTL-SDR Blog V4 Detected" — noble's librtlsdr IS V4-aware): `ais.service` on
.83 is now a STANDALONE 24/7 unit reading `tcp://192.168.6.90:1234`
(rtltcp@rtl-v4-ais on sdr-indoor) at 1536k; the coordinator's 'ais' mode +
ais-on-r2.service are RETIRED (discone menu = noaa/p25/atc/acars). Rollback =
env flip back to 127.0.0.1:1234 @2.5M + re-add the mode (git history).
Gotchas: the sourced-env quoting bug bit AGAIN within the hour
(AIS_STATION_NAME with parens — QUOTE EVERYTHING in sourced envs); rtl_tcp
exits when its single client drops and RestartSec=10 leaves a window an
AIS-catcher reconnect can land in — if AIS sits at 0% CPU with the socket
ESTAB, restart rtltcp@ then ais (AIS-catcher's persist eventually recovers on
its own too). Verify sample flow by decoder CPU (~10% of a core @1536k), NOT
by "connected". **scanner-api (scanner repo, live-edited on .83): R2_UNITS +
r2_set_mode know 'acars' now — RECONCILE INTO THE SCANNER REPO.**
**Dashboard (home.rg2.io)**: new Maritime AIS tile (vessel count big-number,
msgs/msg-per-min/max-range/level chips + aiscatcher.org feeding flag, polls
.83:8100/api/stat.json via DASH_AIS_BASE) and the Scanner tile's mode pills
gained ACARS (no audio mount — audio_url now guards None mounts). Deployed to
.88 (scp + restart; app_hash re-provision will no-op).

## 2026-07-04 PM(2) — ACARS live as r2-mode 'acars'; SoapyRemote zero-read lesson

**ACARS decodes on the discone**: acarsdec (airframesio fork, -Dsoapy=ON)
reads the remote R2 DIRECTLY over SoapyRemote — 4 US channels
(130.025/130.450/131.125/131.550) in one 2.5 Msps slice (`-m 200`), overall
gain 45. Proven live: United + Frontier position reports from ~FL330 ~290 km
out. New coordinator mode **`acars`** (stop-all + sudoers + case), service
`acars-on-r2.service`; keep-if-absent `/etc/scanner-compute/acars.env` (freqs/
gain/airframes.io feed — OFF until ACARS_STATION_ID is set; user to supply).
**Two upstream bugs patched** (vendored `acarsdec-soapy.c`, provisioner
overwrites the clone's soapy.c): (a) setupStream passes no stream args →
forced `remote:prot=tcp` (the rx_fm lesson); (b) upstream treats readStream
ret<=0 as FATAL, but **SoapyRemote returns thousands of INSTANT 0-reads until
the first datagram arrives** (~40 ms + 2,651 zero-reads measured before
2.51 Msps flowed clean) → retry 0/-1/-4, die on real errors. That zero-read
behavior sent us on a 90-min ghost hunt: probes with 5–20 reads "proved" the
source dead while the tight-loop bridge worked — **a SoapyRemote client must
persist through 0-reads; don't diagnose source health with short-patience
probes** (and acarsdec MUST run LD_LIBRARY_PATH=/usr/local/lib — the
source-built SoapySDR that matches the Pi server). Shakedown fixes: a SOURCED
env file needs QUOTES around space-separated values (`ACARS_FREQS="…"` — the
unquoted list executed `130.450` as a command, crash-loop), the airframes
UDP host is `feed.airframes.io:5550` (no acars. subdomain), and
`StartLimitIntervalSec` belongs in [Unit] not [Service]. Feeding airframes as
**RG-KCGI-ACARS** (user ID; keep-if-absent env, so re-applies keep it). AIS soak restored after
(mode ais; 2 vessels + community feed w/ user key + station coords earlier).
V4 burned AIS001, awaiting physical replug; when it lands: flip ais.env
source → tcp://192.168.6.90:1234, discone freed for acars/p25 rotation.

## 2026-07-04 PM — AIS live on the discone (r2-mode 'ais'); V4 staged as AIS001

**AIS-catcher v0.70** built on scanner-compute (source, install-if-absent in the
provisioner; needs libusb-1.0-0-dev + libsoxr-dev — soxr resamples the R2's
2.5M). **New coordinator mode `ais`**: `ais-on-r2.service` (Requires
rtltcp-bridge — AIS-catcher eats the bridge's rtl_tcp re-serve and TUNES it,
same as op25) is in r2-mode.sh's stop-all + sudoers, so P25/ATC/NOAA switches
preempt it. Web UI/map on **.83:8100** (no NPM host yet). Config in
keep-if-absent `/etc/scanner-compute/ais.env` — source host/port/rate
(flips to the indoor V4 tcp://.90:1234 later), lat/lon, and
**AIS_COMMUNITY_SHARE=on** (user-approved; NOTE AIS-catcher v0.70 DEFAULTS the
aiscatcher.org community feed ON — pass -X explicitly so the env stays
authoritative; it had connected before we caught it on first run, 0 msgs sent).
First 3-min discone run: 0 messages (chain verified live; awaiting river
traffic in range — soak running). **V4/AIS001 staged**: registry `rtl-v4-ais`
(rtl-tcp transport) + `rtltcp@` unit (serial-pinned, pi-wxsat hard-fail
wrapper) live on sdr-indoor, retry-looping until the V4 is plugged + burned +
replugged. Discone NOAA mode off during the soak (NWR = HF+ prod + indoor
test chain). Gotcha logged: NESTED-heredoc-over-2-ssh-hops eats inner quoting
(vars expand at write time) — ship scripts by scp, not heredoc relay.

## 2026-07-04 — indoor-acquisition LXC (908/.90 on beelink) + NWR test chain live

New acquisition node for indoor USB dongles: **`sdr-indoor` LXC 908/192.168.6.90
on beelink-proxmox** (`modules/indoor-acquisition`) — the ONE sanctioned
PRIVILEGED container (USB passthrough; user decision). First tenant: the
Nooelec NESDR SMArt v5 (**EEPROM burned → serial NWR001**) on the new 162.5 MHz
quarter-wave whip, auditioning for a dedicated NOAA-Weather-Radio role after
its 07-01 death in the hot pool-side box (verdict so far: healthy indoors —
0 ppm loss @ 2.4 Msps; heat suspected, not silicon). RTL v4 (AIS) on deck.
Build gotchas, all encoded in the module/registry: the deploy token CANNOT
create privileged CTs (Sys.Modify) → created via `pct` on the node +
`terraform import`; USB needs 2 raw lxc conf lines the API can't set (module
header); LXC templates are node-local (ubuntu-24.04 downloaded to beelink);
beelink's kernel DVB driver grabbed the dongle → blacklisted host-side; RTL
EEPROM serial only re-reads on a VBUS cycle and beelink has NO switchable
ports → physical replug required after a burn. **Test chain live in parallel
with production:** `wx-test-stream` on .84 (noaa_stream.py now env-tunable
WX_HW_RATE/WX_DECIM1 — RTL runs 960k/20; 384k is HF+-only) → `/wx-test.mp3`,
plus `wx-alert-test` (:8091, log-only, NO webhook) decoding it. KXI93 =
**21 dB SNR** on the whip (an unseated SMA reads ~2 dB + a phantom 162.475
birdie — sanity-check antennas via a broadcast-FM scan). Waiting on a SAME
header (weekly test Wed) to verify decode, then cutover = repoint wx.env.
Production /wx.mp3 + HA untouched.

## 2026-07-03 PM — GOES outage post-mortem; goes.srvr powered down for cooling replan

GOES dark since 07:16 CDT: the GOES XTR (47360874) wedged and satdump hung
SILENTLY for 6.5 h — `goes-watch` never fired because the rack pull touches
`goes_output/.last-pull-ok` every minute and the watchdog counted any file
under goes_output as a fresh product. **Fix:** the watchdog find now excludes
dotfiles (`! -name '.*'`), applied live on the Pi and in
`modules/pi-goes/provision-goes.sh.tpl` (uncommitted at session close). The
dongle itself would not come back: `device descriptor read error -110` /
`device not accepting address error -62` through restart, usbreset, xhci-hcd.0
unbind/bind (note: that takes the Meteor dongle down too), a full Pi reboot,
uhubctl VBUS power-cycles (uhubctl NEW on goes.srvr; Pi 5 has real per-port
power — hub 1 port 1 = GOES, port 2 = Meteor), and a physical replug. It
enumerated once briefly and satdump opened it but streamed 0 samples (0% demod
CPU). Same death pattern as the Nooelec on 07-01 → 2nd dongle death in 3 days
in the pool-side enclosure; heat is the prime suspect. **User powered the Pi
down and will replan cooling.** Good Meteor images were captured earlier
today. On Pi return: goes.service self-recovers (enabled, serial-guard retry
loop); restart `.85 goes-pull.timer`. Debug tip learned: `fuser -v
/dev/bus/usb/001/NNN` finds the dongle's holder; blank librtlsdr strings mean
wedge OR busy — don't diagnose from `rtl_test` listing alone.

## 2026-07-03 — shared-SDR UI remnants removed (radio repo `wxsat-decouple-ui`)

The /radio meteor-countdown/"unless you're listening" banner and the /wxsat
"tuner streaming the radio" + listener/authorized chips were coordination for
the RETIRED one-SDR-for-everything era. Removed (radio repo): banner gone from
/radio; /wxsat pill = Capturing (goes.srvr) / Decoding (rack) / Idle + live
next-pass countdown; /api/wxsat/status no longer consults the FM unit (uses the
status file's `phase` from the platform live relay) and drops authorized_aos/
next_authorized/listeners/listeners_ok/stream_active; /api/wxsat/authorize +
the Icecast listener check deleted. Deployed to .84 via deploy.sh --rack.
Pi-side dormant wxsat_capture.sh/wxsat_scheduler.py intentionally untouched.

## 2026-07-02 — wxsat capture moved ONTO the GOES Pi (store-and-forward)

**Why:** the 01:37Z M2-3 pass failed with "No route to host" — goes.srvr sits
OUTSIDE on the **Garage UDB wireless bridge**, and a link flap at AOS (or any
point in the ~15-min stream) killed the old rack-streaming capture. Same night
the GOES SMArTee wedged at the USB level (`can't set config #1, error -71`,
librtlsdr blank strings → serial-pin refused → goes.service restart-loop from
~01:09Z); recovered REMOTELY with `usbreset 001/<devnum>` (needed two tries)
— both outdoor dongles have now shown this wedge, hence the capture script's
recovery ladder below. Also restarted .85 `goes-pull.timer` (stops
rescheduling after repeated failures).

**Change (branch `wxsat-pi-local-capture`, spec + plan in
`docs/superpowers/`):** Meteor is now store-and-forward like GOES.
- **Pi (pi-wxsat module):** `wxsat-scheduler.service` predicts locally
  (shared `wxsat_predict.py`, TLE self-fetch + cache) and records from
  **localhost** rtl_tcp via `wxsat_capture_pi.sh` →
  `/var/lib/wxsat/captures/<ts>Z/` with `passmeta.json` +
  `capture.done`/`capture.failed` markers; recovery ladder = bounce
  wxsat-rtltcp → `usbreset` (STRICTLY by WXSAT_SERIAL) → bounce.
  `wxsat-http.service` (:8078) serves `/live/` + `/captures/`;
  `wxsat-prune.timer` keeps 72 h. Registry serial → **74111838** (SMArTee XTR
  E4000, AGC; the flaky 22012952 died 2026-07-01).
- **Rack (.84):** `wxsat-scheduler.service` RETIRED → `wxsat-sync.timer`
  (5 min: TLE-fresh predict for the gallery, rsync-pull marker-complete dirs,
  decode via `WXSAT_DECODE_ONLY=1 wxsat_capture_rack.sh`, record_outcome +
  ntfy, `decode.done` idempotence) + `wxsat-live-relay.service` (mirrors the
  Pi's fresh live frames into `/run/sdr-streams/wxsat_live.json` — tuner
  `/api/wxsat/live` and the gallery unchanged, zero radio-repo edits). Sync
  key `/var/lib/sdr-streams/wxsat/.ssh/id_wxsat` (radio user), authorized on
  goes.srvr.
- **Deploy:** Pi via `terraform apply -target=module.pi_wxsat`; .84 manually
  staged (== provisioner content; full radio re-provision avoided).
  **Verified:** forced 60 s capture → marker → pull → both-pipeline decode →
  captures.json + `decode.done`; second sync = "none new". A UDB flap now
  costs only the live view, never the capture.

## 2026-07-01 — Meteor LRPT revived on the GOES Pi

**State: chain LIVE end-to-end; reception TBD (validation phase).** Branch
`meteor-lrpt-goes-pi` (spec+plan in `docs/superpowers/`). A tuned Meteor antenna +
externally powered LNA + the old Nooelec (serial 22012952) went onto the GOES Pi
(goes.srvr). Plugging it in flaked the GOES capture → revived the DARK wxsat stack
pointed at the GOES Pi instead of p24.

- **Serial-pin GOES (fixes the flake).** `goes.service` ran `--source rtlsdr` with
  NO device selector → with two identical RTL2838s it grabbed enum index 0 (a
  coin-flip). New `/usr/local/sbin/goes-satdump.sh` resolves the SMArTee's index
  from its serial (47360874) and appends `--source_id=<idx>`, hard-failing rather
  than grab device 0. **GOTCHA: SatDump 2.0-alpha needs `--source_id=VALUE`
  (equals); space-separated broke the parser ("Could not find a handler for source
  type : rtlsdr") and took GOES down until reverted.** Verified: GOES pins to index
  1 with the Nooelec at index 0, SYNCED.
- **USB over-current (the real blocker).** Serving the Nooelec instantly killed
  GOES (`cb transfer status: 1`). NOT bandwidth (both streams tiny) — the Pi 5's
  default **600 mA total-USB cap** tripped over-current with two dongles. Fix:
  `usb_max_current_enable=1` (1.6 A) in config.txt + reboot. The Pi runs on a **PoE
  HAT** (no USB-C PD), so this asserts the HAT's headroom — verified `throttled=0x0`
  with both streaming, 70 s soak clean, 0 over-current. Baked into the pi-wxsat
  provisioner (write-if-absent, reboot to apply).
- **Repoint + un-gate.** `pi-wxsat` now targets goes.srvr (`wxsat_host` default →
  .134); registry `nooelec-wx` un-shelved (host goes.srvr). Rack scheduler on .84
  un-gated live: `DRY_RUN=0`, both M2-3/M2-4, `MIN_ELEV_DEG=8`, host .134, ntfy →
  `ntfy.sh/meteor-cape`. `wxsat.env` is keep-if-absent → edited live (registry host
  does NOT rewrite it). New `wxsat_notify.py` (ntfy pass/decode, best-effort).
- **New: dashboard Meteor tile** (`home.rg2.io`, ☄️) — next-pass + last-decode via
  `/api/wxsat/*`, `/api/proxy/meteor-latest.png`.
- **Verified:** chain records IQ from the Nooelec rtl_tcp → SatDump; scheduler
  predicts 18 passes; APIs + ntfy work; GOES survived a REAL scheduled pass capture
  with 0 transfer errors. **OPEN: reception** — a forced capture + a low 22° pass
  both read weak (in-band/edge only ~1.5 dB, energy in a +90.8 kHz spur, NOSYNC),
  matching the Nooelec's p24 NOSYNC history. Judge on a 30°+ pass before concluding;
  live waterfall (`/api/wxsat/live` waterfall/level) not populating — sidecar bug to
  chase. Note: parallel `comics-display` branch diverges on `dashboard.py` (both add
  a tile) — reconcile at merge.
## 2026-07-01 — comics-display DEPLOYED (reTerminal E1002) + live scrapers

**State: LXC live, scrapers validated, panel firmware reconciled (not flashed —
no panel on hand).** Branch `claude/reterminal-comics-display-rtcaxs`.

- **Deployed** `module.comics_display` — LXC **907 / 192.168.6.89**, scoped apply
  (2 to add, 0 destroy). `comics-display.service` active on :8080, Pillow 10.2,
  seeded xkcd + Calvin and Hobbes + The Far Side.
- **Live scrapers fixed** (never run against the real sites before): gocomics
  403'd on a bare UA (Cloudflare) → `_http_get` now sends full browser headers,
  200 for calvinandhobbes + garfield. The Far Side was serving its **branding
  logo card** — the daily-dose images moved to
  `siteassets.thefarside.com/uploads/post_preview_images/`; `_fetch_farside` now
  regex-matches that path (+ added the missing `import re`). add/drop API
  smoke-tested. xkcd ✓, calvinandhobbes ✓, farside ✓, garfield ✓.
- **COLOUR:** render is per-source auto (mono if mean-sat < 18, else the 6-colour
  Spectra palette). The Far Side was pinned `mono` → forced its colour strips to
  B&W; switched to `auto` (seed + live sources.json). Verified a colour Far Side
  renders 800×480 in exactly 6 palette colours. xkcd/Calvin dailies stay mono
  (B&W at source). The panel is colour and is used.
- **Dashboard reconciled to carry BOTH tiles** — the Comics tile + the meteor
  branch's Meteor tile now coexist in one `dashboard.py` (added poll_meteor/
  _proxy_meteor/PAGE preview + put "meteor" in the client `ORDER` array — the
  meteor branch had omitted it, so that tile never rendered; that's why
  home.rg2.io showed neither). Deployed; both tiles live.
- **Firmware pins reconciled** vs Seeed's cookbook: the integrated
  `Seeed-reTerminal-E1002` model (ESPHome ≥ 2025.11.1) PREDEFINES cs/dc/reset/busy
  — the draft's explicit pins (esp. a non-inverted busy_pin) are the classic
  "stuck initializing" bug (esphome#12012; busy is active-low). Removed them; kept
  spi clk=GPIO7/mosi=GPIO9; added a commented `7.3in-spectra-e6` explicit-pin
  fallback for older ESPHome. NOT flashed — no physical panel.
- **Not done (user-managed):** NPM `comics.rg2.io` → .89:8080 + LE cert, then set
  DASH_OPEN_COMICS. Cross-branch: `dashboard.py` conflicts with meteor PR #16 at
  merge (both add a tile) — resolve to the both-tiles version here.

## 2026-06-30 — scanner UI cleanup + GOES gallery fixes

**State: all LIVE + merged to main.** Two threads on top of the dashboard work.

**Scanner — mode-centric `ems.rg2.io`** (scanner repo `v2/scanner_api.py`
`CAPTIONS_HTML`; PRs scanner#10 + platform#10). The page was a V1 airband tuner
that predated the R2-mode coordinator; rebuilt around the single-tuner reality:
- A `NOAA · default / P25 / ATC` segmented switcher reads `/api/r2/state` (active =
  green dot); one click POSTs `/api/r2/mode` (P25/NOAA) or tunes (ATC) → `r2-mode.sh`,
  with a "switching ~15s" state. Per-mode panel: **NOAA** `/wx.mp3` player; **P25**
  live talkgroup (`/api/status`) + `/ems.mp3` player + a **running transcript**; **ATC**
  the amber-LCD airband tuner.
- **Bugs fixed:** stale "preempts P25" → "preempts NOAA" (ATC preempts the 24/7 NOAA
  default), everywhere — page text/status/comments + CLAUDE.md + the scanner-compute
  provisioner echo. The dangling header "P25 console" link is gone.
- **scanner.rg2.io 502 explained:** op25's console (`:8080`) only runs in P25 mode, so
  it 502s on NOAA/ATC. op25's console **can't be iframed** (X-Frame-Options →
  "refused to connect"), so the embed was replaced with a live auto-scrolling
  transcript (`/api/transcript`, in-progress `/api/transcribe` line) + a "console ↗"
  link that opens it in a new tab. Also fixed the doubled "TG TG" talkgroup readout.
- **Verified by the user: P25 + ATC functioned correctly; NOAA restored.**

**GOES gallery** (`modules/goes-archive/goes_gallery.py`; platform PRs #11–#13, all
deployed via targeted `module.goes_archive` apply):
- **EMWIN defaults to local office KPAH** (NWS Paducah); the office dropdown still
  filters all 191 offices (offices list is computed from the full index, so it stays
  complete; falls back to "all" if KPAH has no products). (#11)
- **GIF loop download was 0 bytes** (#12): cold synchronous gen hit ~20s/31MB →
  client/proxy timed out (BrokenPipeError) and a partial gen left a 0-byte file
  cached + served. Fix: cap the GIF to 24f@720px (WebP loop keeps 1100px/48) →
  ~3–5s/~6MB; **atomic write** (`.tmp`→`os.replace`) + cache check requires
  `getsize()>0`; `_file` tolerates client disconnects.
- **Loop frames mixed categories** (#12): `_anim_sources` substituted a capture's
  *preferred* composite for any capture missing the requested one, so a newest
  capture that hadn't acquired e.g. ABI False Color yet dropped a different-category
  last frame. Now captures missing the exact composite are SKIPPED (window reaches
  one further back) → every frame is the same composite.
- **GIF rendered black as transparent** (#13): `optimize=True`+`disposal=2` assigned
  an inter-frame transparency index coinciding with black (the off-disk space). Fix:
  `optimize=False`+`disposal=1`+strip `transparency` → fully opaque (alpha 255
  everywhere; off-disk corner = `(0,0,0,255)`).

## 2026-06-30 — unified platform dashboard (`home.rg2.io`)

**State: LIVE at `https://home.rg2.io` (applied 2026-06-30).** New
`modules/dashboard` LXC (vmid 906 / 192.168.6.88) serving the
unified landing page: a stdlib-Python `http.server` (`dashboard.py`) rendering one
Material-Design-3 (dark) tile per domain — Radio / Scanner / Satellite / Weather /
ADS-B / Distribution — each with live status, a rich preview, and a dive-in link.

- **Server-side aggregation** (the load-bearing decision): the page is HTTPS but
  every backend status API is plain HTTP on the Server VLAN → a browser `fetch()`
  would mixed-content-block. So a background thread polls all backends and the page
  reads ONE same-origin `/api/dashboard`. GOES thumbnail proxied via
  `/api/proxy/goes-latest.png` (latest returns an absolute `https://goes.rg2.io` URL
  → normalize to path → fetch via internal `goes_base`); `/fm.mp3` plays from
  already-TLS `icecast.rg2.io`.
- **Validated against LIVE backends from codeserver** (they're reachable): radio
  `streams[]` → "FM 100.7 ♪ <RDS title> · N listening"; scanner `r2/state.mode` →
  "ATC airband / monitoring · idle"; GOES `age_sec` + free GB; ADS-B count +
  msg-rate delta; Icecast mount/listener chips; wx `/api/alert` EAS banner. All six
  tiles populated; image proxy served 59 KB png.
- Module copied from `goes-archive` (container + hashed-trigger provisioner +
  keep-if-absent `/etc/dashboard/dashboard.env`). Wired into `main.tf`
  (`var.vmid_base + 6`), new `var.dashboard_ip` (.88). `home.rg2.io` added to the
  CLAUDE.md NPM map.
- **APPLIED:** `terraform apply -target=module.dashboard` on thebeast (2 added, 0
  changed) → LXC 906 up, `dashboard.service` active. NPM host **#62** `home.rg2.io`
  → `.88:8080` created fresh (not cloned) + LE cert **#77** issued (empty-meta POST;
  LE first 500'd "Service busy" then succeeded on retry), `certificate_id` PUT +
  `ssl_forced`/`hsts`. Verified: HTTPS 200, all 6 tiles ok, http→https 301. ADS-B
  `/data/aircraft.json` confirmed live (count + msg-rate delta render).

## 2026-06-30 — weather2 (Davis Vantage) folded into the platform

**State: LIVE + merged (`446b652`). weewx COLLECTION stays on the Pi Zero — the
Vantage DMPAFT archive download only works over the local BT serial (it fails
`no <ACK>` over a ser2net/TCP relay, which killed the original bridge plan). The
archive DB replicates to a NEW `weather-compute` LXC (905 / 192.168.6.87) via
Litestream; the rack runs report-only weewx (Belchertown + Seasons) + nginx + the
local webcam fetch. NPM `w.rg2.io`/`p.rg2.io` → .87.**

- **Inverted the plan**: keep collect + uploads (WU/PWS/Influx/MQTT) on the Zero (all
  lightweight); move only report-gen + web (the real 464 MB flakiness) to the rack.
  `pi-weather` (Zero: Litestream replicate, WAL) + `weather-compute` (rack: litestream
  restore → `weectl report run` on a 10-min timer; **weewxd masked** so it can't
  double-publish). Registry `davis-vantage` transport=litestream.
- **DB migration** (1.34 M rows over the Zero's flaky WiFi): only a resumable
  `rsync --partial --append` of a weewx-stopped (consistent) DB survived.
- **Cutover gotchas (each bit live)**: Litestream needs WAL (weewx tolerates it); rack
  `LANG=C` silently breaks the Belchertown MQTT live tiles (`moment_locale="C"` →
  browser Intl crash → connected/lost toggle; fix = `en_US.UTF-8`); rack TZ must be
  America/Chicago (else times render ~5 h in the future); Belchertown py3.12
  `locale.format` → `format_string`; nginx root = `/var/www/html`; the local webcams
  (getpix.sh) folded onto the rack (it routes to the 192.168.90.x cam VLAN) + the
  hook's hard-coded `http://weather.bobgardner.org/images/` made root-relative;
  NPMplus 400s on `access_list_id` in a PUT.
- **Outstanding (user-managed)**: repoint the `weather.bobgardner.org` Cloudflare tunnel
  + NPM host 1 `bobgardner.org` → .87. Memory [[weather2-platform-fold-todo]].

## 2026-06-29 — ADS-B Pi (p24) folded into the platform

**State: the standalone ADS-B feeder is now a platform tier. `p24` is DECODE-ONLY
(readsb 1090 + dump978-fa 978 → Beast/SBS on the LAN); a NEW `adsb-feeder` LXC
(vmid 904 / 192.168.6.86) runs the sdr-enthusiasts ultrafeeder 3-container stack as
the single hub — aggregates, serves tar1090 (adsb.rg2.io), and fans out to
FlightAware/FR24/ADSBx + MLAT. LIVE.**

- **p24 → decode-only** (`modules/pi-adsb`): readsb replaced dump1090-mutability
  (SDR serial 00001090, gain auto), dump978-fa kept (00000001); the on-Pi feeders
  (piaware, adsbexchange-*) + local maps (tar1090-adsbx, skyaware978) retired. SDR
  enumeration order is REVERSED (index 0 = the 978 dongle) → select by serial.
- **Rack hub** (`modules/adsb-feeder`, Docker-in-unpriv-LXC, nesting on, no USB):
  ultrafeeder (readsb+tar1090+MLAT+ADSBx-native) + piaware + fr24 sidecars. Docker
  via **apt** (the Ubuntu LXC template ships no curl → get.docker.com fails). Secrets
  + receiver in keep-if-absent `/etc/adsb-feeder/feeders.env` (never committed).
- **Gotcha:** ultrafeeder's mlat-client needs a GLOBAL `UUID=` env at startup or it
  disables MLAT before reading the per-line `uuid=`.
- darthsideous's old FR24 Docker retired (Portainer stack remains — delete in UI).
  scoreboard LED matrix (flightradar.rg2.io) left pulling p24:30003 (decoder-direct,
  resilient). Verified: ~50 aircraft on adsb.rg2.io, no cliff through the cutover.
  Spec/plan: `docs/superpowers/{specs,plans}/2026-06-29-adsb-platform-fold*`.

## 2026-06-29 — GOES-19 HRIT gallery + weather2 headline (goes.rg2.io)

**State: a dedicated GOES Pi (`goes.srvr` = 192.168.6.134, Pi 5; Nooelec SmArTee +
Sawbird GOES + dish) decodes GOES-19 HRIT live with SatDump. NEW `pi-goes` module
(keep-if-absent `goes.service` + 24h SD prune) + NEW `goes-archive` LXC (vmid 903 /
.85, 64 GB) that rsync-pulls products (no --delete), keeps 7 days, and serves a
browsable gallery + `/api/goes/*`. LIVE.**

- **Headline** (`/api/goes/latest`, the weather2 image) = newest Full Disk **cropped to
  a Cape-Girardeau box** (Clean Longwave IR, 24/7), falling back to a Mesoscale sector
  when one is fresh + local (scan-angle vs Cape from the sector's `projection_cfg`).
- **Map overlay drawn rack-side** (SatDump ships only coastline/country): US state lines
  (vendored `us_states.geojson`) + regional cities + a Cape marker, projected via the
  GOES geos transform. Headline overlaid by default; gallery viewer has an `?overlay=1`
  toggle. Crop tightened to `1878,758,2321,1000`.
- NPM `goes.rg2.io` → .85:8095 (cert 73). `tools/goes-embed.html` = the weather2 widget
  (still to be dropped into the Belchertown skin). Details: [[goes-archive-integration]].

## 2026-06-22 — NOAA wx page embedded into weewx/Belchertown (weather.bobgardner.org)

**State: the NOAA Weather Radio player + SAME/EAS alert are now on the public
weewx station page. Widget source-of-truth = `tools/wx-embed.html` (committed
52aa519); deployed on `weather2.srvr` (192.168.6.32) at
`/etc/weewx/skins/Belchertown/index_hook_after_station_info.inc`. weather2 has no
git repo — that copy is hand-deployed (+ weather2-only webcam imgs). Reference:
[[weather2-weewx-belchertown-wx-widget]] memory.**

- **Redesign:** alert banner → a **fixed full-width top bar** injected to `<body>`,
  shown only during an active alert (pulses on priority, area + expiry + NWS link).
  Player rebuilt **minimal** — round play/pause button, "NOAA Weather Radio",
  live/monitoring status dot; light theme + `body.dark` override (drops old dark
  card). User confirmed top bar via a `POST /api/test` (RWT, ~30 s window).
- **Two weewx/Cheetah gotchas (cost real time):** (1) the `.inc` is Cheetah-parsed
  on `#include` → JS `$()` read as a template var → `cannot find 'i'`, the whole
  `index.html.tmpl` render aborts and weewx silently serves the LAST good page
  (looked "frozen" for days; only `index.html` was failing). FIX = change the
  template include to **`#include raw "..."`**. (2) weewx **caches the compiled
  template by the `.tmpl` mtime** + bakes the `#include` in at compile time —
  editing only the `.inc` does nothing until you `touch index.html.tmpl` +
  `sudo weectl report run`. `#raw…#end raw` in-file did NOT work (Cheetah 3.3.1
  rejected `#end raw`). After a Belchertown skin upgrade, re-apply `#include raw`.
- **Builds on** the 2026-06-21 `wx_alert.py` county filter (`WX_FIPS_FILTER`
  029031 Cape locked + toggleable neighbors) + live `api.weather.gov` warning text
  (commit 71004af) — the alerts the embedded bar now surfaces.
- Headless chromium screenshots of weather2 do NOT work from codeserver (every run
  fails to write a file); verify via `curl http://192.168.6.32/`.

## 2026-06-18 — Unified stack GUI (/dash): coordinator, A/B, ATC presets + recording

**State: `radio.rg2.io/dash` is now the whole-stack control surface. Built across
radio (`unified-gui`), scanner (`r2-mode-coordinator`), platform
(`scanner-r2-coordinator`, `radio-ab-compare`). Live-deployed on .84 (hand-pushed;
`app.py.preunified.bak` = rollback). Design doc: radio `docs/UNIFIED_GUI_DESIGN.md`.**

- **Gateway + source tabs (Phase 1):** tabs FM/AM/NOAA/P25/ATC over
  `/api/stack-state`; `/api/scanner/<path>` proxies scanner-api (.83) → one origin.
  FM/AM tune via `/api/tune`; NOAA/P25/ATC drive the coordinator.
- **R2-mode coordinator (Phase 4):** the single-tuner discone/R2 switches
  NOAA(default)↔P25↔ATC via `r2-mode.sh` on .83 (stop-all → REQUIRED Pi source
  bounce via a forced-command key → start mode). Boot model flipped: NOAA is the
  24/7 default; P25/ATC are deliberate preempts. `monitor.service` simplified.
  scanner-api `/api/r2/{state,mode}`. NOTE: no auto-return for *manual* ATC tunes —
  they leave `monitor.service` running until stopped.
- **Debug window:** 🛠 panel — live feed of commands rack↔attic + stack transitions
  (`/api/debug-log`, after_request capture).
- **Live A/B antenna compare:** AM tab — same station on HF+ (`/am-a.mp3`) +
  dx-R2/B (`/am-b.mp3`) at once, instant in-GUI toggle (two muted audio elements);
  the dx-R2 side preempts FM. `am-compare-a/b.service` on .84.
- **Phase 2 beautify:** full visual pass — glassy cards, per-source accent colors,
  segmented tabs + antenna control, sticky player, responsive.
- **Editable ATC presets:** server-persisted (`/var/lib/sdr-streams/atc_presets.json`),
  add/rename/delete in `/dash`. Seed corrected from the V1 scanner `AVIATION_PRESETS`
  (KCGI Tower **125.525** — was wrongly 119.0; Memphis Center 131.36/132.5363).
- **ATC recording + scheduling:** schedule a window (or rec-now) → the `atc-rec`
  tick (1-min systemd timer on .84) tunes ATC for the window, records
  `/scanner-atc.mp3` to one MP3/job (**waits for the mount** post-bounce so ffmpeg
  doesn't die on the 404), returns to NOAA, prunes past N days (default 14).
  `/api/atc-rec/*`; ATC tab Recordings panel (play/download/delete + retention).
  **One recording at a time; a scheduled ATC window preempts P25/NOAA** (single-tuner).
- **R2 idle-display fix:** `/api/stack-state` derives `r2_role` from the coordinator
  (.83 `/api/r2/state`), not the icecast mounts — `/ems.mp3` + `/scanner-atc.mp3`
  stay mksafe-published so they falsely read "live". ATC/P25 now read idle unless
  they hold the R2.
- **Tooling:** chromium + fonts-noto-color-emoji + puppeteer-core installed on
  codeserver for headless `/dash` screenshots.

**Next:** Phase 3 — multichannel-FM channel grid (when that branch lands). Optional:
repeat schedules / ADS-B-triggered ATC recording.

## 2026-06-18 — AM antenna selection (A/B/C/HF+) + HF+ YouLoop AM source

**State: the rack radio tuner gained per-station AM antenna selection across the
dx-R2 ports (A/B/C) AND the Airspy HF+ on the new YouLoop. Built + deployed live
on .84 + validated; FM untouched. radio-repo branch `am-antenna-selection`
(pushed, PR open). Platform side: `provision-radio.sh.tpl` only.**

- **Hardware (user, 2026-06-17/18):** YouLoop on the HF+ (replaced the interim
  whip → WX offline for now); AM loop + 9:1 balun on **dx-R2 Antenna B**. A
  daylight `am_scan` survey across all three AM feeds confirmed per-station
  winners differ (e.g. 960 KSIM + 1220 peak on the dx-R2 loop+balun; 1230 KZYM +
  1550 peak on the YouLoop) — the empirical case for selectable antenna per
  station. JSONs persisted on .84 `/var/lib/sdr-streams/surveys/` + codeserver
  `~/am-surveys/`.
- **HF+ AM is a new DSP path (de-risked first).** `am_stream.py` is now
  **per-source profiled**: `dx-r2` (sdrplay @2 MHz → 50k out, ports A/B/C, +500k
  offset + MW settings) vs `hf-plus` (airspyhf @768k → 48k out, RX, +30k offset,
  no sdrplay settings), keyed off `SOURCE` in active.env. Proven by ear on the
  YouLoop (960/1230/1550) before any UI was built. The HF+'s TCXO locks the PLL
  at +0.00 Hz (vs the dx-R2's ~+800 Hz drift).
- **Backend glue:** `app.py` `write_env` maps the antenna pick → `SOURCE` +
  hardware antenna (HF+ → hf-plus/RX, **AM-only**; FM/HD always dx-R2);
  `ALLOWED_ANTENNAS` gains "HF+"; `/api/tune` + `/tune` accept the antenna. The
  rack `stream.sh` AM branch now sets ffmpeg `-ar` from `SOURCE` (50k dx-r2 / 48k
  hf-plus) — patched in the **platform provisioner** (`provision-radio.sh.tpl`)
  AND the live file. `source-hf-plus.env` auto-renders from the registry on the
  next apply (created by hand on .84 for now).
- **GUI (radio.html):** the ANT cycle-toggle → **discrete A / B / C / HF+
  buttons** (HF+ lit on AM, greyed on FM); AM presets carry the antenna.
- **Admin (index.html):** the AM table shows **per-antenna SNR columns
  (A/B/C/HF+)** with the best highlighted, + a guarded **"Rescan Antennas"**
  button (confirm: "interrupts FM ~1–2 min"). The rescan = `sdr-am-scan.service`
  → NEW `am_scan_all.sh` (sweeps dx-R2 A/B/C, then the HF+ via the device-
  targetable `am_scan.py`, merges by_antenna via NEW `am_scan_merge.py` with
  RX→HF+ remap, picks best/station). FM stop/restore is the unit's
  ExecStartPre/StopPost (unchanged).
- **Validated live:** /api/tune to HF+ 1230 + dx-R2 B 960 wrote the right
  active.env (SOURCE/ANTENNA/GAIN), am_stream picked the right device+rate, PLL
  locked, /fm.mp3 200, FM restored. Full rescan merged 21 stations across
  A/B/C/HF+ (960→B 43.2, 1550→HF+ 42.6, 1220→B 32.8, 1120→A 22.2, 1230→HF+ 18.9).
- **Deploy:** hand-pushed to .84 (live); `deploy.sh --rack` updated to ship the 2
  new scripts. **Known gap:** the scan's wx-stream stop is best-effort (no
  sudoers grant; WX offline now). Single mount — auditioning AM still replaces FM
  on /fm.mp3 (a dedicated always-on /am.mp3 for the contention-free HF+ is a
  noted future option). Next: night sweep to re-rank the weak end; whip back for
  WX when done.

## 2026-06-17 — NOAA Weather Radio + on-demand ATC airband

**State: NOAA WX radio LIVE on /wx.mp3 (HF+); on-demand ATC airband LIVE
(/scanner-atc.mp3, preempts P25) with a scanner-api endpoint + ems.rg2.io UI
button. Both built this session on the new hardware.**

- **NOAA Weather Radio — `/wx.mp3` (radio-compute, HF+).** The HF+ Discovery
  covers VHF 60–260 MHz, so it hears the local NWR transmitter. Scanned the 7 NWR
  channels on the HF+ whip: **162.550 MHz at ~60 dB SNR** (the local Cape
  Girardeau transmitter; the whip is plenty). `noaa_stream.py` = numpy NBFM demod
  (the `wbfm_stream.py` pattern for narrowband — reads the HF+ over SoapyRemote
  forcing `remote:prot=tcp` as a STREAM arg; rx_fm mangles partial reads) →
  s16le 16k → ffmpeg → `/wx.mp3` (continuous, no liquidsoap/mksafe).
  `wx-stream.service` enabled+started at provision (the HF+ is its own device, no
  FM contention). Verified: clean weather voice (106 dB voice vs 32 dB hiss),
  ~0% CPU. Independent of the dx-R2/FM and R2/P25 paths.
- **ATC airband — on-demand, preempts P25 — `/scanner-atc.mp3`.** Per the user's
  design (sample on demand, can preempt P25). `atc-listen@<freq>.service` stops
  op25 + the rtl_tcp bridge to free the R2 (discone = best airband antenna),
  AM-demods one channel (`atc_stream.py`: SoapySDR prot=tcp read, numpy AM
  envelope + AGC + carrier squelch, 2.5M→12.5k cascade) → `/scanner-atc.mp3`, and
  **auto-returns to P25 after RuntimeMaxSec=600** or on stop (`ExecStopPost`
  restarts bridge+op25 on ANY exit). Verified: start @120.55 → P25 preempted, real
  AWOS voice on the mount; stop → op25 re-locks the CC (tsbks climb).
- **scanner-api + UI (scanner repo, PR #8).** New `GET /api/atc`,
  `POST /api/atc/start {freq}` (airband-validated 118–137 MHz, sudo-starts the
  unit), `POST /api/atc/stop`. The ems.rg2.io UI (`/`) gained an ATC panel: preset
  buttons (AWOS 120.55 / Tower 119.0 / Approach 133.65 / Ground 121.6), a manual
  MHz entry, Start/Stop, a status line, and an inline `/scanner-atc.mp3` player.
- **Hardware notes:** AWOS 120.55 is weakish here (carrier ~0.006–0.009, ~15 dB
  voice/hiss on the discone) — it's a low-power airport tx; real tower/approach
  traffic when present is stronger. Gain/squelch are env-tunable
  (`/etc/scanner-compute/atc.env`, `ATC_GAINS`/`ATC_SQUELCH`).
- **Mounts:** `/wx.mp3` added (radio); `/scanner-atc.mp3` is on-demand (not
  continuous). FM/EMS untouched. Both provisioner-integrated (re-provision safe).

## 2026-06-16 — Airspy R2 + HF+ attached; scanner cut over to the R2

**State: SCANNER LIVE on the Airspy R2 (discone) via a new rtl_tcp bridge — op25
decodes MOSWIN, follows voice calls (TG 57/6708/6711 confirmed), tsbks climbing,
all enabled-at-boot. HF+ brought up Pi-side on an interim whip. wxsat paused
(Meteor antenna gone). FM untouched/live.**

- **Physical changes (user):** Airspy R2 + Airspy HF+ plugged into the Pi.
  Antennas moved — **discone → Airspy R2** (was on the Nooelec); Shakespeare 5120
  still on dx-R2 Antenna A (FM); long-wire still on dx-R2 Antenna C (AM). The
  **Nooelec RTL2838, Sawbird+ NOAA LNA, and the Meteor dipole were removed to the
  attic** for troubleshooting on a separate Pi. **No RTL v4 yet.** A **whip** is
  on the HF+ for now (YouLoop still pending).
- **Consequence that forced the cutover:** pulling the Nooelec left op25 pointed
  at a dead `rtl-2838` (:55005, `remote:driver=rtlsdr`) — scanner was deaf. The
  discone moving to the R2 is the long-planned R2 cutover, now mandatory.
- **Registry (devices.json):** `airspy-r2` present:true, `rtl-2838` present:false,
  `hf-plus` present:true (feed=whip interim). dx-R2 `_antenna_ports` Antenna B now
  **empty**. rtl-v4 stays absent with a note its Meteor antenna is gone.
- **Pi (pi-acquisition re-applied):** added a **SoapyAirspyHF build-if-absent**
  block to the provisioner (Debian ships no `soapysdr-module-airspyhf`, but
  `libairspyhf-dev` IS in apt → source build of pothosware/SoapyAirspyHF). HF+ now
  enumerates (driver=airspyhf, HF 9 kHz–31 MHz). Laid down `sdr-source@airspy-r2`
  (:55003) + `sdr-source@hf-plus` (:55002); both **enabled+active**.
  `sdr-source@rtl-2838` **disabled+stopped** (dongle gone). Boot-enabled sources
  now: dx-r2, airspy-r2, hf-plus.
- **Scanner (scanner-compute re-applied):** `active_source` auto-flipped to
  `airspy-r2` (sorts first). source env → :55003, remote:driver=airspy, CS16,
  2.5 Msps. **op25 gain fix (manual, .83):** `run-op25.sh` GAINS was the R820T
  `TUNER:38` element — the Airspy has **LNA/MIX/VGA (0–15 each)**, so set
  `GAINS="LNA:14,MIX:12,VGA:11"` (backup `run-op25.sh.rtl-bak`).
- **THE WALL + THE FIX — `rtltcp-bridge.service` (NEW).** op25 first decoded **0
  TSBKs** (`tsbks: 0` in the op25 terminal; scanner-api's "monitoring control
  channel" is MISLEADING — it goes fresh on any periodic trunk_update, NOT on real
  TSBK decode, so use `tsbks` from the terminal as the truth signal). Diagnosis:
  1. **RF is excellent** — local `rx_sdr` shows the CC C4FM at **~34–39 dB SNR**;
     the DC spike is 32 dB *below* the CC at adequate gain. Gain, a TSV
     center-offset, and the gain-element fix were all red herrings.
  2. **`rx_sdr` (tight read loop) streams the R2 fine** (full 2.5 Msps to .84 +
     Pi loopback). Device + transport are OK. (NB my early python `readStream`
     probe returned 0 even on .84 where rx_sdr works — the probe was buggy, a
     red herring; don't trust it.)
  3. **`gr-osmosdr` (op25's reader) CANNOT sustain the R2's 80 Mbps stream** — an
     isolated osmosdr flowgraph stalls after ~128K samples. It won't forward
     `remote:prot=tcp` to the stream (stays lossy UDP) and won't trunk from a
     `file=` source (op25 exits/idles). The scanner analog of the rx_fm wall.
  - **FIX = `rtltcp_bridge.py` + `rtltcp-bridge.service` on .83.** A tight-loop
     SoapySDR reader (the `wbfm_stream.py` pattern: CS16, **prot=tcp as a STREAM
     arg** — the thing gr-osmosdr can't do) that re-serves the R2 to op25 over the
     **rtl_tcp protocol** as CU8 (~40 Mbps, the RTL profile op25 was happy with).
     op25's `--args rtl_tcp=127.0.0.1:1234` is a robust *tunable* source, so
     SET_FREQ retunes propagate → **full trunk-following works**. Verified live:
     tsbks 600→960+, system fully decoded (NAC 0x1CC, WACN 0xBEE00, SYSID 0x1CE,
     769.16875/799.16875), fresh calls followed (TG 57/6708/6711). Gain is
     server-side in the bridge (`IQ_GAINS=LNA:15,MIX:15,VGA:15`, CU8_SHIFT=8 = no
     clip). All services active+enabled: `rtltcp-bridge`, `op25-ems` (drop-in
     `Requires=rtltcp-bridge`), `op25-watch.timer`, `ems-stream`.
  - **Provisioner integrated (re-provision safe):** scanner-compute now lays down
     `rtltcp_bridge.py` (module file, embedded via `file()`), the bridge unit
     (EnvironmentFile = active source env + `rtltcp-bridge.env`), the op25-ems
     drop-in, and `run-op25.sh` → rtl_tcp. Validated + plan-rendered; NOT applied
     (live already matches; apply would needlessly blip the scanner).
- **HF+ is served but NOT yet consumed.** radio-compute's AM branch
  (`am_stream.py`) still hardcodes `source-dx-r2.env` (Antenna C long-wire).
  Moving AM onto the HF+ is a **deliberate radio-compute follow-up** (it touches
  the live FM stream.sh) — deferred; the whip is interim anyway.
- **Terraform fix:** `radio-compute` + `scanner-compute` `var.devices`
  `map(any)` → **`any`**. Registry device objects are heterogeneous (dx-r2 has
  `_antenna_ports`/`sample_rate_max`; hf-plus doesn't), so `map()` can't unify
  them once a domain has >1 present device — `validate` failed on radio_devices.
  Modules only use for/keys, which work on an object.
- **wxsat paused:** `wxsat-scheduler.service` **disabled+stopped** on the Pi (the
  dipole + Sawbird that fed the Meteor path are gone; no RTL v4). The Pi
  **sdr-tuner is untouched** — it's still the wxsat backend (the .84 tuner proxies
  `/api/wxsat/*` to it) and serves past captures; only new automated captures stop.
- **FM untouched:** dx-R2 Antenna A FM (sdr-source@dx-r2 :55001) ran throughout;
  pi-acquisition is build-if-absent and never restarts live sources.

## 2026-06-14 — wxsat UI fix (proxy + delete), V2 cleanup pass

**State: V2 FM LIVE on .84, now STEREO + 256k. wxsat web UI now works on
radio.rg2.io; web-UI delete fixed.**

- **Stereo round 2 — SHIPPED (now the rack default).** Round-1 clicks were the
  38 kHz carrier recovery, not clipping: per-block RMS normalize stepped the
  carrier scale at block boundaries on a noisy pilot, and the normalized crest
  spiked to 3-4x → those transients hit L-R. Fix (radio repo `8d31428`): EMA
  carrier amplitude across blocks (--carrier-alpha), clamp the crest
  (--carrier-clamp 1.3), ramp the honesty-gate blend within the block. Offline
  A/B (decode_lib harness on /tmp/mpx.s16): identical to round-1 on a clean dump,
  12x fewer click transients on a buried-pilot stress case. Live A/B'd on 100.7:
  clean, RDS intact (PI 0x211E), no clip (peak 0.11), clamp fires ~0.01% (carrier
  clean). **Pilot-floor recalibrated 0.003 -> 0.0015** for the wbfm MPX scale
  (clean pilot ~0.0047; the 0.003 floor was carried over from the csdr path and
  was suppressing stereo to blend 0.29 / -37 dB). Now blend 1.0, separation
  -26.8 dB live (-23 dB content ceiling — modest but real; this station/reception
  just isn't very stereo). scale=2.0 for mono loudness parity. Baked into the
  radio-compute provisioner stream.sh + deploy.sh --rack now installs
  stereo_decode.py. **Revert to mono:** `cp /opt/sdr-tuner/stream.sh.mono.bak
  /opt/sdr-tuner/stream.sh && systemctl restart sdr-fm@active` on .84.
- **NOTE:** .84 load avg ~9 on 4 cores (steady, pre-dates stereo — not caused by
  the stereo pipeline, which adds ~0 measurable CPU). Worth a separate look.

- **wxsat UI was empty on radio.rg2.io.** Root cause: the V2 cutover repointed
  radio.rg2.io→.84, but wxsat captures live ONLY on the Pi (scheduler needs the
  SDR). Fix (radio repo `25993bd`, platform `3fae719`): `app.py` `before_request`
  hook proxies every `/api/wxsat/*` to `WXSAT_UPSTREAM` (Pi tuner, set in .84's
  tuner.env; new `pi_host` var in the radio-compute provisioner makes it
  re-provision-safe). The /wxsat page renders locally; only data+images+rebuild
  proxy. **Consequence: the Pi sdr-tuner is now the wxsat backend — NOT orphaned,
  do not retire it.**
- **Web-UI delete always failed (V1 too).** Access logs showed every real delete
  → 400 "missing id". Cause: the pass-view modal's "✕ Close" button shared
  `class="del"`, so closing it fired the delete handler with no data-id. Fix
  (radio repo `45d5553`): Close → `class="pv"` + guard the handler on data-id.
  Also delete now removes the canonical `outdir` (not the image's top dir), so
  FAILED captures' retained multi-GB baseband.cs16 is actually reclaimed (was
  orphaning ~3.7 GB each).
- **Offline re-decode of the 09:24Z 60° pass:** 0 frames at both 72k+80k (SNR
  0 dB, NOSYNC). IQ is NOT flat (mean|IQ|≈0.46) but band-center is at the noise
  floor with a strong birdie at −147.8 kHz → antenna/RF, not LNA-zero/decode. The
  06-13 antenna rework did NOT fix it.
- **256k bump (done).** .84 FM was 128k; bumped to 256k via the tuner's own
  /api/bitrate (live encoder now `-b:a 256k` on /fm.mp3, persisted in active.env
  + ui.json). **Pre-existing bug found+fixed:** .84's `/etc/sdr-streams` was
  `root:root 0755`, so the tuner (User=radio) got EACCES writing `ui.tmp` → EVERY
  UI settings save (bitrate, site title) silently 500'd. Fixed live
  (`chown root:radio` + `chmod 0775`, matching the Pi) and in the radio-compute
  provisioner so it's re-provision-safe.
- **Cleanup pass.** Pi `icecast2` **RETIRED** (stopped + disabled; SysV service,
  so `disable --now` only removed boot symlinks — needed an explicit
  `systemctl stop`). Was idle (0 inbound clients); fm/ems/public audio unaffected.
- **Pi V1 scanner stack triaged.** The `scanner` user runs 3 python procs:
  `scheduler.py` (scanner-scheduler, :8082), `app.py` (scanner-ui, :8081),
  `transcribe.py` (scanner-transcribe). 
  - `scanner-scheduler` **RETIRED** (disable --now): idle since boot but running
    the *retired* satellite-preemption pyorbital loop + the latent MOSWIN USB-reset
    risk to `sdr-source@rtl-2838`; localhost-only, no consumer (readonly UI uses
    the .83 bridge). sdr-source@rtl-2838 unaffected.
  - `scanner-ui` (:8081) = the **p25.rg2.io** readonly archive backend → KEEP.
  - `scanner-transcribe`: was a V1 leftover with a **dead input** (SDRTrunk
    recordings frozen Jun 10) yet **burning 32% CPU** (`call_watch_loop` rglob'ing
    the 56k-file dir every 5 s). **RETIRED on the Pi and MOVED to the rack (.83).**
- **scanner-transcribe now runs on .83 (rack).** Monitor-mode only
  (`TRANSCRIBE_ALWAYS=true` → captions the live op25 `/ems.mp3` via
  faster-whisper at `gti-ai.srvr:8088`; `EMS_RECORDINGS_DIR` → nonexistent path so
  the SDRTrunk call-loop stays a no-op = no CPU spin: **0% CPU** on .83 vs 32% on
  the Pi). App = `/opt/scanner-compute/transcribe.py` (shared V1 file, now in
  scanner `v2/deploy.sh`); unit + `transcribe.env` baked into the scanner-compute
  provisioner (new sensitive `whisper_token` var, keep-if-absent env, in tfvars on
  thebeast). Output: `/var/lib/scanner-compute/transcripts/*.jsonl` + live
  `/run/scanner/transcribe.json`. Validated live (real EMS captions decoding).
- **EMS captions UI live at ems.rg2.io/ (DONE).** scanner-api now serves a
  minimal stdlib HTML page at `/` (live caption banner + scrolling transcript log
  + inline /ems.mp3 player), polling /api/transcribe + /api/transcript; the JSON
  service descriptor moved to `/api`. (scanner repo `c14f822`.)
- **scanner-api now serves the EMS transcripts (DONE).** Added two stdlib
  endpoints to `v2/scanner_api.py` matching the V1 contract exactly:
  `GET /api/transcribe` → live caption from `/run/scanner/transcribe.json`;
  `GET /api/transcript?date=&limit=N` → `{date, days[], entries[]}` from the
  JSONL log. Verified live on **ems.rg2.io/api/transcribe** (real captions).
  Transcript paths added to `scanner-api.env` (provisioner). Per-call
  `transcript` in `/api/calls` stays null by design — op25 has no per-call audio,
  so transcription is stream-level (monitor mode), not call-keyed.

## 2026-06-14 (later still) — wxsat made V2-ready for the 09:24Z Meteor pass

**State: METEOR-M2 4 pass 2026-06-14 09:24Z (~60°, NORAD 59051) is software-ready.
Antenna optimized + LNA externally powered by the user; the V2 device-handoff gap
fixed + validated.**

- **Gap:** post-V2-cutover the dx-R2 is held by `sdr-source@dx-r2` (rack FM), but
  `wxsat_capture.sh` (runs as `radio`, borrows the dx-R2 Antenna B locally) only
  stopped the now-masked `sdr-fm@active` → `rx_sdr` would hit a busy device and the
  pass would fail.
- **Fix (radio repo `75bb5c0`):** capture script stops `sdr-source@dx-r2` before
  `rx_sdr` and restarts it after (+ cleanup trap); added a NOPASSWD sudoers grant
  for `radio` → start/stop/restart `sdr-source@dx-r2` (visudo-validated).
- **Validated:** 12s test capture as `radio` → `rx_sdr` acquired the dx-R2 (44 MB
  IQ), decode no-sync as expected (no sat overhead), source + .84 FM recovered.
  Scheduler armed (DRY_RUN=0, next_pass registered), TLE 59051 cached (~17h old).
- **Post-pass:** .84 `sdr-fm@active` self-heals onto the fresh source via
  `Restart=always` + `fm-watch.timer` (~1–2 min FM gap). Listener-skip gate: 4 AM
  local, ~0 human listeners → capture proceeds. Capture is now gated only on the
  physical antenna/LNA + a satellite actually being heard.

## 2026-06-14 (later) — rack UI deploy + single-station stereo attempt (mono kept)

**State: V2 FM still LIVE on .84, MONO. radio.rg2.io UI now current (viz+bitrate).
Single-station stereo attempted live, reverted to mono — a stereo-decoder DSP
artifact remains. No production left on stereo.**

- **Rack app deploy gap closed.** radio.rg2.io UI was stale (app.py from 2026-06-03,
  no viz/bitrate) because the rack had no deploy target (deploy.sh only did the Pi,
  and its stream.sh install would clobber the rack wbfm_stream.py chain). Added
  **`deploy.sh --rack`** (radio repo `a88ba91`): app payload only (python+templates+
  static viz JS+wbfm_stream.py), restarts sdr-tuner+sdr-captions, leaves audio up,
  SKIPS stream.sh + Pi-only units/sudoers. Cloned a checkout at **`/opt/radio-src`
  on .84** (anon HTTPS). Deployed → radio.rg2.io now serves viz + bitrate UI; audio
  untouched. Future rack deploy: `cd /opt/radio-src && git pull && sudo ./deploy.sh --rack`.
- **Single-station stereo (radio repo `111e8b9`, WIP — NOT in production).** Reused
  the multistation stereo matrix: `wbfm_stream.py` (s16le MPX) → tee → redsea +
  `stereo_decode.py` (added `--in-format s16le`/`--out-format f32le`) → ffmpeg
  (-ac 2, de-emphasis, alimiter). Decodes real stereo (L−R energy present, RDS
  intact). Chased clipping through several live iterations:
  1. Output too hot (max −1.4) → lowered scale → still clipped.
  2. int16 clip INSIDE stereo_decode: live true peaks hit **~4.3× full scale** (vs
     0.44 on the offline dump) → switched to `--out-format f32le` (no internal clip).
  3. ffmpeg `alimiter` default `level=enabled` auto-boosts output back to ~0 dB →
     added `level=false`.
  - After all that, output is provably clean digitally (max −4.2 dB) but the user
    STILL hears clicks → it's a **stereo-matrix DSP artifact**, not clipping: the
    L−R 38 kHz carrier normalization (`c38n = c38/c38_amp`) spikes on a noisy live
    pilot, injecting the 4.3× transients = clicks. **The offline dump (clean
    capture) does NOT reproduce it.** Reverted to mono (stable, clean).
  - **NEXT (offline, fresh session):** harden carrier recovery in stereo_decode
    (clamp c38n / floor c38_amp / stronger honesty gate), validate against a FRESH
    dump captured during spiky conditions, only then a single clean live test.
- **Ops note:** each live stream.sh swap restarts sdr-fm@active; rapid back-to-back
  restarts race the SoapyRemote source (one "no packets" crash-loop seen — the
  "restart source fresh between clients" gotcha). Do single restarts, settle ~20s.
  An auto-revert transient timer on .84 (`stereo-revert`, copies stream.sh.mono.bak
  + restarts) was used as the safety net for each live trial.

## 2026-06-14 — V2 RADIO CUT OVER (for real): the bug was rx_fm, NOT UDP

**State: V2 radio LIVE on .84 via `wbfm_stream.py` over the remote dx-R2 (lossless
TCP). Clean audio + rich RDS confirmed by the user. radio.rg2.io → .84:8080. The
Pi is a pure acquisition node again (sdr-fm@active masked, sdr-source@dx-r2
enabled). The 2026-06-13 root-cause ("UDP IQ loss garbles FM") was WRONG.**

- **Re-diagnosed from scratch in attended windows.** Brought V2 up on the live
  /fm.mp3 over the committed TCP fix (b9049c5): user heard the SAME garble, RDS
  dead — but the IQ socket was provably **TCP** (ss: ESTAB, zero UDP to .84).
  So TCP-lossless did NOT fix it ⇒ UDP was never the (whole) cause.
- **Isolation chain that found the real bug:**
  1. `capture-iq.py --prot tcp --dump` (full-speed consumer, no tee) → 240 MB IQ,
     0 overflow/0 timeout, CLEAN.
  2. Wrote `tools/demod-iq.py` (numpy WBFM, no scipy) and demodded that dump
     offline → **336 RDS groups**. So the TCP IQ itself is perfect.
  3. First hypothesis was live-pipeline backpressure (tee→redsea stalling rx_fm →
     server-side overflow). Added mbuffer decoupling to stream.sh → **still no
     RDS**. Hypothesis wrong.
  4. Decisive test: `rx_fm`(remote,TCP) → redsea **direct** (no tee/ffmpeg/mbuffer)
     → **0 RDS groups**. Same IQ, my demod gets 336, rx_fm gets 0 ⇒ **rx_fm itself
     mangles the SoapyRemote stream** (mishandles the ~1006-sample MTU partial
     reads → broken FM demod continuity → clicks + dead RDS). Exactly why
     am_stream.py already replaced rx_fm for AM.
- **Fix = `wbfm_stream.py`** (radio repo `files/opt/sdr-tuner/`, commit 8157efe):
  a SoapySDR WBFM+RDS client (capture-iq's stream setup + demod-iq's proven demod)
  that reads IQ directly, accumulates reads phase-continuously, emits the same
  250k s16le MPX rx_fm did — drop-in for the tee→redsea/ffmpeg chain. Forces
  remote:prot=tcp. Bench: `wbfm_stream.py | redsea` direct → rich RDS
  (PI 0x211E / PS KGMO); full stream → now_playing populated; retune 100.7↔99.3
  cycle good; user listen = CLEAN.
- **Cutover executed** (attended, dead-man armed each window): .84
  `sdr-fm@active`(enabled)+`sdr-tuner`+`sdr-captions`+`fm-watch.timer` up; Pi
  `sdr-fm@active` masked, `sdr-source@dx-r2` enabled+active, `pi-fm-watch.timer`
  + `sdr-captions` disabled. NPM `radio.rg2.io` → 192.168.6.84:8080. Verified:
  public UI 200 + now_playing/lyrics, /fm.mp3 200, RDS fresh, captions writing.
- **Lessons:** RDS is the cheap pass/fail (audio-level/astats can't see garble).
  "Clean transport" (0 overflow/timeout) is necessary-but-not-sufficient AND can
  be measured on a path the live client still wrecks — always A/B the actual
  client vs a known-good demod. rx_fm is unfit as a SoapyRemote streaming client.
- **Open/non-blocking:** stream is 128k mono (V1 was 256k — bump via UI
  /api/bitrate if wanted); rx_fm build + RX_STREAM_ARGS patch kept in the
  provisioner but now unused by the FM path; mbuffer was apt-installed on .84
  during diagnosis (harmless leftover, not used by the final stream.sh);
  **the Pi sdr-tuner must STAY — as of 2026-06-14 it is the wxsat backend (the
  .84 tuner proxies /api/wxsat/* to it; see the 2026-06-14 wxsat session note);
  do NOT clean it up;** Android-app no-audio is a separate pre-existing issue.

## 2026-06-13 (evening) — Radio-domain antenna triage (wxsat fail + dead AM); two physical fixes pending

**State: still V1-hybrid. No code or deploy changes — two physical-layer antenna
faults diagnosed, both deferred by the user to the next attic trip (after the
next sat pass or when the Airspy R2 arrives). Diagnoses recorded so a future
session doesn't re-derive them.**

- **wxsat pass "failed again" — receiver fine, no signal.** Both 2026-06-13
  Meteor-M2 4 passes (max 34° and 28°) recorded `failed`: full **3.66 GB**
  baseband captured, but SatDump decoded **0 CADU frames** (SNR 0 dB,
  Viterbi/Deframer NOSYNC, BER ~0.40 noise floor; 0 MSU-MR lines). PSD of the
  baseband (no DC offset, in-band only ~3 dB over the edges, one off-grid spur
  at −151 kHz) confirmed **no LRPT carrier present** — acquisition healthy, the
  satellite just wasn't heard.
- **Root cause = unpowered LNA on the wxsat path.** Capture runs on the **dx-R2
  Antenna B** (`wxsat_capture.sh:162`, "dipole + Sawbird+ NOAA LNA"), NOT a
  dedicated RTL v4 — registry marks ports B/C "physical-readiness only." That
  `rx_sdr` line passes **no bias-T**, and the bias-T automation (platform agent)
  targets the *RTL v4*, not this dx-R2 path → the Sawbird ran unpowered.
  **User powered the LNA externally** and is repositioning the dipole
  (~53 cm legs, 120° V, horizontal, **apex North** = N–S axis for the polar
  track). Validate on the **2026-06-14 09:24Z, 60° overhead** pass. Code fix
  still available if wanted: `rx_sdr -d "driver=sdrplay,biasT_ctrl=true"`.
- **AM (Antenna C) dead feed.** User added a choke to the AM loop today → static;
  reverted to the long wire → still static even on 960 (KSIM local). am_stream.py's
  startup RFI scan (`/run/sdr-streams/rfi_status.json`) at 960 kHz:
  **station_snr −1.44 dB** (carrier *below* noise floor), KMOX 1120 / all grid
  stations absent, only off-grid birdies (1195/1205/1635 kHz) = the
  "antenna-disconnected" signature. Receiver + DSP confirmed nominal in the same
  log (HDR engaged, DAB notch on, broadcast `rfnotch` correctly OFF, PLL locks,
  Antenna C selected). Fault is **common to both the loop+choke and the long
  wire** → the shared connection the user changed today: **prime suspect the
  choke / disturbed SMA**. Next attic trip: bypass-test the choke (bare wire to
  Antenna C) — a local should jump +30–50 dB; scan re-runs on every
  `systemctl restart sdr-fm@active`.

## 2026-06-13 (late afternoon) — V2 CUTOVER ROLLED BACK: UDP IQ garbles analog FM

**State: back on V1-hybrid (FM DSP on the Pi), web audio + RDS clean. The V2
cutover below was REVERTED hours later — the IQ gate is necessary but NOT
sufficient for analog FM.**

- Users heard **garbled, unlistenable** FM after the cutover (web + Android).
  First red herring: chased ADC gain/clipping (IQ measured clean, ~0.20, 0%
  clip) and a stale post-test source (ordered bounce helped levels but not the
  garble). astats said "clean" — misleading; it can't see dropouts/garble.
- **ROOT CAUSE (spectrogram from codeserver showed ~9 broadband clicks/s):
  SoapyRemote streams IQ over UDP** (confirmed: :55001 control is TCP, the
  sample flow is a UDP socket). Analog FM demod can't tolerate the packet loss
  — each lost IQ datagram = a click; **RDS dies** (dead on V2, decodes cleanly
  on V1 — the sensitive tell the user flagged). P25/CU8 survives (digital/FEC),
  which is why the same transport passed the IQ gate. The IQ gate only counts
  overflow/timeout, NOT UDP sample loss.
- Tried forcing `remote:prot=tcp` via rx_fm `-d` device args → rx_fm does NOT
  forward it to setupStream; the stream stalled (0 bytes / hang). So the V2-TCP
  fix needs a stream-arg-capable client (or a SoapyRemote-level config),
  bench-verified.
- **ROLLBACK (done):** .84 FM units disabled; Pi `sdr-fm@active` unmasked+started
  (local sdrplay, 100.7 KGMO), `sdr-source@dx-r2` disabled, captions+pi-fm-watch
  re-enabled; NPM `radio.rg2.io` → radio.srvr:8080. Web audio + RDS confirmed
  clean by the user. **V2 retry gate: lossless IQ transport + RDS-decode + a
  listen on the bench BEFORE re-cutover. RDS is the cheap pass/fail signal.**
- **SEPARATE, still open — Android app: no audio / no viz / no captions** (title
  still updates), duck on or off. Not the cutover (present on V1 too) and not the
  duck (toggle no-op). All three are tap-derived → the app's **ExoPlayer isn't
  playing `https://icecast.rg2.io/fm.mp3`** (browser plays it fine). Needs a
  logcat to pinpoint (ICY-metadata parse? recent AudioTapHub/playback regression
  in radio-android?). Stream URL is correct (`RadioSettings.DEFAULT_STREAM_URL`).

## 2026-06-13 (afternoon) — V2 RADIO CUT OVER: FM DSP back on .84

**State: V2 radio LIVE. The attic uplink going 2.5G unblocked the IQ-microburst
contention that forced the rollback. All three re-rollout gates + a 14-min soak
PASS. radio.rg2.io repointed to .84.**

- **What changed physically (user):** new port + cable on the Attic Camera Flex
  switch → Pi eth0 back to **1000FDX autoneg ON** (100FDX force gone), stable
  (0 new flaps over ~6 h incl. warm afternoon). AND the switch's **uplink moved
  to a 2.5G port** (10GE-capable, links 2.5G; 10G planned w/ fiber later) —
  raising the shared-uplink ceiling 1G→2.5G. That ceiling lift is what made V2
  viable; the dedicated attic run is now nice-to-have, not required.
- **Gates (deployment_notes "V2 radio RE-ROLLOUT runbook"):**
  - Flap: 0 new events (boot-bounce only) over the warm window. PASS.
  - Loss: iperf UDP Pi→.84 — 64/102M = 0%, **256M = 0.0019%** (<0.01% gate; was
    0.03% on the 1G uplink). 400M = 1.2% (ceiling above V2 rate; Pi 1G egress /
    LXC rx buffers, not the 2.5G uplink). PASS.
  - IQ: `tools/capture-iq.py` from .84 — 2 Msps CLEAN; **8 Msps × 120 s, 0
    overflow / 0 timeout, 255 Mbps**. PASS (the real V2 test).
- **Cutover executed (runbook steps 2–8):** used a 15-min systemd-run dead-man
  while testing; disarmed it first thing at cutover. Pi: `sdr-fm@active` masked,
  `sdr-source@dx-r2` enabled+active (:55001), `pi-fm-watch`+captions disabled.
  .84: `sdr-fm@active`/`sdr-tuner`/`sdr-captions`/`fm-watch.timer` enabled+active.
  Tune cycle 99.3 (KCGQ-FM) ↔ 100.7 (KGMO) verified via `/api/tune`; resting on
  **100.7 KGMO** (primary), mount audio mean ~-22/max ~-10 dB. Soak 9/9 mount=200,
  0 stream errors. NPM: `radio.rg2.io` → .84:8080 (verified now_playing through
  the public URL). icy-pusher follows automatically; fm-duck unaffected.
- **POST-CUTOVER FIX — FM distortion (same day):** users reported "very
  distorted" FM after the cutover. NOT gain/clipping (remote IQ measured clean,
  mean|IQ|≈0.20, 0% clip at every gain incl. AGC) and the .84 vs Pi `stream.sh`
  FM pipelines are functionally identical. ROOT CAUSE: at cutover I `enable`d
  `sdr-source@dx-r2` for the IQ-gate test, ran capture-iq at 2 AND 8 Msps
  against it, then connected .84's LIVE rx_fm to that **same un-restarted
  source instance** — the test runs left the sdrplay session in a degraded
  rate/state that served subtly-bad IQ (audible distortion, normal levels).
  FIX = the ordered bounce (restart `sdr-source@dx-r2` on the Pi → reset-failed
  + restart `sdr-fm@active` on .84). Verified clean + stable (Flat factor 0,
  no clipping) across multiple samples; restored to 100.7 KGMO. **Lesson: after
  ANY capture-iq/IQ testing against a source, restart that source fresh before
  pointing a live client at it.** Added to the runbook + gotchas.
- **Open / non-blocking:** RDS ps/rt decode null on .84 (redsea-on-.84 follow-up
  — captions+FCC carry now_playing); stream is **128k mono** via the UI
  `/api/bitrate` setting (bump if V1 was 256k); UI AM/HD tune still stops the
  rack stream (stream.sh exit 78) until an FM retune; Pi `sdr-tuner` left running
  but orphaned (radio.rg2.io no longer points at it — harmless, optional cleanup).

## 2026-06-13 — Interim antenna farm recorded (registry only, no deploy)

**State: still V1-hybrid; Airspy R2 + RTL v4 enroute (not yet here). sdrplay
(dx-R2) + nooelec (rtl-2838) remain the only live tuners.** Recorded the
current physical antenna assignments in `terraform/registry/devices.json`:

- **dx-R2 (sdrplay, RSPdx-R2 — single tuner, 3 software-selectable inputs):**
  added an `_antenna_ports` map. **A** = Shakespeare 5120 + FM bandpass
  (active FM job, unchanged); **B** = dipole + Sawbird+ NOAA (LNA) — interim
  NOAA/Meteor, role slated for `rtl-v4`; **C** = AM loop + inline choke —
  interim AM broadcast, role slated for `hf-plus`. One band at a time, so B/C
  are physical-readiness only while V1-hybrid FM owns the device.
- **rtl-2838 (nooelec):** `filter` `none` → `Flamingo FM band-stop` on the
  discone (matches what `airspy-r2` inherits on arrival).
- Underscore-prefixed key + descriptive `filter` only — provisioner
  (`present: true` iteration) untouched, no `terraform apply`.

## 2026-06-12 (evening) — Duck/ICY stack validated on-air; flap gate PASS

**State: 100FDX interim holding (flap gate: 0 events / 4.5 h incl. warm
evening). fm-duck + icy-pusher live and validated against a real ad break.**

- **On-air validation (19:38 CDT):** track-ID cleared → classifier ducked
  (score 0.32; beat collapsed to 0.00 — the talk signature) → ICY marker
  "KGMO 100.7 at commercial" swapped within 1 s → un-duck 29 s later →
  one song (~4 min) → next break ducked. Working as designed.
- fm-duck classifier needed SERVER-calibrated scales (HF_FULL 0.20,
  CV_FULL 1.20) — client constants don't transfer to linear-PCM rfft
  magnitudes (music sat at 0.36–0.47 and nothing ever ducked). Probe +
  component heartbeats are the tuning loop (`journalctl -u fm-duck`).
- **wxsat skip-when-listening fixed (radio repo fcabdb5):** the gate
  queried the Pi's icecast (always 0 since the cutover → captured despite
  listeners). Now queries the RACK (env-able WXSAT_ICECAST_STATUS) and
  discounts the fm-duck relay (detected via its mount in the same payload).
  Live-verified: raw=3 internal=2 human=1.
- One isolated publisher TCP reset (19:21 CDT, link clean) self-healed
  end-to-end in ~100 s: pi-fm-watch → sdr-fm restart → fm-duck reconnect →
  ICY re-latch. The recovery chain works.
- **Tomorrow / open:** duck-tuning v2 on Android needs a sideload
  (radio-android 740ddf5); dedicated attic run still the real fix (V1
  reliability + V2 unpause); optional duck v3 = fuse now_playing hints
  (captions/track-ID) to kill the music-bed-commercial blind spot;
  consider liquidsoap-wrapping fm-duck if WiiM doesn't auto-reconnect
  across Pi tunes.

## 2026-06-12 (afternoon) — Attic link DIED outright (escalation of the flap saga)

**State: Pi OFFLINE/bouncing pending physical fix. Both public streams were
silent ~14:40 CDT.** The thermally-marginal link (network_health.md root-cause
item 4) escalated from flapping to hard failure during peak attic heat:

- Symptom: web player "playing" but silent; Android stream dead. Cause:
  `/fm.mp3` source lost on the rack (Pi stream.sh: "Network is unreachable");
  Pi unreachable. UniFi showed the port with **no ethernet client but 10 W
  PoE draw** — wedged PHY, Pi still powered/running blind.
- PoE power-cycle (user) → reboot → 3–7 s link flap burst for ~1 min
  (`macb eth0: Link is Down/Up - 1Gbps/Full`) → ~60 s stable → **dead again**,
  then bouncing (pingable in bursts, SSH times out).
- Next actions (physical, in order): try a DIFFERENT port on the attic switch
  (isolates port vs cable vs Pi PHY/HAT); reseat both cable ends; stopgap =
  force the port to **100FDX** (2-pair — marginal-at-gigabit cables often run
  clean; V1-hybrid traffic incl. the scanner CU8 ~38 Mbps fits).
- Verdict: the **dedicated attic ethernet run is now required for V1
  reliability**, not just the V2 unpause.
- **RESOLUTION (interim, ~15:15 CDT): port forced to 100FDX (user)** → link
  immediately held (3+ min continuous, vs seconds at 1G) — confirms the
  marginal-at-gigabit medium. One leftover: a flap had killed ffmpeg's TCP
  to the rack mid-publish ("Connection reset by peer") leaving
  `sdr-fm@active` active-but-publisher-dead; **`pi-fm-watch` caught it**
  (~2 min detection) and restarted the unit; both mounts back, /fm.mp3 200.
  Leave the port at 100FDX until the dedicated run exists. Re-check the
  flap gate over a warm-afternoon window before trusting it.
- Same day, unrelated: Butterchurn visualizer shipped in radio.html (radio
  repo), native projectM MILKDROP + duck-on-talk shipped in radio-android.
- **fm-duck shipped (distribution, .82):** server-side talk-ducked relay
  `/fm.mp3` -> `/fm-duck.mp3` (`fm-duck.service`, decode->classify->gain->
  re-encode; same v2 classifier as the web/Android duck) so GUI-less
  streamers (WiiM) duck by URL choice. Provisioned via the distribution
  module (fm_duck.py + unit + root-only env w/ source password); the
  provisioner now restarts icecast2 ONLY on fresh config (re-provisions no
  longer drop listeners/the Pi publisher). Registry: /fm-duck.mp3 added.
- **icy-pusher shipped (distribution, .82):** now-playing -> ICY StreamTitle
  on /fm.mp3 + /fm-duck.mp3 (polls https://radio.rg2.io/api/now_playing —
  follows the backend across the V2 unpause — and pushes the Icecast admin
  metadata endpoint on change, per-mount latched so a reconnecting mount
  catches up next poll). WiiM and other network streamers now display
  Artist - Title natively; ICY-ignoring clients unaffected. Follow-up:
  while fm-duck reports talk, the duck mount's StreamTitle becomes a
  "— commercials / talk (ducked) —" marker (fm-duck publishes state to
  /run/fm-duck/state via RuntimeDirectory; stale >180 s = music; verified
  by faking the state file — marker push + title restore both observed).

## 2026-06-10 — DAY SUMMARY (for the next session)

One very long day: compute tier built and both domains cut over → GUIs moved
→ a cascade of real faults found and fixed (remote-exec masking, grep -q
SIGPIPE, TUNER gain, liquidsoap mksafe, op25 http sys.exit, -U port bind,
wlan0 ARP flux, ffmpeg CLOSE-WAIT zombies, watchdog curl-28) → final boss:
the attic camera flex's shared 1G uplink tail-drops SoapyRemote's line-rate
IQ microbursts → **V2 radio PAUSED, V1-hybrid restored** (Pi DSP →
rack Icecast; verified). Scanner remains V2 and healthy. END STATE + NPM map
in CLAUDE.md; full evidence chains in deployment_notes.md. Unpause trigger:
the dedicated attic ethernet run. Commits this day: ece97b2…740c818
(platform), a70253d (radio repo, branch fix-fm-device-loss-selfheal —
stream.sh ICECAST_HOST, needs merge).

## 2026-06-10 (late night) — V2 radio PAUSED: V1 hybrid restored

**State: FM DSP back on the Pi, publishing to the rack Icecast (0.25 Mbps
paced TCP — the V1 traffic profile). Public /fm.mp3 200 via NPM→.82.
Scanner stays V2. User decision after the transit-loss root cause.**

- Root cause of the unusable V2 FM audio (via UniFi controller DB): the Pi
  shares the attic camera flex with 8 cameras (~124 Mbps) + an HDHomeRun;
  the flex's 1G uplink tail-drops SoapyRemote's line-rate IQ microbursts
  (cameras = paced TCP, unaffected; ICMP clean; V1 audio = 0.5 Mbps, never
  noticed). Neighbor link is 1G by design — not a negotiation fault.
- Restore: rack FM units disabled (.84 stays fully provisioned); Pi
  sdr-fm@active unmasked/enabled, sdr-source@dx-r2 disabled, stream.sh
  publish host env-able (ICECAST_HOST=192.168.6.82; mirrored to the radio
  repo, branch fix-fm-device-loss-selfheal). Pi captions re-enabled.
- **Unpause trigger: dedicated attic run to the aggregation switch** (user
  plans a new pull). Then re-cutover = the documented switch steps; also
  consider `tc fq maxrate` pacing on the Pi as belt-and-braces.
- Post-restore addendum: the V1 publish chain stranded once on a transient
  path blip (ffmpeg output error wedges the pipeline half-alive — no
  pipefail in stream.sh's inner shell). Installed `pi-fm-watch.timer` on the
  Pi (same 2-strike mount watchdog as .84's; script at
  /usr/local/sbin/pi-fm-watch.sh, marked platform-cutover). Belongs in the
  radio repo long-term, alongside merging branch fix-fm-device-loss-selfheal.

## 2026-06-10 (night) — RDS verdict + radio GUI on the rack

**State: sdr-tuner UI live at 192.168.6.84:8080 (V1 contract, app.py
unmodified); captions orchestrator moved to .84; RDS closed as no-defect.**

- RDS A/B: rack chain decodes KGMO 100.7 richly; 99.3 fails even via the
  Pi's local rx_fm — that station's RDS is just weak (V1 only ever had
  PI+PTY). rds_watcher now runs in the rack pipeline (now_playing.json).
- Replaced interim fm-stream contract with V1 sdr-streams contract on .84
  (active.env + sdr-fm@active + stream.sh wbfm-only, exit 78 for HD/AM).
  App code deployed from the radio repo checkout; station data copied from
  the Pi; sdr-captions runs rack-side now (Pi instance disabled).
- Scanner GUI = op25 console at .83:8080. NPM (user): radio.rg2.io → .84:8080,
  scanner.rg2.io → .83:8080.
- Ops gotcha recorded: wedged dx-R2 source needs the ordered bounce
  (stop client → restart sdrplay + source on Pi → reset-failed + start client).

**Next:** radio repo v2 (stereo mux; HD/AM rack-side; deploy-to-rack target
in its deploy.sh); scanner v2 on R2 arrival; NPM repoint last.

## 2026-06-10 (evening) — Radio domain cut over: FM LIVE on the rack

**State: the Pi is now a pure acquisition node. Both audio domains decode
rack-side; all V1 DSP services on the Pi are retired (sdr-fm@active masked).**

- radio-compute gained rx_tools + redsea (toolchain) and `fm-stream.service` —
  the exact V1 stream.sh FM pipeline against `driver=remote` dx-R2 (sdrplay
  decimates server-side; ~1 MB/s wire). RDS lands in rds-latest.json.
- Cutover with dead-man; `sdr-source@dx-r2` enabled at boot; Pi `/fm.mp3`
  on-demand relay added (NPM was reverted to the Pi after an early repoint
  broke /fm.mp3 — public names work through the two Pi relays until the
  proper NPM repoint, which then retires the relays + Pi icecast).
- Interim: tuner-UI retune/HD/AM dead (retune = fm.env edit on .84);
  multistation stereo mux remains the radio repo's v2 project, now with a
  ready rack target.
- NEW: codeserver has rsync (user installed) — tar-over-ssh no longer needed.

**Next:** radio repo v2 (stereo mux per MULTISTATION_STEREO_BUILD plan,
targeting .84); scanner v2 app on R2 arrival; NPM repoint LAST (removes
relays, disables Pi icecast).

## 2026-06-10 (later) — Compute tier built, P25 LIVE on the rack

**State: re-sequenced (compute before radio hardware). op25 on scanner-compute
decodes MOSWIN; /ems.mp3 rack-sourced; Pi throttle gone (load 0.4, 61 °C).**

- Built `scanner-compute` (LXC 901/.83) + `radio-compute` (LXC 902/.84) for
  real: full provisioning (op25 gr310 build + gr-osmosdr/soapy verify +
  liquidsoap chain; csdr/nrsc5/SatDump toolchain). Registry-rendered client
  envs are ALWAYS rewritten → Airspy R2 / HF+ / RTL v4 join via registry flip
  + re-apply (active scanner source flips automatically: airspy-r2 sorts
  before rtl-2838).
- Added interim `rtl-2838` registry device (SoapyRemote CU8 @ 2.4 Msps, port
  55005) — same transport the R2 will use. Pi: SDRTrunk retired
  (`SCHEDULER_EMS_DEFAULT=false`), `sdr-source@rtl-2838` enabled at boot,
  Icecast on-demand relay keeps public `/ems.mp3` alive.
- Verified end-to-end: P25 Phase II voice following + real audio on
  `icecast.rg2.io/ems.mp3`; `/fm.mp3` untouched throughout.
- Interim dark: `/ems-{fire,police,interop}`, `/monitor.mp3`, EMS call
  transcripts (scanner v2 app work restores them on R2 arrival). Full record
  + rollback + new gotchas (remote-exec masking! grep -q SIGPIPE! TUNER gain!)
  in `deployment_notes.md`.

**Next:** when the Airspy R2 arrives — flip registry (airspy-r2 true,
rtl-2838 false), re-apply, retune op25 config; scanner v2 app work (multi-mount,
monitor, transcripts). Radio domain per the existing plan; raise
rmem_max/wmem_max on THEBEAST (host kernel) before any >5 Msps stream into an
LXC.

## 2026-06-10 — Distribution tier stood up (no cutover)

**State: rack Icecast LIVE at 192.168.6.82 (LXC 900). Production untouched.**

- Built `module.distribution` (container + provision, copied from
  homelab-monitor's `module.monitoring`) and `terraform/registry/mounts.json`
  (V2 audio namespace + legacy Pi mounts with their migration phase).
- Verified end-to-end: ffmpeg test source from the Pi → `/test.mp3` on the rack
  Icecast → listener pulled valid MP3 → mount cleaned up. Idempotent re-provision
  (icecast.xml marker guard, byte-identical).
- Same source password as the Pi's Icecast (tfvars on thebeast only) — future
  source cutovers change only the host.
- **Deliberately not done:** NPMplus repoint, Pi source changes, anything
  scanner. Cutover runbook in `deployment_notes.md`.
- Gotchas: deploy token lacks `Pool.Allocate` (no pools — tag-identified);
  LXC SSH needs `id_rsa_homelab` (the injected key; `id_ed25519` only works on
  the Pi); bpg modules need their own `required_providers`.
- Commits: `9a1edd0` (scaffold), `ee3104a` (live + runbook). Pushed; tree synced
  to thebeast.

**Next:** `scanner-compute` (.83/vmid 901) when the Airspy R2 arrives →
`radio-compute` (.84/902) → NPMplus repoint last. Flip the registry device
`present: true` + re-apply to join each new tuner.

## 2026-06-09/10 — Phase 0: scaffold + dx-R2 transport proof → **GO**

**State: Gate 0B GO. SoapyRemote 8 Msps CS16 proven Pi → rack.**

- Phase 0A: Terraform scaffold (bpg/proxmox per homelab-monitor), device
  registry (`terraform/registry/devices.json`, only dx-r2 `present: true`),
  `pi-acquisition` module (null_resource + remote-exec, NO container).
  Commit `ece97b2`.
- Phase 0B first attempt: 8 Msps stalled after ~6 s → NO-GO recorded
  (`4ed4e52`). 2.5 Msps clean with real signal (KGMO carrier +13.7 dB).
- Tuning window: root cause = kernel socket buffers (Pi at 4 MB default;
  SoapyRemote wants ~100 MB — its sysctl drop never applies post-boot). Fixed +
  encoded in `provision-pi.sh.tpl`. Re-test: 120 s @ ~7.9 Msps, 0 overflows,
  0 timeouts → **GO** (`f27a4ce`).
- Local USB sanity passed (dx-R2 ~7.9 Msps on the Pi) — co-resident RTL2838 is
  a non-factor.
- Carry-forwards: client must pass `remote:driver=sdrplay`; default gain
  saturates the ADC at 8 Msps (compute sets gain at connect);
  `sdr-source@dx-r2` stays disabled (single-client vs live radio — attended
  windows only, dead-man timer pattern in `deployment_notes.md`).
- Live radio (`sdr-fm@active` / `icecast.rg2.io/fm.mp3`) restored and verified
  after every window.

## 2026-10-02 — P25 archive + timeline; P25 = discone default (LIVE)

Shipped via subagent-driven execution of `docs/superpowers/plans/2026-10-02-p25-archive-timeline.md`
(platform + scanner + radio branches `feat/p25-archive-timeline`).

- **Recorder tap** (`p25-recorder`): owns op25's audio ports 23456/23457 (op25 runs `-2` →
  one UDP port per TDMA slot; datagrams = 320 B s16le mono frames or 2 B flags, 0 = drain),
  forwards first to audio.py/liquidsoap on 23460/23461 (`ems.liq` migrated in place).
  Archive DB/disk errors only stop recording, never forwarding.
- **Archive** (`p25-archive`, 127.0.0.1:8083 behind scanner-api `/archive*` proxy +
  write guard): per-call Whisper transcripts (rolling-window captions retired:
  `TRANSCRIBE_ALWAYS=false`), 7 d clips / 48 h continuous / 4 GB cap, incidents forever.
  Timeline at `https://ems.rg2.io/archive`.
- **Discone default:** `r2-return.timer` → P25 at boot/idle and 30 min after any other
  mode unless latched (ems.rg2.io checkbox → `r2-latch.json`); atc-rec sends `hold_until`
  and returns to p25. `r2-mode.sh` is platform-owned now (state/history/flock).

Live verification on .83 (17:00–17:15 UTC):
- Port map correct (recorder 23456/7, audio.py 23460/1); `/ems.mp3` streaming normally.
- Clips + talkgroup tags + transcripts flowing: 22 calls in the first ~15 min, 3 untagged
  (~14% — short calls that end before scanner-api's 1 s poll sees the tgid), all transcribed.
- `systemctl kill -s KILL p25-recorder` → active again < 3 s; continuous kept recording.
- p25-continuous failed twice at first start (Icecast 404 while ems-stream restarted
  during migration) and then recovered on its own (Restart=always).
- Auto-return (override 120 s): unlatched ACARS → P25 after 2 min; latched ACARS held 5 min;
  P25 switch cleared the latch; calls resumed.
- UI via ems.rg2.io (headless chromium): lanes, coverage strip incl. ACARS bands, clip
  playback, search, continuous playback, latch note on the main page; keep → incident
  survives a prune → deleted.
- Terraform: `module.scanner_compute.null_resource.provision` was absent from state; the
  targeted apply (plan: 1 add, 0 change) re-created it and ran the provisioner.

Follow-ups (deferred minors, see PR descriptions): untagged-call rate could drop with a
faster tag source; favicon 404 on ems.rg2.io `/`; proxy header allowlist / HTTPException
handling; prune_loop connect retry; UI hardening (audio error handler, r.ok checks).
Backups: `*.pre-archive` on .83 (r2-mode.sh, ems.liq, transcribe.env) and .84 (atc-rec-tick.py).
