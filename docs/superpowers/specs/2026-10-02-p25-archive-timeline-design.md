# P25 archive + timeline — design

**Date:** 2026-10-02 · **Status:** approved in brainstorming, pending spec review
**Hosts:** scanner-compute (LXC 901, 192.168.6.83) · radio-compute (.84, atc-rec only)
**Repos:** platform (`terraform/modules/scanner-compute`), scanner (`v2/scanner_api.py`)

## Goal

Make P25 the discone's default and keep a rolling archive of it, so that after
hearing about an event online or on the news, the user can dial back to that
time, see what traffic happened (by talkgroup), listen to it, and read it.

Success = from `ems.rg2.io/archive` on a desktop browser, the user can jump to a
time (or search a phrase), see calls laid out per talkgroup on a timeline, play
them back-to-back without dead air (or the raw continuous audio), read the
per-call transcript alongside, and save a span permanently as an incident.

## Decisions (from brainstorming)

| Topic | Decision |
|---|---|
| Discone default | P25. Auto-return to P25 after **30 min** in another mode, unless the switch was **latched**. Idle/boot → P25 at the next 1-min tick. |
| Capture | **Both** per-call clips (talkgroup-tagged) **and** a continuous safety recording. |
| Retention | Clips + transcripts **7 days**; continuous **48 h**; **Keep** saves a span as a permanent incident. |
| Primary client | **Desktop browser** on `ems.rg2.io`; phone must work but isn't optimized. JSON API usable by radio-android later. |
| Clip capture method | **UDP tap** of op25's audio port (Approach 1). Rejected: slicing the continuous stream (fuzzy boundaries, double-encode); patching op25 (fork of a source build). |

## Architecture

```
op25 ─UDP:23456─► p25-recorder ─UDP:23460─► audio.py/liquidsoap ─► /ems.mp3 (unchanged)
                     │  (forward every packet FIRST, then record)
                     ├─► /var/lib/p25-archive/clips/YYYY-MM-DD/HHMMSS-s<slot>-<seq>.mp3
                     └─► /var/lib/p25-archive/archive.db  (SQLite, WAL)
p25-continuous (ffmpeg ◄─ http://192.168.6.82:8000/ems.mp3)
                     └─► /var/lib/p25-archive/continuous/YYYY-MM-DD_HHMMSS.mp3
p25-archive (Python: transcribe worker + pruner + HTTP 127.0.0.1:8083)
scanner-api :8081 ─► reverse-proxies /archive and /api/archive/* → :8083
r2-return.timer (1 min) ─► r2_return.sh ─► r2-mode.sh p25 when due
```

Everything runs on .83. No new LXC, no new NPM host: `/archive` rides on
`ems.rg2.io` and inherits its Authentik gate and scanner-api's write guard.

### Code ownership

- **platform `terraform/modules/scanner-compute/`** (always-rewritten, like
  `rtltcp_bridge.py`): `p25_recorder.py`, `p25_archive.py` (worker + HTTP + the
  page's HTML/JS), `r2_return.sh`, their unit files in
  `provision-scanner.sh.tpl`, the `ems.liq` port change, the
  `r2-mode.sh` state/history additions, and tests under `tests/`.
- **scanner repo `v2/scanner_api.py`:** the `/archive*` proxy route, the
  `latch`/`hold_until` fields on `POST /api/r2/mode`, the latch toggle +
  return countdown in the mode switcher, and an "archive" link on the P25 panel.
- **radio repo (atc-rec on .84):** pass `hold_until` = window end on its
  `/api/r2/mode` call; drop its stale "return to NOAA" step.

## Components

### 1. `p25-recorder.service`

- op25 `-w` sends each TDMA slot's audio to its own UDP port: slot A → 23456, slot B → 23457. Datagrams are 320-byte frames (160 × s16le mono 8 kHz = 20 ms) or 2-byte int16 flags (0 = drain = end of transmission, 1 = drop). `audio.py -u P` binds P **and** P+1, so the recorder owns 23456/23457 and forwards to 23460/23461.
- `ems.liq` changes `audio.py -u 23456` → `-u 23460`. audio.py then binds 23460/23461. Slot A (23456) is forwarded to 23460 and slot B (23457) is forwarded to 23461. Nothing else in the live path changes.
- **Forward-first rule:** for every datagram: **forward to the target port first** (a single `sendto`, no buffering), then hand it to the recorder. This ensures the live `/ems.mp3` stream is never blocked by encoder or DB latency.
- **Call boundaries:** a flag 0 closes the call on that slot. Otherwise a gap ≥ 1.5 s closes it. Each slot is segmented independently.
- **Tagging:** while a call is open, poll scanner-api `GET /api/status` every
  1 s for the current tgid/talkgroup/radio. The first non-empty tag names the
  call. A tgid change within the first 2.5 s of a call (`P25REC_RELABEL_SEC`)
  relabels it (scanner-api can still report the previous call briefly); a
  later tgid change mid-call closes the clip and opens a new one at that
  point. Untagged calls are kept with `tgid = NULL` and shown in an "unknown"
  lane.
  scanner-api's `/api/status` gains a `call` field `{tgid, talkgroup, radio}` (null between calls, i.e. whenever op25 is not on a voice channel). Only a tag observed at or after the call's first frame can name it.
- **Encoding:** frames are already mono, pipe into a per-call `ffmpeg -f s16le -ar 8000
  -ac 1 -i - -b:a 16k` writing to a `.part` file. Rename it on close. Calls
  shorter than `P25REC_MIN_SEC` (0.5 s) are discarded.
- **Index:** insert a `calls` row on close (`start_ts, end_ts, duration, tgid,
  talkgroup, radio, path, transcript = NULL`).
- **Robustness:** forwarding never depends on the encoder or the DB. Encoder or
  DB errors are logged and drop that clip only. `Restart=always`,
  `RestartSec=1`. The UDP sockets are bound and forwarding starts before the
  archive dir or DB are touched; the recorder thread opens the DB itself and
  retries every 30 s, dropping recording copies until it can. On DB open it renames orphaned `.part` files to final and
  indexes them as partial (`end_ts` = file mtime). `ems-stream` gets
  `Wants=p25-recorder`. op25-ems and liquidsoap are not ordered after it, so
  a recorder crash costs at most about 1 s of live audio.

### 2. `p25-continuous.service`

- `ffmpeg -i http://192.168.6.82:8000/ems.mp3 -c copy -f segment
  -segment_time 3600 -segment_atclocktime 1 -strftime 1
  …/continuous/%Y-%m-%d_%H%M%S.mp3` (stream copy, ~14 MB/h at 32 kbps).
  A restart mid-hour starts a new file instead of overwriting, and duration is estimated from size at 32 kbps.
- Independent of the recorder: if the tap misbehaves, this still records.
  `Restart=always`, `RestartSec=5`.
- No DB rows: the archive service derives coverage from the segment file names
  and sizes. A missing or short hour = a coverage gap.

### 3. `p25-archive.service`

One Python process (stdlib `http.server` + `sqlite3`, the dashboard pattern),
three threads:

- **Transcription worker:** selects untranscribed calls newest first, POSTs each
  clip to the existing `WHISPER_URL`/`WHISPER_TOKEN` (`transcribe.env`), and
  stores the text in `calls.transcript` and the full-text search index. It also
  appends a line to the existing daily JSONL
  (`/var/lib/scanner-compute/transcripts/YYYY-MM-DD.jsonl`, adding `tgid` and
  `talkgroup` fields), so the current `/api/transcript` and the live P25 panel
  keep working.
  Transcripts are appended to the daily JSONL only for calls under 15 min old (live panel). Backfilled calls go to the DB only, so the JSONL stays in time order.
  - A circuit breaker backs off when gti-ai is offline, the same way
    `transcribe.py` does.
  - Backfill covers the whole 7-day window.
  - Clips under 1 s are not transcribed.
  - `transcribe.py`'s monitor (rolling-window) mode is turned off
    (`TRANSCRIBE_ALWAYS=false`), leaving a single transcriber.
- **Pruner (hourly):** deletes clips and rows older than 7 days and continuous
  files older than 48 h, skipping anything referenced by an incident. It then
  enforces `P25ARCH_MAX_BYTES` (default 4 GB) by deleting the oldest
  non-incident clips first.
- **HTTP on :8083:** the page plus the JSON API below.

### 4. Storage: `/var/lib/p25-archive/archive.db`

```sql
calls(id INTEGER PK, start_ts REAL, end_ts REAL, duration REAL, tgid INT,
      talkgroup TEXT, radio TEXT, path TEXT, transcript TEXT, partial INT)
calls_fts USING fts5(transcript, talkgroup, content='calls', content_rowid='id')
incidents(id INTEGER PK, name TEXT, note TEXT, start_ts REAL, end_ts REAL,
          created_ts REAL)
```

- WAL mode. The recorder is the only writer of new rows; the archive service
  updates transcripts and prunes. Both use `busy_timeout`.
- **Keep:** copies the span's clips and the continuous hours it overlaps into
  `incidents/<id>/`, along with a `transcript.json` snapshot. Incidents never
  expire and are excluded from the pruner and the size cap.

### 5. Auto-return + latch

- scanner-api writes `r2-latch.json` (`{mode, latched, hold_until}`) before invoking `r2-mode.sh <mode>`, which keeps the sudoers entry unchanged. `r2-mode.sh` writes `r2-state.json` and history, removes `r2-latch.json` when the mode is p25, and serializes switches with `flock`. A latch only counts while its `mode` matches the running mode.
- `r2_return.sh` (run by `r2-return.timer` every minute):
  - mode is `p25` → nothing.
  - latched → nothing.
  - `now < hold_until` → nothing.
  - idle (no R2 unit running, nothing `failed` that r2-watch owns) →
    `r2-mode.sh p25`.
  - another mode with `now - since ≥ R2_RETURN_AFTER_SEC` (default 1800) →
    `r2-mode.sh p25`.
  - A 120 s cooldown applies after any switch, so it never fights r2-watch or
    op25-watch mid-recovery.
- `scanner_api.py`: `POST /api/r2/mode` accepts optional `latch` (bool) and
  `hold_until` (epoch). Both default to off, so radio.rg2.io/dash and the
  Android app are unchanged. `GET /api/r2/state` adds `latched`,
  `hold_until` and `returns_at`. These are writes covered by the existing
  off-LAN `homelab-admin` guard.
- **Mode switcher UI:** a 🔒 toggle beside each non-P25 mode. The header shows
  `ATC · back to P25 in 23 min` or `ATC · 🔒 latched`.
- **atc-rec (.84):** sends `hold_until` = window end, so a scheduled recording
  is never cut short. The return to P25 happens afterward through the timer.

## Timeline page: `ems.rg2.io/archive`

Plain JS + `<canvas>`, no framework or build step. It's served by
`p25-archive` and proxied through scanner-api.

```
┌ [1h][6h][24h][48h][7d]  jump to: [2026-10-01 14:30]   search: [structure fire    ] ┐
├────────────────────────────────────────────────────────────────────────────────────┤
│ Sheriff/Law Disp  ▮ ▮▮   ▮      ▮▮▮▮ ▮       ▮  ▮                                    │
│ Jackson PD        ▮    ▮▮      ▮       ▮▮                                            │
│ Fire Disp              ▮▮▮▮▮▮▮ ▮▮                                                    │
│ other (n)         ▮ ▮ ▮  ▮ ▮   ▮ ▮                                                   │
│ coverage  ████████████████░░░░(ATC)░░░░██████████████████                            │
│           14:00        14:15        14:30▲playhead   14:45                           │
├──────────────────────────────────────┬─────────────────────────────────────────────┤
│ ▶ ⏸  1x 1.5x 2x  [calls|continuous]   │ 14:31:07 Fire Disp   "Engine 3 respond to…" │
│ now: Fire Disp · radio 88039 · 0:12  │ 14:31:22 Sheriff     "10-4, en route"       │
│ [Keep selection as incident…]        │ 14:32:40 EMS         "Medic 2 on scene"     │
└──────────────────────────────────────┴─────────────────────────────────────────────┘
```

- **Lanes:** one per talkgroup in the visible range, ordered by call count. The
  top 12 get their own lanes and the rest are grouped into "other (n)".
  Clicking a lane label filters to that talkgroup (several can be selected).
  Block color comes from the tgid category in `moswin-tgid-tags.tsv`
  (police/fire/EMS/other).
- **Navigation:** range buttons, a jump-to time picker, wheel to zoom, drag to
  pan, click to set the playhead. The URL carries `?t=&span=&tg=`, so a view
  can be bookmarked or shared.
- **Coverage strip:** clip coverage, continuous coverage, and bands from
  `r2-history.jsonl` labelled with the other mode. An empty stretch means "not
  recorded", not "quiet".
- **Player:** one `<audio>` element.
  - **Calls mode** plays the filtered calls back-to-back from the playhead,
    skipping silence.
  - **Continuous mode** loads the hour file at the playhead offset.
  - Speeds: 1x, 1.5x, 2x.
- **Transcript pane:** follows the playhead. Clicking a line plays that call.
  Untranscribed calls show "(pending transcription)".
- **Search:** full-text search over transcripts and talkgroups. Results list
  times, and clicking one centers the timeline there.
- **Keep:** shift-drag a span, then "Keep as incident…" with a name and note.
  `/archive/incidents` lists incidents, and each one opens in the same timeline
  view, limited to its span.

### API (`/api/archive/*`, JSON; also the radio-android contract)

| Method | Path | Returns |
|---|---|---|
| GET | `calls?from=&to=&tg=` | calls (id, times, tgid, talkgroup, radio, transcript) |
| GET | `search?q=&limit=` | matching calls (full-text search), newest first |
| GET | `coverage?from=&to=` | clip spans, continuous hours, mode bands |
| GET | `clip/<id>` | `audio/mpeg` (supports Range requests) |
| GET | `continuous?ts=` | `{url, offset_sec}` for the hour file containing `ts` |
| GET | `continuous/<date>/<HH>.mp3` | `audio/mpeg` (Range) |
| GET | `incidents`, `incidents/<id>` | incident list / detail |
| POST | `incidents` | create from `{name, note, from, to}` (write-guarded) |
| DELETE | `incidents/<id>` | remove (write-guarded) |

Write guard: scanner-api's proxy applies its existing check (off-LAN writes need
`homelab-admin`, keyed on `X-Real-IP` + `X-authentik-groups`) before forwarding.
`p25-archive` binds to 127.0.0.1 only, so the proxy is the only way in.

## Error handling summary

| Failure | Effect | Recovery |
|---|---|---|
| Recorder crash | `/ems.mp3` silent ≤ ~1 s, current clip partial | `Restart=always` 1 s; `.part` salvage on start |
| Encoder/DB error | That clip lost; forwarding continues | Logged |
| Whisper offline | Clips queue untranscribed | Breaker; backfill on return |
| Icecast down | Continuous gap | `Restart=always`; gap shown on strip |
| Disk pressure | Oldest non-incident clips pruned | `P25ARCH_MAX_BYTES` cap |
| P25 dark (other mode / outage) | No clips | Coverage strip shows the gap; existing watchdogs recover P25 |

## Testing

- **`tests/test_p25_recorder.py`:** a fake op25 UDP sender and a listener on
  the forward port. Covers:
  - every datagram is forwarded in order and byte-identical, even with the
    encoder stubbed to fail;
  - gap-based and control-packet-based call closing;
  - a tgid change splits the clip;
  - sub-minimum calls are dropped;
  - `.part` salvage.
- **`tests/test_p25_archive.py`:** a temporary SQLite database and temp dirs.
  Covers:
  - retention by age;
  - incident protection;
  - the size cap;
  - full-text search;
  - each API endpoint's shape;
  - Range responses;
  - the transcription worker against a stub Whisper (success, breaker,
    newest-first backfill, JSONL append).
- **`tests/test_r2_return.sh`:** an op25-watch-style shim harness covering:
  - p25 no-op;
  - latched;
  - hold_until;
  - idle return;
  - the 30-min return;
  - cooldown.
- **scanner repo:** tests for latch/hold_until passthrough and the proxy write
  guard.
- **Live acceptance on .83:**
  1. `/ems.mp3` still plays normally after the port change.
  2. Clips appear per call with talkgroups, and transcripts fill in.
  3. `systemctl kill p25-recorder`: live audio returns within about 2 s and the
     continuous recording has no gap.
  4. With `R2_RETURN_AFTER_SEC=120`: ATC unlatched returns to P25, and ATC
     latched stays.
  5. Searching a phrase heard live finds the call, and Keep creates an incident
     that survives a prune run.

## Rollout + rollback

Deploy with a scanner-compute re-provision plus a scanner repo `deploy.sh`.
`ems.liq` moves to 23460 and the recorder starts in the same step.

**Rollback:** `systemctl mask --now p25-recorder` first (it owns 23456/23457), then set
`ems.liq` back to `-u 23456` and restart `ems-stream`. Mask, not disable: `ems-stream` has
`Wants=p25-recorder`, so restarting it would start a merely-disabled recorder again and it
would race `audio.py` for 23456. Stop and disable `p25-continuous`, `p25-archive`,
and `r2-return.timer`, and set `TRANSCRIBE_ALWAYS=true`. Archived data stays on disk.
To roll forward again, `systemctl unmask p25-recorder` and re-provision.

## Out of scope

- A radio-android archive screen (the API is ready for it).
- Per-talkgroup alerts and notifications.
- Transcribing the continuous recording.
- Phone-optimized timeline layout.
