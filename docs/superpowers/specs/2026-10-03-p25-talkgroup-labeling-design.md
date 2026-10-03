# P25 talkgroup identification + labeling — design

**Date:** 2026-10-03 · **Status:** approved in brainstorming, pending spec review
**Hosts:** scanner-compute (LXC 901, 192.168.6.83)
**Repos:** platform (`terraform/modules/scanner-compute`), scanner (`v2/scanner_api.py`)

## Goal

Most MOSWIN talkgroups heard from the discone show as `TG 4241`. Turn the P25
archive into a work surface for identifying them: layered labels with a visible
source/confidence, evidence (hit counts, radio IDs, county inference) to label
from, and exports clean enough to submit back to RadioReference.

```
user override  >  RadioReference  >  MOSWIN structural inference  >  raw "TG nnnn"
```

Success = from `ems.rg2.io` on a phone, while listening, the user can tap a
talkgroup label anywhere it appears, see who's talking on it and what county it
probably belongs to, filter the timeline to it, give it a name — and that name
shows on the live status, the timeline, and every old clip within seconds.
Then export the user's findings as an RR-submission CSV.

## Decisions (from brainstorming)

| Topic | Decision |
|---|---|
| RR access | User has Premium; **app key pending**. CSV import (RR export + trunk-recorder) works now; SOAP client built but **disabled until `RR_APP_KEY` is set**. |
| TG label tap (timeline, transcript rows, now-playing) | **Popover**: Filter-to (add) · Only this · Edit label, plus evidence (top RIDs, inferred county, mismatch). |
| Overrides persistence | **rf-inventory pattern**: live CSV on .83; Export page "Commit" pushes it to branch `talkgroup-overrides` of this repo via an LXC-generated deploy key. Never `main`. Degrades to save-to-disk without the key. |
| Live label propagation | **Approach 1**: p25-archive owns resolution and atomically rewrites `moswin-tgid-tags.tsv`; scanner-api hot-reloads it by mtime and stops preferring op25's startup `tag`. Rejected: scanner-api HTTP lookups to p25-archive (couples the live path to the archive); a shared library vendored in two repos (drift). |
| Ingest path | **Untouched.** RIDs are already captured (`calls.radio`, ~70% of calls). Activity is aggregated from `calls`, never in the recorder's forwarding path. |
| Label at read time | Archive responses carry the **resolved** label alongside the stored `calls.talkgroup`; call rows are never rewritten. |

## Current state (observed 2026-10-03)

- 8 hand labels in `/opt/scanner-compute/moswin-tgid-tags.tsv` (keep-if-absent in
  `provision-scanner.sh.tpl`), all Cape County. op25's `trunk.tsv` points at it, so
  op25 emits a startup-time `tag`; scanner-api `label_for` = op25 tag > TSV > `TG n`.
- ~34 h of archive: 25 TGs, 228 RIDs. Top unknowns 4241 (643 calls, all 88xxx =
  Cape), 4203, 55, 6103 (Perry), 57, 6703 (Scott), 6711. 55/57/3412/3525 are
  statewide/regional (no county prefix).
- The V1 Pi file `scanner/files/opt/scanner/p25/moswin_talkgroups.tsv` (SDRTrunk
  era) is not in the live chain; out of scope.

## Architecture

```
op25 ──terminal JSON──► scanner-api (.83:8081) ──/api/status.call──► p25-recorder ──► archive.db calls
                             ▲  hot-reload by mtime                                     │
                             │                                                          ▼
               moswin-tgid-tags.tsv ◄── atomic rewrite ── p25-archive (127.0.0.1:8083)
                                                           ├─ activity aggregator (calls → counters)
                                                           ├─ resolver (overrides CSV > rr > inferred)
                                                           ├─ RR sync (CSV upload / SOAP, weekly)
                                                           └─ /archive, /archive/talkgroups, /api/archive/talkgroups/*
```

All new platform code sits next to `p25_archive.py` and is provisioned by the
existing scanner-compute module (same copy-the-files pattern as `p25_db.py`).

### Units

| File | Purpose | Depends on |
|---|---|---|
| `tg_store.py` | Schema + CRUD for the new tables; `resolve(tgid)` / `resolve_many()` → `{label, source, confidence}`; tags-TSV writer. | sqlite3, `tg_overrides`, `moswin_inference` |
| `tg_overrides.py` | Load/save the overrides CSV (sorted by TGID, fixed columns, atomic temp+rename); mtime reload; one-time migration of the existing tags TSV. | csv |
| `moswin_inference.py` | County block table, suffix template, statewide class, RID→county, mismatch check. Pure functions. | — |
| `rr_import.py` | Parse RR-export and trunk-recorder CSVs; SOAP client (`zeep`-free — hand-built envelope via `urllib`); `sync(rows)` with counts. | `tg_store` |
| `tg_export.py` | All / dirty / RIDs / diff-vs-RR CSVs; mark-submitted. | `tg_store` |
| `tg_git.py` | Commit + push the overrides CSV to branch `talkgroup-overrides` (ported from rf-inventory's `/api/commit`). | git, deploy key |
| `p25_archive.py` | Wire the routes, the aggregator loop and the RR schedule into the existing service. | all above |
| `p25_archive.html` | Popover on lane names, transcript-row TG spans and now-playing; resolved labels in lanes. | — |
| `p25_talkgroups.html` | New page: tabs **Unknown · All · Radios · Export**, same styling, phone-first. | — |

## Data model

Added to `archive.db` with `CREATE TABLE IF NOT EXISTS` (additive; no existing
table changes, nothing dropped).

```sql
CREATE TABLE IF NOT EXISTS talkgroups(
  tgid INTEGER PRIMARY KEY,
  alpha_tag TEXT, description TEXT, category TEXT, tag TEXT, mode TEXT,
  source TEXT NOT NULL DEFAULT 'none',          -- user|rr|inferred|none (effective)
  confidence INTEGER, notes TEXT,
  rr_alpha_tag TEXT, rr_description TEXT, rr_category TEXT, rr_tag TEXT, rr_mode TEXT,
  rr_synced_at REAL, user_modified_at REAL, submitted_at REAL,
  dirty INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS talkgroup_activity(
  tgid INTEGER PRIMARY KEY, hits INTEGER NOT NULL DEFAULT 0,
  first_heard REAL, last_heard REAL, total_seconds REAL NOT NULL DEFAULT 0,
  encrypted_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS radio_ids(
  rid INTEGER PRIMARY KEY, first_heard REAL, last_heard REAL,
  hit_count INTEGER NOT NULL DEFAULT 0, label TEXT, inferred_agency TEXT);
CREATE TABLE IF NOT EXISTS tg_rid_links(
  tgid INTEGER, rid INTEGER, count INTEGER NOT NULL DEFAULT 0, last_seen REAL,
  PRIMARY KEY(tgid, rid));
CREATE TABLE IF NOT EXISTS tg_meta(k TEXT PRIMARY KEY, v TEXT);  -- agg_last_call_id, rr_last_sync, ...
```

- **The overrides CSV is the source of truth for user rows**; the `talkgroups`
  user fields are a cache rebuilt from it on load/mtime change. RR fields live
  only in `rr_*`, so an RR sync can never touch a user value.
- **RID labels** are also user data: they live in a second overrides file
  `rid_overrides.csv` (`rid,label,notes`), same handling, committed alongside.
- **Encryption:** the recorder only stores calls that produced audio, so
  `encrypted_count` stays 0 until scanner-api reports it. scanner-api adds an
  optional `encrypted` field to `/api/status.call` (op25 exposes it in
  `trunk_update`/`change_freq`); scanner-api appends encrypted call events to its
  existing `call-events.jsonl`, and the aggregator counts them from there. No
  recorder change.
  **Verified live 2026-10-03:** op25's `trunk_update` message carries a top-level
  `encrypted` flag; op25's own `tag` on change_freq is empty, so the published TSV is
  the effective label source.

### Overrides CSV format

`/var/lib/p25-archive/talkgroup_overrides.csv` (path from env):

```
tgid,alpha_tag,description,category,tag,mode,confidence,notes
4229,Jackson PD,Jackson Police Dispatch,Cape Girardeau County,Law Dispatch,D,100,
```

Sorted by `tgid`, this column order, UTF-8, `\n` line endings, no timestamps or
dirty flags (those live in the DB). `alpha_tag`: hard max 32 chars; the UI counter warns above RR's 16 (migrated hand labels exceed 16).
Editing it by hand works: the mtime reload picks it up.

**Migration (first run, only if the CSV doesn't exist):** each row of the current
tags TSV becomes an override; `"Jackson PD (Police)"` splits into
`alpha_tag=Jackson PD`, `category=Police`, confidence 100. The TSV is then
regenerated by the resolver (it is no longer hand-edited; the provisioner's
keep-if-absent seed stays as a cold-start fallback).

## Resolution

```
resolve(tgid):
  override row        → source=user,     confidence=row.confidence or 100
  rr_alpha_tag set    → source=rr,       confidence=90
  INFER_ENABLED and inference hit
                      → source=inferred, confidence=40 (statewide class: 30), alpha ends with "?"
  else                → source=none,     label "TG nnnn"
```

Inferred labels are computed, never stored in the overrides file. "Accept
inferred" / "Accept RR" in the UI copy the values into an override (source=user).
Accepted inference becomes confidence 60 with the `?` stripped; accepted RR becomes 100.

**Tags TSV publish:** after any change to overrides, RR data or (on the first
sight of a TG) activity, a synchronous writer (after each change; a few hundred lines, no debounce needed) rewrites
`/opt/scanner-compute/moswin-tgid-tags.tsv` via temp+rename with every TG that
has a non-`none` resolution: `tgid<TAB>label<TAB>source`. The existing
two-column readers (op25's trunk.tsv tag lookup, scanner-api's `load_tags`)
take column 2 and ignore column 3. Labels for `inferred` keep their `?`.

The p25-archive unit needs write access to that file: it runs as `scanner`; the
provisioner moves it to `/var/lib/p25-archive/tgid-tags.tsv` and symlinks the old path to it
(temp+rename needs a writable directory). Publish uses a unique temp file + a module lock
(concurrent writers) and never raises.

## MOSWIN inference

Data table in `moswin_inference.py` (a dict), citing
`https://wiki.radioreference.com/index.php/MOSWIN_Talkgroup_Blocks`, with a
"verify against RR" comment. It covers every row on that page (fetched
2026-10-03): Zone 3 4-digit prefixes `40xx`–`78xx` (Bollinger…Wright, incl. the
SE-MO set) and the 5-digit Zone 1/5 prefixes `240xx`–`314xx`, each with county,
zone, region, and RID blocks.

- **TG prefix:** 4-digit TGs → `tgid // 100`; 5-digit → `tgid // 100` against the
  3-digit-prefix rows. Known collision on the page (`72xx` listed for both
  St. Louis City and Ste. Genevieve) → the inference returns both, joined
  `"Ste. Genevieve/St. Louis City"`, and confidence drops to 25; RID evidence
  disambiguates (see mismatch).
- **Suffix template** (`tgid % 100`, low confidence — not every county follows it):
  `01 Law All · 02 Law Travel · 03 Sheriff Disp · 04 Sheriff Ops · 05 Sheriff C2C ·
  06 Law Spec Events · 07 Law Municipal`. Unknown suffix → county only
  (`"Cape TG?"`).
- **Alpha tag** = `"<county abbr> <role>?"` using a per-county abbreviation in the
  table (`Cape`, `Scott`, `Perry`, `StFran`, …), hard-capped at 16 chars — e.g.
  4203 → `"Cape Sher Disp?"`. The long form (`"Cape Girardeau County Sheriff
  Dispatch (inferred)"`) goes in `description`.
- **Statewide class:** TGIDs < 1000 and blocks not on the page (e.g. 34xx/35xx)
  → `"Statewide/Reg ?"`, confidence 30, no county, exempt from mismatch.
- **RID → county:** match the RID against each block (`88xxx` = 88000–88999,
  `1xx` = 100–199, `919xxx` = 919000–919999, literal `6800`). Longest/most
  specific match wins. Unmatched → `None`. Stored in `radio_ids.inferred_agency`.
- **Mismatch:** for a county-prefixed TG with ≥ 5 RID-hits whose RIDs have a
  known county, if > 50% of those hits belong to a different county than the
  prefix, report `{expected, observed, share}`. Shown as a badge (Unknown view,
  popover); logged once per change of state.

## RadioReference

- **CSV import** (Export page upload, `POST /api/archive/talkgroups/import` with
  a `text/csv` body; format auto-detected from the header):
  - RR site export: `Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category`
    (RR's talkgroup download; extra columns ignored).
  - trunk-recorder `talkgroups.csv`: the same seven columns, with or without the
    header row; with no header, columns are positional.
- **SOAP client:** RR web service (`https://api.radioreference.com/soap2/`,
  `getTrsTalkgroups` with `authInfo{username,password,appKey,version}`). MOSWIN's
  system id is **looked up** (`getTrsBySysid`/search by name) rather than
  assumed, then cached in `tg_meta`. Credentials come only from
  `/etc/scanner-compute/rr.env` (keep-if-absent, 0600 `scanner:scanner` — the unit runs as `scanner` — never committed; the deploy key likewise):
  `RR_USER`, `RR_PASS`, `RR_APP_KEY`. No key → the client is disabled and the UI
  shows "RR API: no app key — use CSV import".
- **Sync semantics** (one transaction): for each incoming row, write `rr_*` and
  `rr_synced_at`; count `added` (new tgid), `updated` (any `rr_*` changed),
  `unchanged`. User override rows are never modified — their `rr_*` shadow
  updates, so the UI can show "RR says X, you say Y". Summary logged and stored
  in `tg_meta.rr_last_sync`.
- **Schedule:** `RR_SYNC_DAYS` (default 7) checked hourly in the archive loop; only
  runs when the key is set. Manual **Sync now** button. Four requests per sync
  (categories, talkgroups, tags; zip→county→sid only on first run, then cached) —
  no polling, results cached in the DB. Schedule: 7 days after a successful sync;
  failures back off `RR_RETRY_HOURS` (default 6); a success clears `rr_last_error`.

## UI

### Timeline popover (`p25_archive.html`)

Tapping a TG label — canvas lane name, the `.tg` span in a transcript row (the
rest of the row still plays), or the now-playing line — opens a popover:

```
┌─────────────────────────────────┐
│ 4241 · 0x1091     [inferred 40%]│
│ Cape TG?                        │
│ 643 calls · last 2m ago         │
│ RIDs 88124 88094 88076 (Cape)   │
│ ⚠ RIDs mostly Scott (62%)       │   ← only if mismatch
│ [Filter +] [Only this] [Edit ✎] │
└─────────────────────────────────┘
```

- **Filter +** toggles the TG in the existing `S.tg` set; **Only this** replaces
  it. A chip row above the canvas shows active filters (`Cape Sheriff ✕`, `clear`).
- **Edit** opens the shared edit form (below) as a `<dialog>`.
- Lanes and transcript rows show the **resolved** label from
  `GET /api/archive/talkgroups` (already fetched as `S.tgs`; now carries
  label/source), falling back to the stored `c.talkgroup`.
- Lane-name hit-testing stays on `mouseup` (mobile browsers synthesize mouse events
  for taps; the popover covers phone use).

### Talkgroups page (`/archive/talkgroups`)

Same CSS variables and fonts as the timeline; single column under 600 px.

1. **Unknown** (default): TGs with `source != user`, sorted by hits desc. Rows:
   TGID dec+hex, label + source badge, hits, last heard, encrypted count, top 3
   RIDs (label or inferred county), inferred guess, mismatch badge, ▶ for the last
   5 clips (`/api/archive/clip/<id>`). Actions: Accept inferred · Accept RR · Edit.
   On a phone each row is a card.
2. **All**: filters source / category / county / tag / dirty-only / heard in last N
   days, plus text search over tgid/alpha/description/notes.
3. **Radios**: RID, label (inline edit), inferred county, hits, TGs seen on, last
   heard.
4. **Export**: download buttons (all, dirty, RIDs, diff-vs-RR); Mark as submitted;
   CSV import upload; RR status + Sync now; **Commit overrides to git** with the
   last commit result.

**Edit form:** alpha_tag (≤16, counter), description, category, tag (dropdown of RR
service tags: Law Dispatch, Law Tac, Law Talk, Fire Dispatch, Fire-Tac, Fire-Talk,
EMS Dispatch, EMS-Tac, EMS-Talk, Hospital, Interop, Emergency Ops, Multi-Dispatch,
Multi-Tac, Multi-Talk, Public Works, Transportation, Schools, Security, Utilities,
Corrections, Data, Other), mode (D/DE/A), confidence (0–100), notes. Shows RR's
values beside each field when they differ. Save → override CSV + `dirty=1`.
A **Revert to RR/inferred** action deletes the override row.

### ems.rg2.io live view

scanner-api already serves `talkgroup` in `/api/status.call`; with the TSV
hot-reload, the live P25 panel shows resolved labels with no UI change. Adding
the source badge and the tap-to-edit link on the live page (scanner repo
`CAPTIONS_HTML`) is in scope: the label links to
`/archive/talkgroups#tg=<tgid>`, which opens the edit form.

## HTTP API (p25-archive, all under the existing proxy + write guard)

| Method | Path | Notes |
|---|---|---|
| GET | `/archive/talkgroups` | page |
| GET | `/api/archive/talkgroups` | `{tgid: {label, source, confidence, category, ...}}` — the existing route, extended (timeline-compatible) |
| GET | `/api/archive/talkgroups/list?view=unknown\|all&...filters` | rows + activity + top RIDs + inference + mismatch |
| GET | `/api/archive/talkgroups/<tgid>` | full detail incl. `rr_*`, last 5 clips |
| POST | `/api/archive/talkgroups/<tgid>` | save override (JSON) |
| POST | `/api/archive/talkgroups/<tgid>/accept` | `{"from": "rr"\|"inferred"}` |
| DELETE | `/api/archive/talkgroups/<tgid>/override` | revert |
| GET | `/api/archive/radios` | RID rows |
| POST | `/api/archive/radios/<rid>` | `{label, notes}` |
| POST | `/api/archive/talkgroups/import` | `text/csv` body → sync summary |
| POST | `/api/archive/talkgroups/rr-sync` | SOAP sync now (409 if no key) |
| GET | `/api/archive/talkgroups/export.csv?set=all\|dirty\|diff` / `/api/archive/radios/export.csv` | downloads (`Content-Disposition: attachment`) |
| POST | `/api/archive/talkgroups/mark-submitted` | `{"set": "dirty"\|"diff"}` |
| POST | `/api/archive/talkgroups/commit` | git push to `talkgroup-overrides` |

Off-LAN writes need `homelab-admin` (the existing scanner-api guard). Request
bodies capped at 1 MB.

## Exports

- **Talkgroups** (all / dirty): `Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category`
  — resolved user/RR values; inferred rows are excluded unless accepted.
- **RIDs:** `RID,Label,Agency,Notes,First Heard,Last Heard` (ISO-8601 CDT).
- **Diff vs RR:** rows where the user override differs from `rr_*` or RR has no
  entry: the seven columns + `RR Alpha Tag,RR Description,Notes,Hits,First Heard,
  Last Heard,RIDs Observed` (top 10 RIDs, `;`-separated) — paste-ready for an RR
  database submission or the MOSWIN forum thread.
- **Mark as submitted** clears `dirty` and sets `submitted_at` on the exported set.

## Activity aggregator

A loop in p25-archive (every 30 s) reads `calls` with `id > tg_meta.agg_last_call_id`
in id order and, per call: bumps `talkgroup_activity` (hits, first/last heard,
total_seconds), and, when `radio` is set, `radio_ids` and `tg_rid_links`;
then advances the watermark, all in one transaction. Idempotent and prune-safe
(it only ever moves forward; pruned rows were already counted). On the first
run it backfills from the oldest surviving call. A TG's first appearance in
`talkgroup_activity` logs `tg: first heard <tgid> (<inferred label>)` and
triggers a TSV publish. Encrypted events are read from scanner-api's
`call-events.jsonl` with a byte-offset watermark (rotation → restart from 0 of
the new file, guarded by inode).

## Configuration

`/etc/scanner-compute/p25-archive.env` (existing, keep-if-absent; new keys default
in code so existing hosts need no edit):

| Key | Default |
|---|---|
| `TG_OVERRIDES` | `/var/lib/p25-archive/talkgroup_overrides.csv` |
| `RID_OVERRIDES` | `/var/lib/p25-archive/rid_overrides.csv` |
| `TGID_TAGS` | `/opt/scanner-compute/moswin-tgid-tags.tsv` (already used) |
| `INFER_ENABLED` | `true` |
| `RR_SYNC_DAYS` | `7` |
| `RR_ENV` | `/etc/scanner-compute/rr.env` |
| `TG_GIT_REPO` / `TG_GIT_BRANCH` / `TG_GIT_KEY` | clone dir under `/var/lib/p25-archive/git`, `talkgroup-overrides`, `/etc/scanner-compute/p25-deploy_key` |

## scanner repo changes (`v2/scanner_api.py`)

- `load_tags` → mtime-checked reload (stat each poll, cheap), parse ≥ 2 columns,
  keep the third (`source`).
- `label_for` precedence → **TSV > op25 tag > `TG n`** (op25's tag is frozen at
  op25 start). `/api/status.call` gains `label_source` and optional `encrypted`.
- `_proxy_archive` forwards `Content-Disposition` in responses (CSV downloads).
- Live P25 panel: source badge + tap → `/archive/talkgroups#tg=<tgid>`.
- Tests: hot-reload on mtime change; precedence; `/api/status.call` shape.

This is the only change near the ingest/decoder path; it is confirmed with the
user before it ships, as the original prompt asked.

## Error handling

- Malformed import rows are skipped and returned in the summary
  (`{"added", "updated", "unchanged", "skipped": [{"line", "error"}]}`); the import
  is a single transaction.
- Override/TSV writes are temp+rename; a failed TSV write logs and retries on the
  next change (the old file stays valid).
- RR SOAP errors (auth, quota, network) → logged + surfaced on the Export page;
  the previous `rr_*` data stays.
- Git commit failure → the CSV is still saved; the UI shows the git error.
- p25-archive down → scanner-api keeps the last TSV; recorder unaffected.

## Testing

Extends `terraform/modules/scanner-compute/tests/` (stdlib `unittest`, as today):

- `test_moswin_inference.py`: prefix lookup (4- and 5-digit), suffix roles, the
  72xx collision, statewide class, RID blocks (`1xx`, `88xxx`, `919xxx`, `6800`),
  mismatch thresholds, 16-char alpha truncation.
- `test_tg_store.py`: precedence user > rr > inferred > none; INFER off; RR sync
  leaves user rows and updates their shadow; counts; aggregator idempotence +
  backfill + post-prune; TSV publish content.
- `test_tg_overrides.py`: sorted stable write, hand-edit reload, TSV migration
  (`"X (Police)"` split), alpha length validation.
- `test_rr_import.py`: both CSV formats (header/no header), malformed rows; SOAP
  envelope build + response parse against a recorded fixture (no network).
- `test_tg_export.py`: round-trip export → import; diff-vs-RR set; mark-submitted.
- `test_p25_archive_http.py`: new routes, write paths, 1 MB cap.

## Rollout

1. Merge platform + scanner branches; `terraform taint` +
   `apply` scanner_compute (copies new files, chowns the TSV, restarts p25-archive).
   First start migrates the 8 labels and backfills activity.
2. Deploy scanner-api (`deploy.sh`); verify `/api/status.call.label_source`.
3. Generate the deploy key on .83 and add it to GitHub (write, this repo).
4. When the RR app key arrives: fill `rr.env`, hit Sync now.

**Rollback:** stop p25-archive's talkgroup loops by reverting the files; the TSV
is still a valid 2-column file, so scanner-api/op25 keep working. The new tables
are additive and can be left in place.

## Out of scope

- The V1 Pi SDRTrunk TSV + `gen_aliases.py`.
- Changing op25's trunk.tsv tag handling (op25 only reads it at start; the
  resolver's TSV still gives op25 good labels after its next restart).
- RR submission automation (RR has no submission API; export is paste-ready).

## Execution rulings (Task 12 amendments)

- MOSWIN table verified against the rendered RR page: St. Louis City has no TG prefix
  (72xx = Ste. Genevieve only, so no real collision); St. Louis City RID blocks include
  210xxx and a literal 2200xxx.
- Activity watermark is (call id, start_ts): `calls.id` is a reusable rowid (a prune can
  empty the table).
- p25 deploy key: `/etc/scanner-compute/p25-deploy_key`; git push only to branch
  `talkgroup-overrides`, refusing main/master.
- Overrides: `/var/lib/p25-archive/talkgroup_overrides.csv` and `rid_overrides.csv`; the
  commit pushes both to `terraform/registry/`.
