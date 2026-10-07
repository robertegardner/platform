# P25 live talkgroup filter — design

Date: 2026-10-07. Repos: platform (`modules/scanner-compute`: p25-archive,
p25-recorder, provisioner) + scanner (`v2/scanner_api.py`: the ems.rg2.io P25 panel).

## Goal

Let the user keep a live listen on just the talkgroups they care about, or mute the
ones they don't, from the main live scanner screen (ems.rg2.io P25 panel) — in a
browser **and** on GUI-less players (WiiM speaker, radio-android) via a stream URL.

## Constraints / facts

- `/ems.mp3` is ONE mixed stream (all talkgroups, both TDMA slots). It cannot be
  filtered after the fact; filtering must happen upstream of the encoder.
- p25-recorder already taps op25's UDP audio (:23456/7), forwards it untouched to
  liquidsoap (:23460/1), and segments it into per-call, talkgroup-tagged clips
  (`calls` table, `/api/archive/clip/<id>`). Live forwarding must never wait on the
  archive — this design keeps that rule.
- The talkgroup tag comes from scanner-api `/api/status` (1 s poll) and can lag a
  call's first frame by ~1 s.
- Encrypted traffic yields no audio (op25 `--nocrypt`), so no clips and no frames —
  nothing to filter.
- scanner-api proxies `/archive*` and `/api/archive/*` to p25-archive for GET, POST,
  DELETE (no PUT) with the existing off-LAN write guard (`homelab-admin`).

## Decisions (from brainstorming)

1. **Both** a browser call-by-call player (phase A) and a server-filtered stream
   (phase B). Phase A ships first.
2. **One shared, server-side filter** drives both. Editing it is a control action
   under the existing write guard.
3. **Filter model:** per-talkgroup `play`/`mute` overrides plus a `default` for
   unlisted (and untagged) talkgroups. `default: mute` = "only these";
   `default: play` = "everything but these".

## Filter (shared)

File `/var/lib/p25-archive/live_filter.json` (owned `scanner`, atomic
write-temp-then-rename):

```json
{"default": "play", "tg": {"1234": "play", "5678": "mute"}, "updated": 1791370000.0}
```

- Missing/corrupt file → `{"default": "play", "tg": {}}` (everything plays) and a log
  line; never an error to the listener.
- Validation on write: `default` ∈ {play, mute}; keys are decimal tgids (1–65535);
  values ∈ {play, mute}; at most 2000 entries. Anything else → 400.
- New module `live_filter.py` (pure, shared by p25-archive and p25-recorder):
  `load(path) -> Filter`, `save(path, dict)`, `validate(dict)`,
  `Filter.allows(tgid: int|None) -> bool`, and a cheap mtime-based
  `Watcher(path).current()` for the recorder.

### p25-archive API (proxied via scanner-api on ems.rg2.io)

- `GET /api/archive/filter` → the filter plus, for UI convenience, `talkgroups`:
  every tgid that is in the filter or was heard in the last 7 days, with `label`,
  `group`, `last_heard`, `calls_24h`, sorted by recent activity.
- `POST /api/archive/filter` (body = full filter `{default, tg}`) → validates,
  stamps `updated`, saves, returns the saved filter. Write-guarded off-LAN.
- `GET /api/archive/live?after=<call id>` → `{"calls": [...], "last_id": N}`: calls
  with `id > after` and `start_ts` within the last 5 minutes that pass the filter,
  oldest first, each with `id, start_ts, duration, tgid, label, url`
  (`/api/archive/clip/<id>`). `after` omitted → only `last_id` (the current max id),
  so a fresh player starts at "now", not 5 minutes back. `partial` clips included.

## Phase A — browser call-by-call player (scanner repo, P25 panel)

- **Live | Filtered** segmented switch above the P25 player. Live = today's
  `/ems.mp3`. Choice remembered in localStorage (per-viewer convenience only).
- **Filtered:** polls `/api/archive/live` every 1.5 s, queues new calls, plays them
  back-to-back in one `<audio>` element. Now-playing line:
  `<label> · HH:MM:SS · 0:07` + queue depth. If the head of the queue is > 2 min old,
  drop to the newest call and show "skipped N". Latency ≈ one transmission + ~3 s.
- **Filter drawer** (button "Filter · N muted"/"Filter · only N"):
  - "Unlisted talkgroups: play / mute" switch.
  - Talkgroups grouped by their label `group` (Fire / EMS / Law / …, ungrouped
    last), each row: label, tgid, last heard, play/mute toggle; per-group all-on /
    all-off. Rows ordered by recent activity inside each group.
  - "+ add TG" input for a tgid not yet heard.
  - Edits apply locally at once and POST the whole filter (debounced 500 ms).
    On 403 (off-LAN non-admin): drawer is read-only with a note; listening still
    works.
- Running transcript: lines from talkgroups the filter would mute render dimmed
  (not hidden).
- `/api/status`-driven talkgroup LCD unchanged.

## Phase B — server-filtered stream `/ems-filtered.mp3`

### p25-recorder: second, independent sink

- `forward_loop` offers each datagram to a second bounded queue (full = drop the
  filtered copy, never live audio). `tag_loop` posts tags to both queues.
- A `filter` thread owns its own `Segmenter` with a `DelaySink` — independent of the
  archive DB, so the filtered stream works with the archive down.
- **Fixed delay line** (`P25FILT_DELAY_SEC`, default 3.0): each frame is stamped with
  its call and emitted at `recv_ts + delay`, decided **at emit time** by
  `filter.allows(call.tag.tgid)` (call still untagged at emit → `default`). The
  ~1 s tag lag is absorbed, so a muted call's first frames are not leaked and an
  allowed call's first frames are not clipped. Emission keeps the original 20 ms
  cadence (scheduled by timestamp), so audio.py/liquidsoap see a steady feed.
  Drain flags (2-byte `0`) are forwarded in-order through the same delay line for
  every call (allowed or not) so audio.py ends transmissions cleanly.
- A mid-call talkgroup change is already a split in `Segmenter`; the new segment
  gets its own decision. An early relabel (within `RELABEL_SEC`) updates the call's
  tag before its frames reach emit time.
- Filter changes picked up via `Watcher` (mtime check ≤ 1/s) → effective within
  ~1 s + delay.
- Output to **:23462/3** (slot A/B). Env: `P25FILT_ENABLE` (default true),
  `P25FILT_OUT_PORT` (23462), `P25FILT_DELAY_SEC`, `P25FILT_PATH`.

### Publishing

- `/opt/scanner-compute/ems-filtered.liq` — copy of `ems.liq` with
  `audio.py -u 23462`, `mount="/ems-filtered.mp3"`, `name="MOSWIN Filtered"`.
  Keep-if-absent like `ems.liq`.
- `ems-filtered.service` (user `scanner`, `Wants=`+`After=p25-recorder.service`,
  `Restart=always`, same EnvironmentFile as ems-stream for the source password).
  Provisioner: `systemctl enable` + `restart` (never `enable --now`).
- `terraform/registry/mounts.json`: add `/ems-filtered.mp3` (domain scanner,
  source .83, mksafe — always published, silent when nothing passes).
- P25 panel Filtered mode gains a **stream / call-by-call** choice; stream =
  `https://icecast.rg2.io/ems-filtered.mp3` (behind icecast's existing Authentik
  gate, same as `/ems.mp3`).
- Live `/ems.mp3` and the archive are untouched.

## Error handling

- Filter file unreadable → default-play, logged once per change.
- p25-archive down → Filtered (call-by-call) shows "archive unavailable", retries;
  stream unaffected. Recorder filter thread crash → logged, live forwarding
  continues (thread exceptions are caught per item; the filtered queue simply
  fills and drops).
- POST failure in the drawer → toast, revert to the server's filter.

## Testing

- `test_live_filter.py`: `allows()` for play/mute/default/untagged; validate
  rejects bad default/keys/values/oversize; load of missing/corrupt file; atomic
  save; Watcher reloads on mtime change.
- `test_p25_archive_http.py`: GET/POST filter round-trip + 400s; `/live` paging by
  `after`, 5-min window, no-`after` returns only `last_id`, filter applied,
  untagged follows default.
- `test_p25_recorder.py` (fake clock): delay line drops a muted call whole incl.
  pre-tag frames; passes an allowed call whole; untagged → default; mid-call TG
  change flips the decision at the split; filtered queue full never blocks
  forwarding; output cadence preserved.
- scanner repo: page test that the switch/drawer/player markup + JS are present;
  headless puppeteer check (codeserver) that Filtered plays queued clips in order.
- Live on .83: mute all but one TG; confirm `/ems-filtered.mp3` carries only that
  TG's calls with no clipped openings (A/B against `/ems.mp3` + the archive clips).

## Rollout / rollback

- Phase A: platform branch (p25-archive + live_filter.py) + scanner branch (panel);
  deploy via the provisioner re-apply (p25-archive) and scanner `deploy.sh`.
- Phase B: p25-recorder + ems-filtered unit via `taint` + `apply` of
  `module.scanner_compute`.
- Rollback B: `systemctl disable --now ems-filtered`; `P25FILT_ENABLE=false` in the
  recorder env + restart p25-recorder. NOTE: the provisioner re-enables and restarts
  ems-filtered on every scanner-compute apply, so a durable rollback is
  `P25FILT_ENABLE=false` in `/etc/scanner-compute/p25-archive.env` (keep-if-absent,
  survives re-apply; the mount then publishes mksafe silence) — `systemctl disable --now
  ems-filtered` alone is undone by the next apply. Rollback A: the panel's Live mode is the
  existing player; remove the switch via scanner redeploy.

## Out of scope

Per-device filter overrides; multiple saved filter presets; filtering the
transcript/archive views; per-category legacy mounts (`/ems-fire.mp3` etc.).
