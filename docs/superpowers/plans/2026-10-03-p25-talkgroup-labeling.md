# P25 Talkgroup Labeling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Layered talkgroup labels (user > RadioReference > MOSWIN inference > raw) with evidence, a phone-usable labeling UI, live-label propagation, and RR-submission exports, on the existing P25 archive.

**Architecture:** New focused stdlib-Python modules beside `p25_archive.py` (inference, overrides file, store/resolver, activity aggregator, RR import, export, git push, HTTP routes) share `archive.db`. p25-archive owns resolution and atomically publishes the tags TSV that scanner-api hot-reloads. Two static pages (timeline popover + `/archive/talkgroups`) share one `tg_edit.js`.

**Tech Stack:** Python 3.12 stdlib only (sqlite3 3.45+ UPSERT, csv, urllib, xml.etree), vanilla JS, bash provisioner rendered by Terraform `templatefile()`.

**Spec:** `docs/superpowers/specs/2026-10-03-p25-talkgroup-labeling-design.md`

## Global Constraints

- No new dependencies: stdlib Python only; no npm, no `zeep`.
- All new platform code lives in `terraform/modules/scanner-compute/`; tests in its `tests/`, run with `cd terraform/modules/scanner-compute && python3 -m unittest discover -s tests`.
- Ingest/forwarding path (`p25_recorder.py`, op25 units) is NOT modified.
- Schema changes are additive only: `CREATE TABLE IF NOT EXISTS`; no existing table altered or dropped.
- Precedence: `user > rr > inferred > none`; confidence defaults user=100, rr=90, inferred=40 (county only 35, 72xx collision 25, statewide 30).
- Inferred alpha tags always end in `?`; inferred values are never written to the overrides file unless the user accepts them.
- `alpha_tag`: hard max 32 chars; UI warns above RR's 16 (spec amended in Task 12: migrated hand labels exceed 16).
- RR export header exactly `Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category`; RID export exactly `RID,Label,Agency,Notes,First Heard,Last Heard`.
- Overrides CSV: sorted by key, fixed column order, `\n` line endings, UTF-8, temp+rename writes, no transient fields.
- Secrets (`rr.env`, deploy key) are never committed; both `0600 scanner:scanner` under `/etc/scanner-compute/`.
- Templatefile: Python/HTML files are injected via `${var}` in quoted heredocs — never add `$${`/`%{` escaping inside the injected files; heredoc delimiters must not appear in file content.
- Never `terraform fmt -recursive`. Provisioner edits: `systemctl enable` + `restart`, never `enable --now`.
- Off-LAN writes are guarded by scanner-api's existing write guard; p25-archive caps request bodies at 1 MB.
- Times shown/exported in CDT (`America/Chicago`).
- Commits end with `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`.

## Review Focus

1. **A hand-edited or partially written overrides CSV** (blank lines, BOM, non-numeric tgid, extra columns) must load the valid rows and ignore the rest, never crash the service — Task 2 `test_tolerant_load`.
2. **A TG heard for the first time while its label is being edited** — aggregator and save run in different threads on different connections; both must commit without "database is locked" errors — Task 4 `test_aggregate_concurrent_with_save`.
3. **RR CSV export from the RR website with quoted commas and a UTF-8 BOM** (`"Sheriff, Dispatch"`) must import cleanly — Task 5 `test_quoted_commas_and_bom`.
4. **Re-running the aggregator after the 7-day prune deleted old calls** must not double-count or go backwards — Task 4 `test_post_prune_no_double_count`.
5. **The tags TSV path is a symlink** (`/opt/scanner-compute/moswin-tgid-tags.tsv` → `/var/lib/p25-archive/tgid-tags.tsv`); publishing must replace the target, not the link — Task 3 `test_publish_through_symlink`.

---

## File map

| File | Responsibility |
|---|---|
| Create `moswin_inference.py` | County block table, suffix roles, TG/RID inference, mismatch |
| Create `tg_overrides.py` | `OverrideFile` (CSV load/save/mtime reload), validation, TSV migration |
| Create `tg_store.py` | Schema, pure `resolve()`, `TgStore` (resolve_all, overrides, RR shadow apply, TSV publish, rows/detail/radios), `filter_rows()` |
| Create `tg_activity.py` | `aggregate()` calls→counters, `ingest_encrypted()` from scanner-api events |
| Create `rr_import.py` | CSV parse (RR export / trunk-recorder), RR SOAP client, `fetch_moswin()` |
| Create `tg_export.py` | CSV exports, `select_tgids()` |
| Create `tg_git.py` | Ensure repo checkout, commit + push to `talkgroup-overrides` |
| Create `tg_http.py` | All talkgroup/radio HTTP routes |
| Modify `p25_archive.py` | `Cfg` fields, bootstrap, dispatch to `tg_http`, labels on `/calls`, `tg_loop` |
| Modify `p25_archive.html` | Resolved labels, popover, filter chips |
| Create `tg_edit.js` | Shared edit dialog (`window.TgEdit.open`) |
| Create `p25_talkgroups.html` | Unknown / All / Radios / Export page |
| Modify `main.tf`, `provision-scanner.sh.tpl` | Ship files, TSV symlink, rr.env, deploy key |
| scanner repo `v2/scanner_api.py` | TSV hot reload, precedence, `label_source`/`encrypted`, Content-Disposition, live badge |

All paths below are relative to `terraform/modules/scanner-compute/` unless they start with `docs/`, `terraform/`, or `scanner:`.

---

### Task 1: MOSWIN inference

**Files:**
- Create: `moswin_inference.py`
- Test: `tests/test_moswin_inference.py`

**Interfaces:**
- Produces:
  - `infer_tg(tgid: int) -> dict | None` → `{"alpha_tag", "description", "category", "county", "tag", "confidence", "statewide": bool}`; `None` only for `tgid <= 0`.
  - `county_for_rid(rid: int) -> str | None`
  - `tg_counties(tgid: int) -> list[str]` (empty for statewide)
  - `mismatch(tgid: int, rid_hits: dict[int, int]) -> dict | None` → `{"expected": str, "observed": str, "share": float}`

- [ ] **Step 1: Write the failing tests**

```python
"""moswin_inference: TG prefix/suffix, RID blocks, mismatch."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import moswin_inference as mi  # noqa: E402


class TgTest(unittest.TestCase):
    def test_county_and_role(self):
        r = mi.infer_tg(4203)
        self.assertEqual(r["county"], "Cape Girardeau")
        self.assertEqual(r["alpha_tag"], "Cape Sher Disp?")
        self.assertEqual(r["confidence"], 40)
        self.assertEqual(r["tag"], "Law Dispatch")
        self.assertEqual(r["category"], "Cape Girardeau County")
        self.assertIn("(inferred)", r["description"])
        self.assertFalse(r["statewide"])

    def test_unknown_suffix_is_county_only(self):
        r = mi.infer_tg(4241)
        self.assertEqual((r["alpha_tag"], r["confidence"]), ("Cape TG?", 35))

    def test_five_digit_prefix(self):
        self.assertEqual(mi.infer_tg(26903)["county"], "Greene")

    def test_72xx_collision(self):
        r = mi.infer_tg(7203)
        self.assertEqual(r["county"], "St. Louis City/Ste. Genevieve")
        self.assertEqual(r["confidence"], 25)
        self.assertEqual(set(mi.tg_counties(7203)), {"Ste. Genevieve", "St. Louis City"})

    def test_statewide(self):
        for t in (55, 57, 3412, 3525):
            r = mi.infer_tg(t)
            self.assertTrue(r["statewide"], t)
            self.assertEqual((r["alpha_tag"], r["confidence"], r["county"]),
                             ("Statewide/Reg ?", 30, None))
        self.assertIsNone(mi.infer_tg(0))

    def test_alpha_never_exceeds_16_and_keeps_question_mark(self):
        for t in list(range(4000, 7900, 7)) + list(range(24000, 31500, 37)):
            r = mi.infer_tg(t)
            self.assertLessEqual(len(r["alpha_tag"]), 16, t)
            self.assertTrue(r["alpha_tag"].endswith("?"), t)


class RidTest(unittest.TestCase):
    def test_blocks(self):
        self.assertEqual(mi.county_for_rid(88124), "Cape Girardeau")
        self.assertEqual(mi.county_for_rid(919996), "Cape Girardeau")
        self.assertEqual(mi.county_for_rid(99556), "Scott")
        self.assertEqual(mi.county_for_rid(6800), "Washington")
        self.assertIsNone(mi.county_for_rid(4998))

    def test_shared_block_joins_names(self):
        self.assertEqual(mi.county_for_rid(150), "Perry/Washington")       # 1xx
        self.assertEqual(mi.county_for_rid(1154123), "Miller/Morgan")       # 1154xxx

    def test_narrowest_block_wins(self):
        # 1036 literal (Callaway) vs 1036xxx (Wright) don't overlap; 919xxx beats nothing else
        self.assertEqual(mi.county_for_rid(1036), "Callaway")
        self.assertEqual(mi.county_for_rid(1036500), "Wright")


class MismatchTest(unittest.TestCase):
    def test_match_is_none(self):
        self.assertIsNone(mi.mismatch(4241, {88124: 59, 88094: 56}))

    def test_other_county_majority(self):
        m = mi.mismatch(4241, {99556: 30, 88124: 10})
        self.assertEqual((m["expected"], m["observed"]), ("Cape Girardeau", "Scott"))
        self.assertAlmostEqual(m["share"], 0.75)

    def test_needs_five_known_hits(self):
        self.assertIsNone(mi.mismatch(4241, {99556: 4}))

    def test_unknown_rids_ignored(self):
        self.assertIsNone(mi.mismatch(4241, {4998: 100, 88124: 5}))

    def test_statewide_exempt(self):
        self.assertIsNone(mi.mismatch(55, {99556: 50}))

    def test_collision_either_county_ok(self):
        self.assertIsNone(mi.mismatch(7203, {82001: 20}))       # Ste. Genevieve RIDs


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd terraform/modules/scanner-compute && python3 -m unittest tests.test_moswin_inference -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'moswin_inference'`

- [ ] **Step 3: Write the implementation**

```python
"""MOSWIN structural inference: talkgroup/radio-ID blocks are allocated by county.
platform-managed — terraform re-apply rewrites it.

Source: RadioReference wiki, "MOSWIN Talkgroup Blocks"
  https://wiki.radioreference.com/index.php/MOSWIN_Talkgroup_Blocks
(fetched 2026-10-03). VERIFY against RR: the page has known oddities (72xx is
listed for both St. Louis City and Ste. Genevieve; a "2200xxx" St. Louis City
block is assumed to be a typo for 220xxx). Edit BLOCKS freely.

Inference is LOW confidence by design: counties don't all follow the suffix
template, and statewide/regional talkgroups have no county prefix.
"""

# (prefix, county, zone, region, rid_blocks). prefix = tgid // 100.
# 2-digit prefixes = 4-digit TGs (Zone 3); 3-digit = 5-digit TGs (Zones 1/5).
BLOCKS = [
    (40, "Bollinger", 3, "E", ["85xxx"]),
    (41, "Butler", 3, "E", ["86xxx"]),
    (42, "Cape Girardeau", 3, "E", ["87xxx", "88xxx", "919xxx"]),
    (43, "Carter", 3, "G", ["107xxx"]),
    (44, "Crawford", 3, "I", ["121xxx"]),
    (45, "Dent", 3, "I", ["122xxx"]),
    (46, "Douglas", 3, "G", []),
    (47, "Dunklin", 3, "E", ["92xxx"]),
    (48, "Franklin", 3, "C", ["51xxx", "81xxx"]),
    (49, "Howell", 3, "G", ["109xxx"]),
    (50, "Iron", 3, "E", ["93xxx"]),
    (51, "Jefferson", 3, "C", ["57xxx", "58xxx"]),
    (52, "Laclede", 3, "I", ["123xxx"]),
    (53, "Lincoln", 3, "C", ["62xxx"]),
    (54, "Madison", 3, "E", ["94xxx"]),
    (55, "Maries", 3, "I", ["124xxx"]),
    (56, "Mississippi", 3, "E", ["95xxx"]),
    (57, "New Madrid", 3, "E", ["96xxx"]),
    (58, "Oregon", 3, "G", ["110xxx"]),
    (59, "Ozark", 3, "G", ["111xxx"]),
    (60, "Pemiscot", 3, "E", ["97xxx"]),
    (61, "Perry", 3, "C", ["1xx", "31xxx"]),
    (62, "Phelps", 3, "I", ["125xxx"]),
    (63, "Pike", 3, "C", ["64xxx"]),
    (64, "Pulaski", 3, "I", ["130xxx"]),
    (65, "Reynolds", 3, "G", ["112xxx"]),
    (66, "Ripley", 3, "E", ["98xxx"]),
    (67, "Scott", 3, "E", ["99xxx"]),
    (68, "Shannon", 3, "G", ["113xxx"]),
    (69, "St. Charles", 3, "C", ["65xxx", "226xxx"]),
    (70, "St. Francois", 3, "C", ["70xxx"]),
    (71, "St. Louis", 3, "C", ["71xxx", "72xxx", "73xxx", "74xxx", "75xxx", "76xxx",
                               "77xxx", "78xxx", "79xxx", "80xxx"]),
    (72, "St. Louis City", 3, "C", ["200xxx", "201xxx", "202xxx", "204xxx", "205xxx",
                                    "206xxx", "207xxx", "208xxx", "209xxx", "212xxx",
                                    "215xxx", "216xxx", "217xxx", "218xxx", "220xxx",
                                    "221xxx", "222xxx", "223xxx"]),
    (72, "Ste. Genevieve", 3, "C", ["82xxx"]),
    (73, "Stoddard", 3, "E", ["100xxx"]),
    (74, "Texas", 3, "G", ["114xxx"]),
    (75, "Warren", 3, "C", ["83xxx"]),
    (76, "Washington", 3, "C", ["1xx", "9xx", "6800", "69xxx", "84xxx"]),
    (77, "Wayne", 3, "E", ["101xxx"]),
    (78, "Wright", 3, "G", ["115xxx", "1036xxx"]),
    (240, "Adair", 1, "B", []),
    (241, "Andrew", 5, "H", []),
    (242, "Atchison", 5, "H", ["1165xxx"]),
    (243, "Audrain", 1, "F", []),
    (244, "Barry", 1, "D", ["1102xxx"]),
    (245, "Barton", 1, "D", ["1103xxx"]),
    (246, "Bates", 5, "A", ["1051xxx"]),
    (247, "Benton", 5, "A", []),
    (248, "Boone", 1, "F", ["1143xxx"]),
    (249, "Buchanan", 5, "H", ["1166xxx"]),
    (250, "Caldwell", 5, "H", ["1171xxx"]),
    (251, "Callaway", 1, "F", ["1148xxx", "1036"]),
    (252, "Camden", 1, "F", ["1049xxx"]),
    (253, "Carroll", 5, "A", ["1053xxx"]),
    (254, "Cass", 5, "A", []),
    (255, "Cedar", 1, "D", []),
    (256, "Chariton", 1, "B", []),
    (257, "Christian", 1, "D", []),
    (258, "Clark", 1, "B", ["1083xxx"]),
    (259, "Clay", 5, "A", ["1055xxx"]),
    (260, "Clinton", 5, "H", ["1172xxx"]),
    (261, "Cole", 1, "F", ["1150xxx"]),
    (262, "Cooper", 1, "F", ["1151xxx"]),
    (263, "Dade", 1, "D", []),
    (264, "Dallas", 1, "D", []),
    (265, "Daviess", 5, "H", ["1173xxx"]),
    (266, "DeKalb", 5, "H", ["1174xxx"]),
    (267, "Gasconade", 1, "F", ["1152xxx"]),
    (268, "Gentry", 5, "H", []),
    (269, "Greene", 1, "D", ["1108xxx"]),
    (270, "Grundy", 5, "H", ["1176xxx"]),
    (271, "Harrison", 5, "H", ["1177xxx"]),
    (272, "Henry", 5, "A", ["1060xxx"]),
    (273, "Hickory", 1, "D", ["1118xxx"]),
    (274, "Holt", 5, "H", []),
    (275, "Howard", 1, "F", []),
    (276, "Jackson", 5, "A", []),
    (277, "Jasper", 1, "D", []),
    (278, "Johnson", 5, "A", ["1066xxx"]),
    (279, "Knox", 1, "B", ["1084xxx"]),
    (280, "Lafayette", 5, "A", ["1067xxx"]),
    (281, "Lawrence", 1, "D", []),
    (282, "Lewis", 1, "B", ["1085xxx"]),
    (283, "Linn", 1, "B", ["1086xxx"]),
    (284, "Livingston", 5, "H", ["1179xxx"]),
    (285, "Macon", 1, "B", []),
    (286, "Marion", 1, "B", ["1088xxx"]),
    (287, "McDonald", 1, "D", []),
    (288, "Mercer", 5, "H", ["1180xxx"]),
    (289, "Miller", 1, "F", ["1154xxx"]),
    (290, "Moniteau", 1, "F", []),
    (291, "Monroe", 1, "B", []),
    (292, "Montgomery", 1, "F", []),
    (293, "Morgan", 1, "F", ["1154xxx"]),
    (294, "Newton", 1, "D", ["1126xxx"]),
    (295, "Nodaway", 5, "H", ["1181xxx"]),
    (296, "Osage", 1, "F", ["1158xxx"]),
    (297, "Pettis", 5, "A", ["1068xxx"]),
    (298, "Platte", 5, "A", []),
    (299, "Polk", 1, "D", []),
    (300, "Putnam", 1, "B", ["1090xxx"]),
    (301, "Ralls", 1, "B", []),
    (302, "Randolph", 1, "B", ["1092xxx"]),
    (303, "Ray", 5, "A", ["1074xxx"]),
    (304, "Saline", 5, "A", ["1075xxx"]),
    (305, "Scotland", 1, "B", []),
    (306, "Schuyler", 1, "B", ["1093xxx"]),
    (307, "Shelby", 1, "B", ["1095xxx"]),
    (308, "St. Clair", 1, "D", ["1132xxx"]),
    (309, "Stone", 1, "D", []),
    (310, "Sullivan", 1, "B", []),
    (311, "Taney", 1, "D", ["1134xxx"]),
    (312, "Vernon", 1, "D", []),
    (313, "Webster", 1, "D", ["1136xxx"]),
    (314, "Worth", 5, "H", []),
]

# Short forms so "<abbr> <role>?" fits RR's 16-char alpha tag.
ABBR = {
    "Cape Girardeau": "Cape", "New Madrid": "NewMad", "St. Francois": "StFran",
    "Ste. Genevieve": "SteGen", "St. Louis": "StL Co", "St. Louis City": "StL City",
    "St. Charles": "StChas", "St. Clair": "StClair", "Mississippi": "Miss",
    "Pemiscot": "Pemi", "Bollinger": "Boll", "Stoddard": "Stod",
}

# Loose per-county suffix template (tgid % 100): (alpha role, long role, RR tag)
SUFFIX = {
    1: ("Law All", "Law - All", "Law Talk"),
    2: ("Law Trvl", "Law Travel", "Law Talk"),
    3: ("Sher Disp", "Sheriff Dispatch", "Law Dispatch"),
    4: ("Sher Ops", "Sheriff Special Operations", "Law Tac"),
    5: ("Sher C2C", "Sheriff Car-to-Car", "Law Talk"),
    6: ("Law Event", "Law Special Events", "Law Tac"),
    7: ("Law Muni", "Law / Municipal Departments", "Law Dispatch"),
}

STATEWIDE_ALPHA = "Statewide/Reg ?"


def _parse_block(b):
    """'88xxx' -> (88000, 88999); '1xx' -> (100, 199); '6800' -> (6800, 6800)."""
    n = b.count("x")
    head = int(b.rstrip("x"))
    lo = head * 10 ** n
    return lo, lo + 10 ** n - 1


_TG = {}
_RID = []          # (width, lo, hi, county)
for _prefix, _county, _zone, _region, _rids in BLOCKS:
    _TG.setdefault(_prefix, []).append(_county)
    for _b in _rids:
        _lo, _hi = _parse_block(_b)
        _RID.append((_hi - _lo, _lo, _hi, _county))
_RID.sort()


def abbr(county):
    if county in ABBR:
        return ABBR[county]
    return county.replace(".", "").replace(" ", "")[:8]


def tg_counties(tgid):
    tgid = int(tgid)
    if tgid < 4000:
        return []
    return list(_TG.get(tgid // 100, []))


def _alpha(head, role):
    base = f"{head} {role}" if role else f"{head} TG"
    return base[:15].rstrip() + "?"


def infer_tg(tgid):
    tgid = int(tgid)
    if tgid <= 0:
        return None
    counties = tg_counties(tgid)
    if not counties:
        return {"alpha_tag": STATEWIDE_ALPHA, "description": "Statewide/regional (inferred)",
                "category": "Statewide/Regional", "county": None, "tag": "Interop",
                "confidence": 30, "statewide": True}
    county = "/".join(counties)
    head = "/".join(abbr(c) for c in counties)
    role = SUFFIX.get(tgid % 100)
    if len(counties) > 1:
        conf = 25
    else:
        conf = 40 if role else 35
    long_role = role[1] if role else "talkgroup"
    return {"alpha_tag": _alpha(head, role[0] if role else None),
            "description": f"{county} County {long_role} (inferred)",
            "category": f"{county} County", "county": county,
            "tag": role[2] if role else "", "confidence": conf, "statewide": False}


def county_for_rid(rid):
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        return None
    hits = [(w, c) for w, lo, hi, c in _RID if lo <= rid <= hi]
    if not hits:
        return None
    width = hits[0][0]
    names = sorted({c for w, c in hits if w == width})
    return "/".join(names)


def mismatch(tgid, rid_hits, min_hits=5):
    expected = tg_counties(tgid)
    if not expected:
        return None
    tally, known = {}, 0
    for rid, n in rid_hits.items():
        c = county_for_rid(rid)
        if not c:
            continue
        known += n
        tally[c] = tally.get(c, 0) + n
    if known < min_hits:
        return None
    others = {c: n for c, n in tally.items() if not set(c.split("/")) & set(expected)}
    if not others:
        return None
    top, n = max(others.items(), key=lambda kv: kv[1])
    share = n / known
    if share <= 0.5:
        return None
    return {"expected": "/".join(expected), "observed": top, "share": round(share, 3)}
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_moswin_inference -v`
Expected: all PASS. If `test_alpha_never_exceeds_16...` fails, check `_alpha` trims to 15 before appending `?`.

- [ ] **Step 5: Spot-check the table against the live RR page**

Open `https://wiki.radioreference.com/index.php/MOSWIN_Talkgroup_Blocks` (WebFetch) and compare 5 rows: 42xx, 61xx, 67xx, 72xx, 269xx. Fix any differing row in `BLOCKS` and rerun the tests.

- [ ] **Step 6: Commit**

```bash
git add terraform/modules/scanner-compute/moswin_inference.py terraform/modules/scanner-compute/tests/test_moswin_inference.py
git commit -m "scanner-compute: MOSWIN talkgroup/RID inference

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Overrides file + migration

**Files:**
- Create: `tg_overrides.py`
- Test: `tests/test_tg_overrides.py`

**Interfaces:**
- Produces:
  - `TG_FIELDS = ["tgid","alpha_tag","description","category","tag","mode","confidence","notes"]`, `RID_FIELDS = ["rid","label","notes"]`
  - `class OverrideFile(path, fields)`: `.exists() -> bool`, `.load() -> dict[int, dict[str,str]]` (mtime-cached copy), `.upsert(key: int, row: dict) -> dict`, `.delete(key: int) -> bool`, `.write_all(rows: dict[int, dict])`, `.path: str`
  - `validate_tg(fields: dict) -> dict` (cleaned, string values; raises `ValueError`)
  - `migrate_tags_tsv(tsv_path, ov: OverrideFile) -> int | None` (`None` = skipped because the overrides file exists)
  - `ALPHA_MAX = 32`, `RR_ALPHA_MAX = 16`, `MODES = ("", "D", "DE", "A")`

- [ ] **Step 1: Write the failing tests**

```python
"""tg_overrides: CSV store, validation, TSV migration."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tg_overrides as to  # noqa: E402


class OverrideFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "ov.csv")
        self.ov = to.OverrideFile(self.path, to.TG_FIELDS)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_is_empty(self):
        self.assertFalse(self.ov.exists())
        self.assertEqual(self.ov.load(), {})

    def test_sorted_stable_write(self):
        self.ov.upsert(6103, {"alpha_tag": "Perry SO"})
        self.ov.upsert(4229, {"alpha_tag": "Jackson PD", "confidence": "100"})
        text = Path(self.path).read_text()
        self.assertEqual(text.splitlines()[0],
                         "tgid,alpha_tag,description,category,tag,mode,confidence,notes")
        self.assertTrue(text.splitlines()[1].startswith("4229,Jackson PD"))
        self.assertTrue(text.splitlines()[2].startswith("6103,Perry SO"))
        self.assertNotIn("\r", text)

    def test_hand_edit_reload(self):
        self.ov.upsert(4229, {"alpha_tag": "Jackson PD"})
        self.assertEqual(self.ov.load()[4229]["alpha_tag"], "Jackson PD")
        time.sleep(0.01)
        Path(self.path).write_text(
            "tgid,alpha_tag,description,category,tag,mode,confidence,notes\n4229,JPD,,,,,,\n")
        os.utime(self.path, ns=(time.time_ns(), time.time_ns() + 1_000_000))
        self.assertEqual(self.ov.load()[4229]["alpha_tag"], "JPD")

    def test_tolerant_load(self):
        Path(self.path).write_text(
            "﻿tgid,alpha_tag,description,category,tag,mode,confidence,notes,extra\n"
            "\n4229,Jackson PD,,,,,,,x\nabc,Bad,,,,,,\n4237,Sheriff,,,,,\n")
        rows = self.ov.load()
        self.assertEqual(sorted(rows), [4229, 4237])
        self.assertEqual(rows[4237]["notes"], "")

    def test_delete(self):
        self.ov.upsert(1, {"alpha_tag": "x"})
        self.assertTrue(self.ov.delete(1))
        self.assertFalse(self.ov.delete(1))
        self.assertEqual(self.ov.load(), {})

    def test_load_returns_copy(self):
        self.ov.upsert(1, {"alpha_tag": "x"})
        self.ov.load()[1]["alpha_tag"] = "mutated"
        self.assertEqual(self.ov.load()[1]["alpha_tag"], "x")


class ValidateTest(unittest.TestCase):
    def test_clean(self):
        v = to.validate_tg({"alpha_tag": " Jackson PD ", "mode": "de", "confidence": 80,
                            "notes": None, "bogus": 1})
        self.assertEqual(v["alpha_tag"], "Jackson PD")
        self.assertEqual((v["mode"], v["confidence"], v["notes"]), ("DE", "80", ""))
        self.assertNotIn("bogus", v)

    def test_errors(self):
        for bad in ({"alpha_tag": ""}, {"alpha_tag": "x" * 33}, {"alpha_tag": "a", "mode": "Q"},
                    {"alpha_tag": "a", "confidence": "101"}, {"alpha_tag": "a", "confidence": "hi"},
                    {"alpha_tag": "a,\nb"}):
            with self.assertRaises(ValueError, msg=bad):
                to.validate_tg(bad)


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tsv = os.path.join(self.tmp.name, "tags.tsv")
        self.ov = to.OverrideFile(os.path.join(self.tmp.name, "ov.csv"), to.TG_FIELDS)

    def tearDown(self):
        self.tmp.cleanup()

    def test_splits_group(self):
        Path(self.tsv).write_text("# comment\n4229\tJackson PD (Police)\n"
                                  "4237\tSheriff / Law Disp (Police)\n4242\tFire Paging\n")
        self.assertEqual(to.migrate_tags_tsv(self.tsv, self.ov), 3)
        rows = self.ov.load()
        self.assertEqual(rows[4229]["alpha_tag"], "Jackson PD")
        self.assertEqual(rows[4229]["category"], "Police")
        self.assertEqual(rows[4229]["confidence"], "100")
        self.assertEqual(rows[4237]["alpha_tag"], "Sheriff / Law Disp")
        self.assertEqual(rows[4242]["category"], "")

    def test_skips_published_non_user_rows(self):
        Path(self.tsv).write_text("4229\tJackson PD\tuser\n4241\tCape TG?\tinferred\n4203\tX\trr\n")
        self.assertEqual(to.migrate_tags_tsv(self.tsv, self.ov), 1)
        self.assertEqual(list(self.ov.load()), [4229])

    def test_runs_once(self):
        Path(self.tsv).write_text("4229\tJackson PD (Police)\n")
        to.migrate_tags_tsv(self.tsv, self.ov)
        self.assertIsNone(to.migrate_tags_tsv(self.tsv, self.ov))

    def test_missing_tsv_creates_empty_file(self):
        self.assertEqual(to.migrate_tags_tsv(self.tsv, self.ov), 0)
        self.assertTrue(self.ov.exists())


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_tg_overrides -v`
Expected: FAIL — `No module named 'tg_overrides'`

- [ ] **Step 3: Write the implementation**

```python
"""User label overrides as a small, shareable CSV (scanner-compute / .83).
platform-managed — terraform re-apply rewrites it.

The CSV is the source of truth for user labels: sorted by key, fixed column
order, no transient fields, so it can be committed and shared as-is. Edits made
by hand are picked up on the next load() (mtime check). Writes are temp+rename.
"""
import csv
import os
import re
import threading

TG_FIELDS = ["tgid", "alpha_tag", "description", "category", "tag", "mode",
             "confidence", "notes"]
RID_FIELDS = ["rid", "label", "notes"]
ALPHA_MAX = 32          # hard cap; RR's convention is 16 (UI warns above it)
RR_ALPHA_MAX = 16
MODES = ("", "D", "DE", "A")
_TEXT_MAX = {"description": 200, "category": 100, "tag": 50, "notes": 2000, "label": 64}


class OverrideFile:
    def __init__(self, path, fields):
        self.path = str(path)
        self.fields = list(fields)
        self.key = self.fields[0]
        self._lock = threading.Lock()
        self._mtime = None
        self._rows = {}

    def exists(self):
        return os.path.exists(self.path)

    def _load_locked(self):
        try:
            m = os.stat(self.path).st_mtime_ns
        except FileNotFoundError:
            self._mtime, self._rows = None, {}
            return self._rows
        if m != self._mtime:
            self._rows = self._read()
            self._mtime = m
        return self._rows

    def _read(self):
        rows = {}
        with open(self.path, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                k = (r.get(self.key) or "").strip()
                if not k.isdigit():
                    continue
                rows[int(k)] = {f: (r.get(f) or "").strip() for f in self.fields[1:]}
        return rows

    def load(self):
        with self._lock:
            return {k: dict(v) for k, v in self._load_locked().items()}

    def _write_locked(self, rows):
        d = os.path.dirname(self.path) or "."
        os.makedirs(d, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(self.fields)
            for k in sorted(rows):
                w.writerow([k] + [rows[k].get(c, "") for c in self.fields[1:]])
        os.replace(tmp, self.path)
        self._rows = {k: dict(v) for k, v in rows.items()}
        self._mtime = os.stat(self.path).st_mtime_ns

    def write_all(self, rows):
        with self._lock:
            self._write_locked(rows)

    def upsert(self, key, row):
        clean = {c: "" if row.get(c) is None else str(row.get(c)).strip()
                 for c in self.fields[1:]}
        with self._lock:
            rows = {k: dict(v) for k, v in self._load_locked().items()}
            rows[int(key)] = clean
            self._write_locked(rows)
        return dict(clean)

    def delete(self, key):
        with self._lock:
            rows = {k: dict(v) for k, v in self._load_locked().items()}
            if int(key) not in rows:
                return False
            del rows[int(key)]
            self._write_locked(rows)
            return True


def _text(v, name):
    s = "" if v is None else str(v).strip()
    if "\n" in s or "\r" in s:
        raise ValueError(f"{name}: single line only")
    return s[:_TEXT_MAX.get(name, 200)]


def validate_tg(fields):
    alpha = _text(fields.get("alpha_tag"), "alpha_tag")
    if not alpha:
        raise ValueError("alpha_tag required")
    if len(alpha) > ALPHA_MAX:
        raise ValueError(f"alpha_tag max {ALPHA_MAX} chars")
    mode = _text(fields.get("mode"), "mode").upper()
    if mode not in MODES:
        raise ValueError("mode must be D, DE, A or blank")
    conf = _text(fields.get("confidence"), "confidence")
    if conf:
        if not conf.isdigit() or not 0 <= int(conf) <= 100:
            raise ValueError("confidence must be 0-100")
    out = {"alpha_tag": alpha, "mode": mode, "confidence": conf}
    for k in ("description", "category", "tag", "notes"):
        out[k] = _text(fields.get(k), k)
    return out


def validate_rid(fields):
    return {"label": _text(fields.get("label"), "label"),
            "notes": _text(fields.get("notes"), "notes")}


def migrate_tags_tsv(tsv_path, ov):
    """One-time: the hand-entered tags TSV -> user overrides. Skipped (None) once
    the overrides file exists. Rows the resolver itself published with a
    non-'user' source column are ignored."""
    if ov.exists():
        return None
    rows = {}
    try:
        with open(tsv_path, encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2 or not parts[0].strip().isdigit():
                    continue
                if len(parts) >= 3 and parts[2].strip() not in ("", "user"):
                    continue
                name = parts[1].strip()
                m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", name)
                alpha, group = (m[1], m[2]) if m else (name, "")
                rows[int(parts[0])] = {"alpha_tag": alpha[:ALPHA_MAX], "description": "",
                                       "category": group, "tag": "", "mode": "",
                                       "confidence": "100", "notes": "migrated from tags TSV"}
    except OSError:
        pass
    ov.write_all(rows)
    return len(rows)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_tg_overrides -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add terraform/modules/scanner-compute/tg_overrides.py terraform/modules/scanner-compute/tests/test_tg_overrides.py
git commit -m "scanner-compute: talkgroup overrides CSV store + TSV migration

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: Store, resolver, RR shadow, TSV publish

**Files:**
- Create: `tg_store.py`
- Test: `tests/test_tg_store.py`

**Interfaces:**
- Consumes: `moswin_inference.infer_tg/county_for_rid/mismatch` (Task 1); `tg_overrides.OverrideFile, validate_tg, validate_rid` (Task 2); `p25_db.connect` (existing).
- Produces:
  - `SCHEMA: str`, `init(conn)`, `get_meta(conn, k, default=None) -> str|None`, `set_meta(conn, k, v)`
  - `resolve(tgid, ov=None, rr=None, infer=True) -> dict` with keys `tgid, label, alpha_tag, description, category, tag, mode, notes, source, confidence, group`
  - `class TgStore(conn, tg_over, rid_over, infer=True, tags_path=None)`:
    `resolve_all() -> dict[int, dict]`, `resolve(tgid) -> dict`, `save_override(tgid, fields, now) -> dict`,
    `delete_override(tgid) -> bool`, `accept(tgid, src, now) -> dict`, `rr_apply(rows, now) -> dict`,
    `publish_tsv() -> bool`, `after_change()`, `set_rid(rid, fields) -> dict`, `mark_submitted(tgids, now) -> int`,
    `rows(now=None) -> list[dict]`, `detail(tgid) -> dict|None`, `radios() -> list[dict]`
  - `filter_rows(rows, q: dict[str,str], now) -> list[dict]`
  - `RR_COLS = ["rr_alpha_tag","rr_description","rr_category","rr_tag","rr_mode"]`
  - RR row dicts passed to `rr_apply`: `{"tgid": int, "alpha_tag", "description", "category", "tag", "mode"}`

- [ ] **Step 1: Write the failing tests**

```python
"""tg_store: precedence, RR shadow sync, TSV publish, rows/filter."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_db  # noqa: E402
import tg_overrides as to  # noqa: E402
import tg_store as ts  # noqa: E402

NOW = 1_759_400_000.0


def rr(tgid, alpha, **kw):
    d = {"tgid": tgid, "alpha_tag": alpha, "description": "", "category": "", "tag": "",
         "mode": "D"}
    d.update(kw)
    return d


class ResolveTest(unittest.TestCase):
    def test_precedence(self):
        ov = {"alpha_tag": "Mine", "confidence": "", "description": "", "category": "",
              "tag": "", "mode": "", "notes": ""}
        rrrow = {"rr_alpha_tag": "Theirs"}
        self.assertEqual(ts.resolve(4203, ov, rrrow)["source"], "user")
        self.assertEqual(ts.resolve(4203, ov, rrrow)["confidence"], 100)
        self.assertEqual(ts.resolve(4203, None, rrrow)["label"], "Theirs")
        self.assertEqual(ts.resolve(4203, None, rrrow)["confidence"], 90)
        r = ts.resolve(4203, None, {"rr_alpha_tag": None})
        self.assertEqual((r["source"], r["label"]), ("inferred", "Cape Sher Disp?"))
        r = ts.resolve(4203, None, None, infer=False)
        self.assertEqual((r["source"], r["label"], r["confidence"]), ("none", "TG 4203", 0))

    def test_user_confidence_override(self):
        ov = {"alpha_tag": "Mine", "confidence": "55"}
        self.assertEqual(ts.resolve(1, ov)["confidence"], 55)

    def test_group(self):
        self.assertEqual(ts.resolve(1, {"alpha_tag": "JPD", "category": "Police"})["group"], "police")
        self.assertEqual(ts.resolve(1, {"alpha_tag": "x", "tag": "Fire Dispatch"})["group"], "fire")
        self.assertEqual(ts.resolve(1, {"alpha_tag": "x", "tag": "EMS-Tac"})["group"], "ems")
        self.assertEqual(ts.resolve(1, {"alpha_tag": "Thing"})["group"], "other")


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.conn = p25_db.connect(os.path.join(d, "a.db"))
        ts.init(self.conn)
        self.ov = to.OverrideFile(os.path.join(d, "ov.csv"), to.TG_FIELDS)
        self.rov = to.OverrideFile(os.path.join(d, "rid.csv"), to.RID_FIELDS)
        self.tsv = os.path.join(d, "tags.tsv")
        self.st = ts.TgStore(self.conn, self.ov, self.rov, True, self.tsv)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_rr_sync_never_clobbers_user(self):
        self.st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
        c = self.st.rr_apply([rr(4229, "Jackson Police"), rr(4237, "Cape SO Disp")], NOW)
        self.assertEqual((c["added"], c["updated"], c["unchanged"]), (2, 0, 0))
        self.assertEqual(self.st.resolve(4229)["label"], "Jackson PD")
        self.assertEqual(self.ov.load()[4229]["alpha_tag"], "Jackson PD")
        self.assertEqual(self.st.resolve(4237)["source"], "rr")
        det = self.st.detail(4229)
        self.assertEqual(det["rr_alpha_tag"], "Jackson Police")

    def test_rr_counts(self):
        self.st.rr_apply([rr(1, "a"), rr(2, "b")], NOW)
        c = self.st.rr_apply([rr(1, "a"), rr(2, "B"), rr(3, "c")], NOW + 1)
        self.assertEqual((c["added"], c["updated"], c["unchanged"]), (1, 1, 1))

    def test_rr_apply_is_atomic(self):
        with self.assertRaises(Exception):
            self.st.rr_apply([rr(1, "a"), {"tgid": "bad"}], NOW)
        self.assertEqual(self.st.resolve(1)["source"], "inferred")      # statewide guess, not rr
        self.assertIsNone(self.st.detail(1)["rr_alpha_tag"])

    def test_save_sets_dirty_and_mark_submitted(self):
        self.st.save_override(4241, {"alpha_tag": "Cape Fire"}, NOW)
        self.assertEqual(self.st.detail(4241)["dirty"], 1)
        self.assertEqual(self.st.mark_submitted([4241], NOW + 5), 1)
        d = self.st.detail(4241)
        self.assertEqual((d["dirty"], d["submitted_at"]), (0, NOW + 5))

    def test_delete_override_reverts(self):
        self.st.save_override(4241, {"alpha_tag": "Cape Fire"}, NOW)
        self.assertTrue(self.st.delete_override(4241))
        self.assertEqual(self.st.resolve(4241)["source"], "inferred")

    def test_accept(self):
        r = self.st.accept(4203, "inferred", NOW)
        self.assertEqual((r["source"], r["label"], r["confidence"]), ("user", "Cape Sher Disp", 60))
        self.st.rr_apply([rr(6103, "Perry SO")], NOW)
        self.assertEqual(self.st.accept(6103, "rr", NOW)["confidence"], 100)
        with self.assertRaises(ValueError):
            self.st.accept(9999, "rr", NOW)
        with self.assertRaises(ValueError):
            self.st.accept(9999, "magic", NOW)

    def test_publish_tsv(self):
        self.st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
        self.st.rr_apply([rr(4237, "Cape SO Disp")], NOW)
        lines = Path(self.tsv).read_text().splitlines()
        self.assertIn("4229\tJackson PD\tuser", lines)
        self.assertIn("4237\tCape SO Disp\trr", lines)

    def test_publish_through_symlink(self):
        real = os.path.join(self.tmp.name, "real.tsv")
        Path(real).write_text("")
        link = os.path.join(self.tmp.name, "link.tsv")
        os.symlink(real, link)
        st = ts.TgStore(self.conn, self.ov, self.rov, True, link)
        st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)
        self.assertTrue(os.path.islink(link))
        self.assertIn("Jackson PD", Path(real).read_text())

    def test_publish_failure_is_logged_not_raised(self):
        st = ts.TgStore(self.conn, self.ov, self.rov, True, "/nonexistent/dir/tags.tsv")
        st.save_override(4229, {"alpha_tag": "Jackson PD"}, NOW)     # no exception
        self.assertFalse(st.publish_tsv())

    def test_rid_label(self):
        self.st.set_rid(88124, {"label": "Engine 1"})
        self.assertEqual(self.rov.load()[88124]["label"], "Engine 1")
        self.st.set_rid(88124, {"label": "", "notes": ""})
        self.assertEqual(self.rov.load(), {})

    def _activity(self):
        self.conn.execute("INSERT INTO talkgroup_activity(tgid,hits,first_heard,last_heard,total_seconds)"
                          " VALUES(4241,10,?,?,30),(6103,3,?,?,9)", (NOW - 9 * 86400, NOW - 60,
                                                                    NOW - 100, NOW - 50))
        self.conn.execute("INSERT INTO tg_rid_links(tgid,rid,count,last_seen) VALUES"
                          "(4241,88124,6,?),(4241,88094,3,?),(4241,99556,1,?),(4241,4998,1,?)",
                          (NOW,) * 4)

    def test_rows(self):
        self._activity()
        rows = {r["tgid"]: r for r in self.st.rows()}
        r = rows[4241]
        self.assertEqual(r["hits"], 10)
        self.assertEqual([x["rid"] for x in r["top_rids"]], [88124, 88094, 99556])
        self.assertEqual(r["top_rids"][0]["county"], "Cape Girardeau")
        self.assertIsNone(r["mismatch"])
        self.assertEqual(r["inferred"]["alpha_tag"], "Cape TG?")
        self.assertEqual(list(rows)[0], 4241)                 # hits desc

    def test_filter_rows(self):
        self._activity()
        self.st.save_override(6103, {"alpha_tag": "Perry SO", "category": "Perry County",
                                     "tag": "Law Dispatch"}, NOW)
        rows = self.st.rows()
        f = lambda **q: [r["tgid"] for r in ts.filter_rows(rows, q, NOW)]
        self.assertEqual(f(view="unknown"), [4241])
        self.assertEqual(f(source="user"), [6103])
        self.assertEqual(f(dirty="1"), [6103])
        self.assertEqual(f(q="perry"), [6103])
        self.assertEqual(f(q="4241"), [4241])
        self.assertEqual(f(county="cape"), [4241])
        self.assertEqual(f(tag="Law Dispatch"), [6103])
        self.assertEqual(f(days="7"), [4241, 6103])
        self.assertEqual(f(days="0.0001"), [])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_tg_store -v`
Expected: FAIL — `No module named 'tg_store'`

- [ ] **Step 3: Write the implementation**

```python
"""Talkgroup labels: schema, resolver, RR shadow data, tags-TSV publish.
platform-managed — terraform re-apply rewrites it.

Precedence: user override (CSV) > RadioReference (rr_* columns) > MOSWIN
inference > raw "TG n". User labels live ONLY in the overrides CSV; the
talkgroups table holds the RR shadow copy, flags (dirty/submitted) and a
materialized copy of the effective label for ad-hoc SQL inspection.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import moswin_inference  # noqa: E402
import tg_overrides  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS talkgroups(
  tgid INTEGER PRIMARY KEY,
  alpha_tag TEXT, description TEXT, category TEXT, tag TEXT, mode TEXT,
  source TEXT NOT NULL DEFAULT 'none', confidence INTEGER, notes TEXT,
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
CREATE TABLE IF NOT EXISTS tg_meta(k TEXT PRIMARY KEY, v TEXT);
"""

FIELDS = ["alpha_tag", "description", "category", "tag", "mode", "notes"]
RR_COLS = ["rr_alpha_tag", "rr_description", "rr_category", "rr_tag", "rr_mode"]
FLAG_COLS = ["dirty", "submitted_at", "user_modified_at", "rr_synced_at"] + RR_COLS
_GROUPS = (("fire", ("fire",)), ("ems", ("ems", "ambulance", "hospital", "medic")),
           ("police", ("law", "police", "sheriff", " pd", " so ", "patrol")),
           ("interop", ("interop", "hsrt", "multi", "statewide", "mutual")))


def log(msg):
    print(f"tg: {msg}", flush=True)


def init(conn):
    conn.executescript(SCHEMA)


def get_meta(conn, k, default=None):
    r = conn.execute("SELECT v FROM tg_meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def set_meta(conn, k, v):
    conn.execute("INSERT INTO tg_meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (k, str(v)))


def _int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _group(*parts):
    s = " " + " ".join(p for p in parts if p).lower() + " "
    for g, keys in _GROUPS:
        if any(k in s for k in keys):
            return g
    return "other"


def resolve(tgid, ov=None, rr=None, infer=True):
    tgid = int(tgid)
    if ov and ov.get("alpha_tag"):
        r = {f: ov.get(f) or "" for f in FIELDS}
        r.update(source="user", confidence=_int(ov.get("confidence"), 100))
    elif rr and rr.get("rr_alpha_tag"):
        r = {f: rr.get("rr_" + f) or "" for f in FIELDS if f != "notes"}
        r.update(notes="", source="rr", confidence=90)
    else:
        inf = moswin_inference.infer_tg(tgid) if infer else None
        if inf:
            r = {"alpha_tag": inf["alpha_tag"], "description": inf["description"],
                 "category": inf["category"], "tag": inf["tag"], "mode": "", "notes": "",
                 "source": "inferred", "confidence": inf["confidence"]}
        else:
            r = {f: "" for f in FIELDS}
            r.update(alpha_tag=f"TG {tgid}", source="none", confidence=0)
    r["tgid"] = tgid
    r["label"] = r["alpha_tag"] or f"TG {tgid}"
    r["group"] = _group(r["tag"], r["category"], r["label"])
    return r


class TgStore:
    def __init__(self, conn, tg_over, rid_over, infer=True, tags_path=None):
        self.conn, self.tg_over, self.rid_over = conn, tg_over, rid_over
        self.infer = infer
        self.tags_path = str(tags_path) if tags_path else None

    # ---- reads ----
    def _flags(self):
        cols = ", ".join(["tgid"] + FLAG_COLS)
        return {r["tgid"]: dict(r) for r in self.conn.execute(f"SELECT {cols} FROM talkgroups")}

    def _active_ids(self):
        return {r[0] for r in self.conn.execute("SELECT tgid FROM talkgroup_activity")}

    def resolve_all(self):
        ov, flags = self.tg_over.load(), self._flags()
        ids = set(ov) | set(flags) | self._active_ids()
        return {t: resolve(t, ov.get(t), flags.get(t), self.infer) for t in ids}

    def resolve(self, tgid):
        tgid = int(tgid)
        return resolve(tgid, self.tg_over.load().get(tgid), self._flags().get(tgid), self.infer)

    # ---- writes ----
    def _touch(self, tgid, **cols):
        self.conn.execute("INSERT OR IGNORE INTO talkgroups(tgid) VALUES(?)", (int(tgid),))
        if cols:
            sets = ", ".join(f"{k}=?" for k in cols)
            self.conn.execute(f"UPDATE talkgroups SET {sets} WHERE tgid=?",
                              (*cols.values(), int(tgid)))

    def save_override(self, tgid, fields, now):
        clean = tg_overrides.validate_tg(fields)
        self.tg_over.upsert(int(tgid), clean)
        self._touch(tgid, dirty=1, user_modified_at=now)
        self.after_change()
        return self.resolve(tgid)

    def delete_override(self, tgid):
        ok = self.tg_over.delete(int(tgid))
        if ok:
            self._touch(tgid, dirty=0)
            self.after_change()
        return ok

    def accept(self, tgid, src, now):
        tgid = int(tgid)
        if src == "rr":
            f = self._flags().get(tgid) or {}
            if not f.get("rr_alpha_tag"):
                raise ValueError("RadioReference has no entry for this talkgroup")
            fields = {k: f.get("rr_" + k) or "" for k in FIELDS if k != "notes"}
            fields.update(confidence="100", notes="accepted from RadioReference")
        elif src == "inferred":
            inf = moswin_inference.infer_tg(tgid)
            if not inf:
                raise ValueError("no inference for this talkgroup")
            fields = {"alpha_tag": inf["alpha_tag"].rstrip("?").rstrip(),
                      "description": inf["description"].replace(" (inferred)", ""),
                      "category": inf["category"], "tag": inf["tag"], "mode": "",
                      "confidence": "60", "notes": "accepted MOSWIN inference"}
        else:
            raise ValueError("from must be 'rr' or 'inferred'")
        return self.save_override(tgid, fields, now)

    def rr_apply(self, rows, now):
        """RR rows -> rr_* shadow only. One transaction; user overrides untouched."""
        counts = {"added": 0, "updated": 0, "unchanged": 0}
        cols = ", ".join(RR_COLS)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for row in rows:
                tgid = int(row["tgid"])
                new = tuple((row.get(k[3:]) or "").strip() or None for k in RR_COLS)
                cur = self.conn.execute(f"SELECT {cols} FROM talkgroups WHERE tgid=?",
                                        (tgid,)).fetchone()
                if cur is None or cur[0] is None:
                    counts["added"] += 1
                elif tuple(cur) != new:
                    counts["updated"] += 1
                else:
                    counts["unchanged"] += 1
                self._touch(tgid, **dict(zip(RR_COLS, new)), rr_synced_at=now)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        self.after_change()
        return counts

    def mark_submitted(self, tgids, now):
        n = 0
        for t in tgids:
            n += self.conn.execute("UPDATE talkgroups SET dirty=0, submitted_at=? WHERE tgid=?",
                                   (now, int(t))).rowcount
        return n

    def set_rid(self, rid, fields):
        clean = tg_overrides.validate_rid(fields)
        if clean["label"] or clean["notes"]:
            self.rid_over.upsert(int(rid), clean)
        else:
            self.rid_over.delete(int(rid))
        self.conn.execute("UPDATE radio_ids SET label=? WHERE rid=?",
                          (clean["label"] or None, int(rid)))
        return clean

    def materialize(self):
        for t, r in self.resolve_all().items():
            self._touch(t, alpha_tag=r["alpha_tag"], description=r["description"],
                        category=r["category"], tag=r["tag"], mode=r["mode"],
                        source=r["source"], confidence=r["confidence"], notes=r["notes"])

    def publish_tsv(self):
        """tgid<TAB>label<TAB>source for every non-'none' TG, temp+rename on the
        REAL path (the configured path may be a symlink)."""
        if not self.tags_path:
            return False
        real = os.path.realpath(self.tags_path)
        tmp = real + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("# generated by p25-archive (tg_store.publish_tsv) - edit labels at"
                        " ems.rg2.io/archive/talkgroups, not here\n")
                for t, r in sorted(self.resolve_all().items()):
                    if r["source"] != "none":
                        f.write(f"{t}\t{r['label']}\t{r['source']}\n")
            os.replace(tmp, real)
            return True
        except OSError as e:
            log(f"tags TSV publish failed ({real}): {e}")
            return False

    def after_change(self):
        self.materialize()
        self.publish_tsv()

    # ---- views ----
    def _links(self):
        out = {}
        for r in self.conn.execute("SELECT tgid, rid, count FROM tg_rid_links"
                                   " ORDER BY count DESC, rid"):
            out.setdefault(r[0], []).append((r[1], r[2]))
        return out

    def rows(self, now=None):
        res, flags = self.resolve_all(), self._flags()
        act = {r["tgid"]: dict(r) for r in self.conn.execute("SELECT * FROM talkgroup_activity")}
        links, rid_ov = self._links(), self.rid_over.load()
        out = []
        for t, r in res.items():
            a, lk, fl = act.get(t, {}), links.get(t, []), flags.get(t, {})
            row = dict(r)
            row.update({k: fl.get(k) for k in FLAG_COLS})
            row["dirty"] = fl.get("dirty") or 0
            row.update(hits=a.get("hits", 0), first_heard=a.get("first_heard"),
                       last_heard=a.get("last_heard"), total_seconds=a.get("total_seconds", 0),
                       encrypted_count=a.get("encrypted_count", 0))
            row["top_rids"] = [{"rid": rid, "count": n,
                                "label": rid_ov.get(rid, {}).get("label", ""),
                                "county": moswin_inference.county_for_rid(rid)}
                               for rid, n in lk[:3]]
            row["rid_count"] = len(lk)
            row["inferred"] = moswin_inference.infer_tg(t)
            row["mismatch"] = moswin_inference.mismatch(t, dict(lk))
            out.append(row)
        out.sort(key=lambda r: (-r["hits"], r["tgid"]))
        return out

    def detail(self, tgid):
        tgid = int(tgid)
        row = next((r for r in self.rows() if r["tgid"] == tgid), None)
        if row is None:
            r = self.resolve(tgid)
            row = dict(r, **{k: None for k in FLAG_COLS}, dirty=0, hits=0, first_heard=None,
                         last_heard=None, total_seconds=0, encrypted_count=0, top_rids=[],
                         rid_count=0, inferred=moswin_inference.infer_tg(tgid), mismatch=None)
        rid_ov = self.rid_over.load()
        row["rids"] = [{"rid": rid, "count": n, "label": rid_ov.get(rid, {}).get("label", ""),
                        "county": moswin_inference.county_for_rid(rid)}
                       for rid, n in self._links().get(tgid, [])[:50]]
        row["clips"] = [dict(c) for c in self.conn.execute(
            "SELECT id, start_ts, duration, radio, transcript FROM calls WHERE tgid=?"
            " ORDER BY start_ts DESC LIMIT 5", (tgid,))]
        return row

    def radios(self):
        rid_ov, res = self.rid_over.load(), self.resolve_all()
        tgs = {}
        for r in self.conn.execute("SELECT rid, tgid, count FROM tg_rid_links ORDER BY count DESC"):
            tgs.setdefault(r[0], []).append({"tgid": r[1], "count": r[2],
                                             "label": res.get(r[1], {}).get("label")})
        out = []
        for r in self.conn.execute("SELECT * FROM radio_ids ORDER BY hit_count DESC, rid"):
            d = dict(r)
            ov = rid_ov.get(d["rid"], {})
            d["label"] = ov.get("label", "")
            d["notes"] = ov.get("notes", "")
            d["talkgroups"] = tgs.get(d["rid"], [])
            out.append(d)
        return out


def filter_rows(rows, q, now):
    q = {k: (v or "").strip() for k, v in q.items()}
    view, text = q.get("view", "all"), q.get("q", "").lower()
    try:
        days = float(q["days"]) if q.get("days") else None
    except ValueError:
        days = None
    out = []
    for r in rows:
        if view == "unknown" and r["source"] == "user":
            continue
        if q.get("source") and r["source"] != q["source"]:
            continue
        if q.get("category") and q["category"].lower() not in (r["category"] or "").lower():
            continue
        if q.get("tag") and r["tag"] != q["tag"]:
            continue
        if q.get("county"):
            inf = r.get("inferred") or {}
            hay = " ".join([inf.get("county") or "", r["category"] or ""]).lower()
            if q["county"].lower() not in hay:
                continue
        if q.get("dirty") == "1" and not r["dirty"]:
            continue
        if days is not None and (not r["last_heard"] or r["last_heard"] < now - days * 86400):
            continue
        if text:
            hay = " ".join(str(x) for x in (r["tgid"], r["label"], r["description"],
                                            r["notes"], r["category"])).lower()
            if text not in hay:
                continue
        out.append(r)
    return out
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_tg_store -v`
Expected: all PASS. `test_rr_apply_is_atomic`: `int("bad")` raises `ValueError` inside the transaction → ROLLBACK, so row 1's `rr_alpha_tag` stays `None`.

- [ ] **Step 5: Commit**

```bash
git add terraform/modules/scanner-compute/tg_store.py terraform/modules/scanner-compute/tests/test_tg_store.py
git commit -m "scanner-compute: talkgroup store + layered resolver + tags TSV publish

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: Activity aggregator

**Files:**
- Create: `tg_activity.py`
- Test: `tests/test_tg_activity.py`

**Interfaces:**
- Consumes: `tg_store.init/get_meta/set_meta` (Task 3), `moswin_inference.county_for_rid` (Task 1), `p25_db.insert_call` (existing).
- Produces:
  - `aggregate(conn, batch=5000) -> {"calls": int, "new_tgids": list[int]}` (call repeatedly until `calls == 0` for full backfill)
  - `ingest_encrypted(conn, path) -> int` — counts events with `"encrypted": true` and numeric `"t"` from scanner-api's `call-events.jsonl`

- [ ] **Step 1: Write the failing tests**

```python
"""tg_activity: calls -> counters, idempotent + prune-safe; encrypted events."""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_db  # noqa: E402
import tg_activity as ta  # noqa: E402
import tg_overrides as to  # noqa: E402
import tg_store as ts  # noqa: E402

NOW = 1_759_400_000.0


class AggTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "a.db")
        self.conn = p25_db.connect(self.db)
        ts.init(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def add(self, start, tgid, radio, dur=2.0):
        return p25_db.insert_call(self.conn, start, start + dur, dur, tgid, f"TG {tgid}",
                                  radio, f"/x/{start}.mp3")

    def act(self, tgid):
        return dict(self.conn.execute("SELECT * FROM talkgroup_activity WHERE tgid=?",
                                      (tgid,)).fetchone())

    def test_counts(self):
        self.add(NOW, 4241, "88124"); self.add(NOW + 10, 4241, "88124", 3.0)
        self.add(NOW + 20, 4241, None); self.add(NOW + 30, None, "88094")
        r = ta.aggregate(self.conn)
        self.assertEqual((r["calls"], r["new_tgids"]), (4, [4241]))
        a = self.act(4241)
        self.assertEqual((a["hits"], a["first_heard"], a["last_heard"], a["total_seconds"]),
                         (3, NOW, NOW + 20, 7.0))
        rid = dict(self.conn.execute("SELECT * FROM radio_ids WHERE rid=88124").fetchone())
        self.assertEqual((rid["hit_count"], rid["inferred_agency"]), (2, "Cape Girardeau"))
        self.assertEqual(self.conn.execute("SELECT hit_count FROM radio_ids WHERE rid=88094")
                         .fetchone()[0], 1)
        link = self.conn.execute("SELECT count FROM tg_rid_links WHERE tgid=4241 AND rid=88124")
        self.assertEqual(link.fetchone()[0], 2)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM tg_rid_links WHERE rid=88094").fetchone())

    def test_idempotent(self):
        self.add(NOW, 4241, "88124")
        ta.aggregate(self.conn)
        self.assertEqual(ta.aggregate(self.conn)["calls"], 0)
        self.assertEqual(self.act(4241)["hits"], 1)

    def test_post_prune_no_double_count(self):
        a = self.add(NOW, 4241, "88124")
        ta.aggregate(self.conn)
        self.conn.execute("DELETE FROM calls WHERE id=?", (a,))
        self.add(NOW + 100, 4241, "88124")
        r = ta.aggregate(self.conn)
        self.assertEqual((r["calls"], r["new_tgids"]), (1, []))
        self.assertEqual(self.act(4241)["hits"], 2)

    def test_batches_backfill(self):
        for i in range(7):
            self.add(NOW + i, 4241, "88124")
        self.assertEqual(ta.aggregate(self.conn, batch=3)["calls"], 3)
        self.assertEqual(ta.aggregate(self.conn, batch=3)["calls"], 3)
        self.assertEqual(ta.aggregate(self.conn, batch=3)["calls"], 1)
        self.assertEqual(self.act(4241)["hits"], 7)

    def test_bad_radio_ignored(self):
        self.add(NOW, 4241, "garbage")
        ta.aggregate(self.conn)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM radio_ids").fetchone())

    def test_aggregate_concurrent_with_save(self):
        for i in range(200):
            self.add(NOW + i, 4000 + i % 50, str(88000 + i))
        d = self.tmp.name
        other = p25_db.connect(self.db, init=False)
        st = ts.TgStore(other, to.OverrideFile(os.path.join(d, "o.csv"), to.TG_FIELDS),
                        to.OverrideFile(os.path.join(d, "r.csv"), to.RID_FIELDS), True,
                        os.path.join(d, "t.tsv"))
        errs = []

        def saver():
            try:
                for i in range(20):
                    st.save_override(4000 + i, {"alpha_tag": f"T{i}"}, NOW)
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        th = threading.Thread(target=saver)
        th.start()
        while ta.aggregate(self.conn, batch=10)["calls"]:
            pass
        th.join()
        other.close()
        self.assertEqual(errs, [])
        self.assertEqual(sum(r[0] for r in self.conn.execute(
            "SELECT hits FROM talkgroup_activity")), 200)


class EncryptedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = p25_db.connect(os.path.join(self.tmp.name, "a.db"))
        ts.init(self.conn)
        self.ev = os.path.join(self.tmp.name, "ev.jsonl")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def write(self, *evs, mode="a"):
        with open(self.ev, mode) as f:
            for e in evs:
                f.write((e if isinstance(e, str) else json.dumps(e)) + "\n")

    def enc(self, tgid):
        r = self.conn.execute("SELECT encrypted_count, hits FROM talkgroup_activity WHERE tgid=?",
                              (tgid,)).fetchone()
        return tuple(r) if r else None

    def test_counts_only_encrypted_with_epoch(self):
        self.write({"tgid": "4210", "t": NOW, "encrypted": True},
                   {"tgid": "4210", "t": NOW, "encrypted": False},
                   {"tgid": "4210", "encrypted": True}, "not json",
                   {"tgid": "4210", "t": NOW + 5, "encrypted": 1})
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 2)
        self.assertEqual(self.enc(4210), (2, 0))

    def test_offset_watermark(self):
        self.write({"tgid": "4210", "t": NOW, "encrypted": True})
        ta.ingest_encrypted(self.conn, self.ev)
        self.write({"tgid": "4210", "t": NOW + 1, "encrypted": True})
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 1)
        self.assertEqual(self.enc(4210), (2, 0))

    def test_rewrite_restarts(self):
        self.write({"tgid": "4210", "t": NOW, "encrypted": True},
                   {"tgid": "4210", "t": NOW + 1, "encrypted": True})
        ta.ingest_encrypted(self.conn, self.ev)
        os.unlink(self.ev)
        self.write({"tgid": "4211", "t": NOW + 2, "encrypted": True}, mode="w")
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 1)
        self.assertEqual(self.enc(4211), (1, 0))

    def test_partial_last_line_waits(self):
        with open(self.ev, "w") as f:
            f.write(json.dumps({"tgid": "4210", "t": NOW, "encrypted": True}))  # no newline
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 0)
        with open(self.ev, "a") as f:
            f.write("\n")
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 1)

    def test_missing_file(self):
        self.assertEqual(ta.ingest_encrypted(self.conn, self.ev), 0)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_tg_activity -v`
Expected: FAIL — `No module named 'tg_activity'`

- [ ] **Step 3: Write the implementation**

```python
"""Talkgroup / radio-ID activity counters, aggregated from archive.db calls.
platform-managed — terraform re-apply rewrites it.

Walks calls forward from a watermark (tg_meta.agg_last_call_id) so counters
outlive the 7-day clip prune and never double-count; the recorder is never
involved. Encrypted calls produce no audio (so no calls row): they're counted
from scanner-api's call-events.jsonl ("encrypted": true, epoch "t").
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import moswin_inference  # noqa: E402
import tg_store  # noqa: E402

_ACT = ("INSERT INTO talkgroup_activity(tgid,hits,first_heard,last_heard,total_seconds)"
        " VALUES(?,1,?,?,?) ON CONFLICT(tgid) DO UPDATE SET hits=hits+1,"
        " first_heard=MIN(COALESCE(first_heard,excluded.first_heard),excluded.first_heard),"
        " last_heard=MAX(COALESCE(last_heard,0),excluded.last_heard),"
        " total_seconds=total_seconds+excluded.total_seconds")
_RID = ("INSERT INTO radio_ids(rid,first_heard,last_heard,hit_count,inferred_agency)"
        " VALUES(?,?,?,1,?) ON CONFLICT(rid) DO UPDATE SET hit_count=hit_count+1,"
        " first_heard=MIN(COALESCE(first_heard,excluded.first_heard),excluded.first_heard),"
        " last_heard=MAX(COALESCE(last_heard,0),excluded.last_heard),"
        " inferred_agency=excluded.inferred_agency")
_LINK = ("INSERT INTO tg_rid_links(tgid,rid,count,last_seen) VALUES(?,?,1,?)"
         " ON CONFLICT(tgid,rid) DO UPDATE SET count=count+1,"
         " last_seen=MAX(COALESCE(last_seen,0),excluded.last_seen)")
_ENC = ("INSERT INTO talkgroup_activity(tgid,hits,first_heard,last_heard,encrypted_count)"
        " VALUES(?,0,?,?,1) ON CONFLICT(tgid) DO UPDATE SET encrypted_count=encrypted_count+1,"
        " last_heard=MAX(COALESCE(last_heard,0),excluded.last_heard)")


def _rid(v):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def aggregate(conn, batch=5000):
    last = int(tg_store.get_meta(conn, "agg_last_call_id", "0"))
    rows = conn.execute("SELECT id, start_ts, end_ts, duration, tgid, radio FROM calls"
                        " WHERE id>? ORDER BY id LIMIT ?", (last, batch)).fetchall()
    if not rows:
        return {"calls": 0, "new_tgids": []}
    new = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for r in rows:
            t = r["tgid"]
            if t is not None:
                t = int(t)
                if conn.execute("SELECT 1 FROM talkgroup_activity WHERE tgid=?",
                                (t,)).fetchone() is None and t not in new:
                    new.append(t)
                conn.execute(_ACT, (t, r["start_ts"], r["start_ts"], r["duration"] or 0))
            rid = _rid(r["radio"])
            if rid:
                conn.execute(_RID, (rid, r["start_ts"], r["start_ts"],
                                    moswin_inference.county_for_rid(rid)))
                if t is not None:
                    conn.execute(_LINK, (t, rid, r["start_ts"]))
        tg_store.set_meta(conn, "agg_last_call_id", rows[-1]["id"])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"calls": len(rows), "new_tgids": new}


def ingest_encrypted(conn, path):
    try:
        st = os.stat(path)
    except OSError:
        return 0
    ino = str(st.st_ino)
    off = int(tg_store.get_meta(conn, "enc_offset", "0"))
    if tg_store.get_meta(conn, "enc_inode") != ino or off > st.st_size:
        off = 0
    with open(path, "rb") as f:
        f.seek(off)
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return 0
    n = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for line in data[:end].splitlines():
            try:
                ev = json.loads(line)
                tgid, t = int(ev["tgid"]), float(ev["t"])
            except (ValueError, KeyError, TypeError):
                continue
            if not ev.get("encrypted"):
                continue
            conn.execute(_ENC, (tgid, t, t))
            n += 1
        tg_store.set_meta(conn, "enc_offset", off + end + 1)
        tg_store.set_meta(conn, "enc_inode", ino)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return n
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_tg_activity -v`
Expected: all PASS. If `test_aggregate_concurrent_with_save` hits `database is locked`, confirm both connections came from `p25_db.connect` (busy_timeout 10 s) and that `TgStore._touch` runs in autocommit (no open transaction held across the CSV write).

Note on `test_rewrite_restarts`: `os.unlink` + recreate gives a new inode on ext4/tmpfs; if a filesystem reuses the inode, the `off > st.st_size` guard still restarts because the new file is shorter.

- [ ] **Step 5: Commit**

```bash
git add terraform/modules/scanner-compute/tg_activity.py terraform/modules/scanner-compute/tests/test_tg_activity.py
git commit -m "scanner-compute: talkgroup/RID activity aggregator (prune-safe watermark)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: RadioReference import (CSV + SOAP client)

**Files:**
- Create: `rr_import.py`
- Test: `tests/test_rr_import.py`

**Interfaces:**
- Consumes: `tg_store.get_meta/set_meta` (Task 3).
- Produces:
  - `parse_csv(text: str) -> (rows: list[dict], skipped: list[{"line": int, "error": str}])`; row = `{"tgid", "alpha_tag", "description", "category", "tag", "mode"}`
  - `load_creds(path) -> dict | None` (`None` unless `RR_USER`, `RR_PASS`, `RR_APP_KEY` all set)
  - `class RRError(Exception)`
  - `class RRClient(user, password, app_key, url=SOAP_URL, opener=urllib.request.urlopen)`: `call(method, params: list[tuple[str,str]]) -> xml.etree.ElementTree.Element`, `find_moswin_sid(zipcode) -> int`, `talkgroups(sid) -> list[dict]`
  - `fetch_moswin(client, conn, zipcode="63701", sid_override=None) -> list[dict]`

**Caveat:** the SOAP envelope and response element names follow RR's documented Web Service v2 (`getZipcodeInfo`, `getCountyInfo`, `getTrsTalkgroupCats`, `getTrsTalkgroups`, `getTag`; `authInfo{username,password,appKey,version,style}`). They are tested against hand-built fixtures, not a live call. The first live sync (Task 13 Step 6) is the real verification; if RR's names differ, adjust `_find`/`talkgroups` there.

- [ ] **Step 1: Write the failing tests**

```python
"""rr_import: CSV formats + SOAP envelope/parse against fixtures (no network)."""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_db  # noqa: E402
import rr_import as rr  # noqa: E402
import tg_store as ts  # noqa: E402

RR_HDR = "Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category\n"


class CsvTest(unittest.TestCase):
    def test_rr_header(self):
        rows, sk = rr.parse_csv(RR_HDR + "4203,106b,Cape SO Disp,D,Sheriff Dispatch,Law Dispatch,"
                                         "Cape Girardeau County\n")
        self.assertEqual(sk, [])
        self.assertEqual(rows, [{"tgid": 4203, "alpha_tag": "Cape SO Disp", "mode": "D",
                                 "description": "Sheriff Dispatch", "tag": "Law Dispatch",
                                 "category": "Cape Girardeau County"}])

    def test_trunk_recorder_no_header(self):
        rows, sk = rr.parse_csv("4229,1085,Jackson PD,D,Jackson Police,Law Dispatch,Cape\n")
        self.assertEqual((rows[0]["tgid"], rows[0]["category"]), (4229, "Cape"))

    def test_quoted_commas_and_bom(self):
        rows, sk = rr.parse_csv("﻿" + RR_HDR +
                                '4203,106b,Cape SO,D,"Sheriff, Dispatch",Law Dispatch,"Cape, MO"\r\n')
        self.assertEqual((rows[0]["description"], rows[0]["category"]),
                         ("Sheriff, Dispatch", "Cape, MO"))

    def test_header_reordered_and_extra_columns(self):
        rows, _ = rr.parse_csv("Alpha Tag,Decimal,Priority,Mode\nCape SO,4203,3,DE\n")
        self.assertEqual((rows[0]["tgid"], rows[0]["alpha_tag"], rows[0]["mode"]),
                         (4203, "Cape SO", "DE"))

    def test_bad_rows_skipped_with_line_numbers(self):
        rows, sk = rr.parse_csv(RR_HDR + "abc,1,x,D,,,\n4203,106b,,D,,,\n\n4229,1085,JPD,D,,,\n")
        self.assertEqual([r["tgid"] for r in rows], [4229])
        self.assertEqual([s["line"] for s in sk], [2, 3])

    def test_mode_normalized(self):
        rows, _ = rr.parse_csv(RR_HDR + "1,1,a,de,,,\n2,2,b,T,,,\n")
        self.assertEqual([r["mode"] for r in rows], ["DE", ""])

    def test_empty(self):
        self.assertEqual(rr.parse_csv(""), ([], []))


class CredsTest(unittest.TestCase):
    def test_load(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write('# c\nRR_USER="bob"\nRR_PASS=p@ss=1\n#RR_APP_KEY=\n')
        try:
            self.assertIsNone(rr.load_creds(f.name))
            with open(f.name, "a") as g:
                g.write("RR_APP_KEY='k-1'\n")
            self.assertEqual(rr.load_creds(f.name),
                             {"RR_USER": "bob", "RR_PASS": "p@ss=1", "RR_APP_KEY": "k-1"})
        finally:
            os.unlink(f.name)
        self.assertIsNone(rr.load_creds("/nonexistent"))


def env(body):
    return ('<?xml version="1.0"?><SOAP-ENV:Envelope xmlns:SOAP-ENV='
            '"http://schemas.xmlsoap.org/soap/envelope/" xmlns:ns1="http://api.radioreference.com/soap2">'
            f'<SOAP-ENV:Body>{body}</SOAP-ENV:Body></SOAP-ENV:Envelope>').encode()


FIXTURES = {
    "getZipcodeInfo": env("<ns1:getZipcodeInfoResponse><return><zipCode>63701</zipCode>"
                          "<ctid>1499</ctid><stid>29</stid></return></ns1:getZipcodeInfoResponse>"),
    "getCountyInfo": env("<ns1:getCountyInfoResponse><return><trsList>"
                         "<item><sid>111</sid><sName>Cape Girardeau City</sName></item>"
                         "<item><sid>6385</sid><sName>Missouri Statewide Interoperability Network"
                         " (MOSWIN)</sName></item></trsList></return></ns1:getCountyInfoResponse>"),
    "getTrsTalkgroupCats": env("<ns1:r><return><item><tgCid>9</tgCid><tgCname>Cape Girardeau County"
                               "</tgCname></item></return></ns1:r>"),
    "getTrsTalkgroups": env("<ns1:r><return><item><tgDec>4203</tgDec><tgAlpha>Cape SO Disp</tgAlpha>"
                            "<tgDescr>Sheriff Dispatch</tgDescr><tgMode>D</tgMode><tgCid>9</tgCid>"
                            "<tags><item><tagId>2</tagId></item></tags></item>"
                            "<item><tgDec>4210</tgDec><tgAlpha>Cape EMS</tgAlpha><tgDescr/>"
                            "<tgMode>E</tgMode><tgCid>9</tgCid><tags/></item></return></ns1:r>"),
    "getTag": env("<ns1:r><return><item><tagId>2</tagId><tagDescr>Law Dispatch</tagDescr></item>"
                  "</return></ns1:r>"),
}


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class SoapTest(unittest.TestCase):
    def setUp(self):
        self.sent = []

        def opener(req, timeout=None):
            body = req.data.decode()
            self.sent.append(body)
            method = next(m for m in FIXTURES if f"<ns:{m}>" in body)
            return FakeResp(FIXTURES[method])
        self.client = rr.RRClient("u<&>", "p", "KEY", opener=opener)

    def test_envelope_escapes_creds(self):
        self.client.call("getTag", [("id", "0")])
        self.assertIn("<username>u&lt;&amp;&gt;</username>", self.sent[0])
        self.assertIn("<appKey>KEY</appKey>", self.sent[0])

    def test_find_sid(self):
        self.assertEqual(self.client.find_moswin_sid("63701"), 6385)

    def test_talkgroups(self):
        rows = self.client.talkgroups(6385)
        self.assertEqual(rows[0], {"tgid": 4203, "alpha_tag": "Cape SO Disp", "mode": "D",
                                   "description": "Sheriff Dispatch", "tag": "Law Dispatch",
                                   "category": "Cape Girardeau County"})
        self.assertEqual((rows[1]["mode"], rows[1]["tag"]), ("DE", ""))

    def test_fault(self):
        fault = env("<SOAP-ENV:Fault><faultcode>x</faultcode><faultstring>Invalid appKey"
                    "</faultstring></SOAP-ENV:Fault>")
        c = rr.RRClient("u", "p", "k", opener=lambda req, timeout=None: FakeResp(fault))
        with self.assertRaisesRegex(rr.RRError, "Invalid appKey"):
            c.call("getTag", [])

    def test_fetch_caches_sid(self):
        tmp = tempfile.TemporaryDirectory()
        conn = p25_db.connect(os.path.join(tmp.name, "a.db"))
        ts.init(conn)
        rr.fetch_moswin(self.client, conn)
        self.assertEqual(ts.get_meta(conn, "rr_sid"), "6385")
        n = len(self.sent)
        rr.fetch_moswin(self.client, conn)
        self.assertFalse(any("getZipcodeInfo" in s for s in self.sent[n:]))
        conn.close()
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_rr_import -v`
Expected: FAIL — `No module named 'rr_import'`

- [ ] **Step 3: Write the implementation**

```python
"""RadioReference talkgroup import: CSV (RR export / trunk-recorder) + SOAP.
platform-managed — terraform re-apply rewrites it.

The SOAP client needs an RR Premium account AND an RR-issued app key, read
from RR_ENV (/etc/scanner-compute/rr.env: RR_USER, RR_PASS, RR_APP_KEY). No
key -> disabled; CSV import still works. Respect RR terms: one sync per
RR_SYNC_DAYS, results cached in archive.db, no polling.
"""
import csv
import io
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_store  # noqa: E402

SOAP_URL = "https://api.radioreference.com/soap2/index.php"
SOAP_NS = "http://api.radioreference.com/soap2"
COLUMNS = ["tgid", "hex", "alpha_tag", "mode", "description", "tag", "category"]
_HEADER_MAP = {"decimal": "tgid", "dec": "tgid", "tgid": "tgid", "talkgroup": "tgid",
               "hex": "hex", "alpha tag": "alpha_tag", "alpha": "alpha_tag",
               "alphatag": "alpha_tag", "mode": "mode", "description": "description",
               "tag": "tag", "category": "category"}
_MODES = {"D": "D", "DE": "DE", "E": "DE", "A": "A", "AE": "A", "TE": "DE"}
MOSWIN_RE = re.compile(r"MOSWIN|Statewide Interoperab", re.I)


def _norm_mode(m):
    return _MODES.get((m or "").strip().upper(), "")


def parse_csv(text):
    text = (text or "").lstrip("﻿")
    rows, skipped = [], []
    reader = csv.reader(io.StringIO(text))
    cols, line = None, 0
    for rec in reader:
        line += 1
        if not rec or not any(c.strip() for c in rec):
            continue
        if cols is None:
            mapped = [_HEADER_MAP.get(c.strip().lower()) for c in rec]
            if "tgid" in mapped and not rec[0].strip().isdigit():
                cols = mapped
                continue
            cols = COLUMNS
        d = {k: rec[i].strip() for i, k in enumerate(cols) if k and i < len(rec)}
        if not d.get("tgid", "").isdigit():
            skipped.append({"line": line, "error": "Decimal is not a number"})
            continue
        if not d.get("alpha_tag"):
            skipped.append({"line": line, "error": "Alpha Tag empty"})
            continue
        rows.append({"tgid": int(d["tgid"]), "alpha_tag": d["alpha_tag"][:32],
                     "mode": _norm_mode(d.get("mode")),
                     "description": d.get("description", "")[:200],
                     "tag": d.get("tag", "")[:50], "category": d.get("category", "")[:100]})
    return rows, skipped


def load_creds(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        return None
    if all(out.get(k) for k in ("RR_USER", "RR_PASS", "RR_APP_KEY")):
        return {k: out[k] for k in ("RR_USER", "RR_PASS", "RR_APP_KEY")}
    return None


class RRError(Exception):
    pass


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _find(el, name):
    return [e for e in el.iter() if _local(e.tag) == name]


def _text(el, name):
    hit = next((c for c in el if _local(c.tag) == name), None)
    return (hit.text or "").strip() if hit is not None else ""


class RRClient:
    def __init__(self, user, password, app_key, url=SOAP_URL, opener=urllib.request.urlopen):
        self.user, self.password, self.app_key = user, password, app_key
        self.url, self.opener = url, opener

    def call(self, method, params):
        args = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in params)
        auth = (f"<authInfo><username>{escape(self.user)}</username>"
                f"<password>{escape(self.password)}</password>"
                f"<appKey>{escape(self.app_key)}</appKey>"
                "<version>latest</version><style>rpc</style></authInfo>")
        body = ('<?xml version="1.0" encoding="UTF-8"?>'
                '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"'
                f' xmlns:ns="{SOAP_NS}"><soapenv:Body><ns:{method}>{args}{auth}</ns:{method}>'
                '</soapenv:Body></soapenv:Envelope>')
        req = urllib.request.Request(self.url, data=body.encode("utf-8"), headers={
            "Content-Type": "text/xml; charset=utf-8", "SOAPAction": f"{SOAP_NS}#{method}",
            "User-Agent": "p25-archive/1.0 (homelab scanner)"})
        try:
            with self.opener(req, timeout=60) as resp:
                root = ET.fromstring(resp.read())
        except ET.ParseError as e:
            raise RRError(f"{method}: bad XML ({e})") from e
        except OSError as e:
            raise RRError(f"{method}: {e}") from e
        fault = _find(root, "Fault")
        if fault:
            raise RRError(f"{method}: {_text(fault[0], 'faultstring') or 'SOAP fault'}")
        return root

    def find_moswin_sid(self, zipcode):
        z = self.call("getZipcodeInfo", [("zipcode", zipcode)])
        ctid = next((e.text for e in _find(z, "ctid") if e.text), None)
        if not ctid:
            raise RRError(f"getZipcodeInfo: no county for {zipcode}")
        c = self.call("getCountyInfo", [("ctid", ctid)])
        for item in _find(c, "item"):
            name, sid = _text(item, "sName"), _text(item, "sid")
            if sid.isdigit() and MOSWIN_RE.search(name):
                return int(sid)
        raise RRError("MOSWIN not in this county's trunked-system list; set RR_SID")

    def talkgroups(self, sid):
        cats = {}
        for item in _find(self.call("getTrsTalkgroupCats", [("sid", sid)]), "item"):
            cats[_text(item, "tgCid")] = _text(item, "tgCname")
        tgs = self.call("getTrsTalkgroups", [("sid", sid), ("tgCid", 0), ("tgTag", 0),
                                             ("tgDec", 0)])
        tag_names = {}
        for item in _find(self.call("getTag", [("id", 0)]), "item"):
            tag_names[_text(item, "tagId")] = _text(item, "tagDescr")
        rows = []
        for item in _find(tgs, "item"):
            dec = _text(item, "tgDec")
            if not dec.isdigit():
                continue
            tag_ids = [e.text.strip() for e in _find(item, "tagId") if e.text]
            rows.append({"tgid": int(dec), "alpha_tag": _text(item, "tgAlpha")[:32],
                         "mode": _norm_mode(_text(item, "tgMode")),
                         "description": _text(item, "tgDescr")[:200],
                         "tag": tag_names.get(tag_ids[0], "") if tag_ids else "",
                         "category": cats.get(_text(item, "tgCid"), "")[:100]})
        return rows


def client_from_env(path):
    c = load_creds(path)
    return RRClient(c["RR_USER"], c["RR_PASS"], c["RR_APP_KEY"]) if c else None


def fetch_moswin(client, conn, zipcode="63701", sid_override=None):
    sid = sid_override or tg_store.get_meta(conn, "rr_sid")
    if not sid:
        sid = client.find_moswin_sid(zipcode)
        tg_store.set_meta(conn, "rr_sid", sid)
    return client.talkgroups(int(sid))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_rr_import -v`
Expected: all PASS (blank rows are skipped silently; line 2 = bad Decimal, line 3 = empty Alpha Tag).

- [ ] **Step 5: Commit**

```bash
git add terraform/modules/scanner-compute/rr_import.py terraform/modules/scanner-compute/tests/test_rr_import.py
git commit -m "scanner-compute: RadioReference CSV import + SOAP client (key-gated)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: Exports + git push

**Files:**
- Create: `tg_export.py`, `tg_git.py`
- Test: `tests/test_tg_export.py`

**Interfaces:**
- Consumes: `TgStore.rows()/radios()` row shapes (Task 3); `rr_import.parse_csv` (Task 5) for round-trip.
- Produces:
  - `select_tgids(rows, set_: str) -> list[int]` (`set_` ∈ `all|dirty|diff`; raises `ValueError`)
  - `export_talkgroups(rows, set_) -> str` (CSV text)
  - `export_rids(radios) -> str`
  - `tg_git.commit_push(repo_dir, url, key, branch, files: list[tuple[str, str]], message) -> (bool, str)` — `files` = `(src_path, repo_relative_path)`

- [ ] **Step 1: Write the failing tests**

```python
"""tg_export: CSV shapes, sets, round trip; tg_git against a local bare repo."""
import csv
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rr_import  # noqa: E402
import tg_export as te  # noqa: E402
import tg_git  # noqa: E402

NOW = 1_759_400_000.0


def row(tgid, source, label, dirty=0, rr_alpha=None, **kw):
    r = {"tgid": tgid, "source": source, "label": label, "alpha_tag": label, "mode": "D",
         "description": "", "tag": "", "category": "", "notes": "", "dirty": dirty,
         "rr_alpha_tag": rr_alpha, "rr_description": None, "rr_category": None,
         "rr_tag": None, "rr_mode": "D" if rr_alpha else None, "hits": 5,
         "first_heard": NOW - 86400, "last_heard": NOW, "top_rids": [{"rid": 88124}],
         "rid_count": 1}
    r.update(kw)
    return r


ROWS = [row(4229, "user", "Jackson PD", dirty=1, rr_alpha="Jackson Police"),
        row(4237, "user", "Cape SO", rr_alpha="Cape SO"),
        row(4241, "user", "Cape Fire", dirty=1),
        row(4203, "rr", "Cape SO Disp", rr_alpha="Cape SO Disp"),
        row(6103, "inferred", "Perry TG?")]


class ExportTest(unittest.TestCase):
    def test_sets(self):
        self.assertEqual(te.select_tgids(ROWS, "all"), [4203, 4229, 4237, 4241])
        self.assertEqual(te.select_tgids(ROWS, "dirty"), [4229, 4241])
        self.assertEqual(te.select_tgids(ROWS, "diff"), [4229, 4241])
        with self.assertRaises(ValueError):
            te.select_tgids(ROWS, "nope")

    def test_talkgroup_csv_shape_and_round_trip(self):
        text = te.export_talkgroups(ROWS, "all")
        lines = text.splitlines()
        self.assertEqual(lines[0], "Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category")
        self.assertEqual(lines[1].split(",")[:3], ["4203", "106b", "Cape SO Disp"])
        rows, skipped = rr_import.parse_csv(text)
        self.assertEqual((len(rows), skipped), (4, []))
        self.assertEqual({r["tgid"]: r["alpha_tag"] for r in rows}[4229], "Jackson PD")

    def test_diff_has_evidence(self):
        rows = list(csv.DictReader(io.StringIO(te.export_talkgroups(ROWS, "diff"))))
        self.assertEqual([r["Decimal"] for r in rows], ["4229", "4241"])
        self.assertEqual(rows[0]["RR Alpha Tag"], "Jackson Police")
        self.assertEqual(rows[1]["RR Alpha Tag"], "")
        self.assertEqual((rows[0]["Hits"], rows[0]["RIDs Observed"]), ("5", "88124"))
        self.assertTrue(rows[0]["Last Heard"].endswith(("CDT", "CST")))

    def test_rids(self):
        text = te.export_rids([{"rid": 88124, "label": "Eng 1", "inferred_agency": "Cape Girardeau",
                                "notes": "", "first_heard": NOW, "last_heard": NOW}])
        self.assertEqual(text.splitlines()[0], "RID,Label,Agency,Notes,First Heard,Last Heard")
        self.assertTrue(text.splitlines()[1].startswith("88124,Eng 1,Cape Girardeau,,2025-"))


@unittest.skipUnless(subprocess.run(["git", "--version"], capture_output=True).returncode == 0,
                     "git missing")
class GitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.remote = os.path.join(d, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.remote], check=True)
        seed = os.path.join(d, "seed")
        subprocess.run(["git", "clone", "-q", self.remote, seed], check=True)
        Path(seed, "README").write_text("x\n")
        for c in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s"],
                  ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", "-C", seed, *c], check=True)
        self.src = os.path.join(d, "ov.csv")
        Path(self.src).write_text("tgid,alpha_tag\n4229,Jackson PD\n")
        self.repo = os.path.join(d, "work")

    def tearDown(self):
        self.tmp.cleanup()

    def push(self):
        return tg_git.commit_push(self.repo, self.remote, None, "talkgroup-overrides",
                                  [(self.src, "terraform/registry/talkgroup_overrides.csv")],
                                  "test commit")

    def test_commit_push_and_noop(self):
        ok, msg = self.push()
        self.assertTrue(ok, msg)
        out = subprocess.run(["git", "-C", self.remote, "show",
                              "talkgroup-overrides:terraform/registry/talkgroup_overrides.csv"],
                             capture_output=True, text=True)
        self.assertIn("Jackson PD", out.stdout)
        ok, msg = self.push()
        self.assertTrue(ok)
        self.assertIn("nothing to commit", msg)

    def test_second_change_fast_forwards(self):
        self.push()
        Path(self.src).write_text("tgid,alpha_tag\n4229,JPD\n")
        ok, msg = self.push()
        self.assertTrue(ok, msg)

    def test_missing_key_reports(self):
        ok, msg = tg_git.commit_push(self.repo, self.remote, "/nonexistent/key", "b",
                                     [(self.src, "x.csv")], "m")
        self.assertFalse(ok)
        self.assertIn("deploy key", msg)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_tg_export -v`
Expected: FAIL — `No module named 'tg_export'`

- [ ] **Step 3: Write `tg_export.py`**

```python
"""RadioReference-submission CSV exports (talkgroups, diff-vs-RR, radio IDs).
platform-managed — terraform re-apply rewrites it."""
import csv
import io
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Chicago")
TG_HEADER = ["Decimal", "Hex", "Alpha Tag", "Mode", "Description", "Tag", "Category"]
DIFF_EXTRA = ["RR Alpha Tag", "RR Description", "Notes", "Hits", "First Heard", "Last Heard",
              "RIDs Observed"]
RID_HEADER = ["RID", "Label", "Agency", "Notes", "First Heard", "Last Heard"]
_CMP = ("alpha_tag", "description", "category", "tag", "mode")


def _ts(t):
    if not t:
        return ""
    return datetime.fromtimestamp(float(t), TZ).strftime("%Y-%m-%d %H:%M %Z")


def _differs(r):
    if r["source"] != "user":
        return False
    if not r.get("rr_alpha_tag"):
        return True
    return any((r.get(k) or "") != (r.get("rr_" + k) or "") for k in _CMP)


def select_tgids(rows, set_):
    if set_ == "all":
        sel = [r for r in rows if r["source"] in ("user", "rr")]
    elif set_ == "dirty":
        sel = [r for r in rows if r["source"] == "user" and r.get("dirty")]
    elif set_ == "diff":
        sel = [r for r in rows if _differs(r)]
    else:
        raise ValueError("set must be all, dirty or diff")
    return sorted(r["tgid"] for r in sel)


def _base(r):
    return [r["tgid"], format(int(r["tgid"]), "x"), r["alpha_tag"], r.get("mode") or "",
            r.get("description") or "", r.get("tag") or "", r.get("category") or ""]


def export_talkgroups(rows, set_):
    ids = set(select_tgids(rows, set_))
    by = {r["tgid"]: r for r in rows}
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(TG_HEADER + (DIFF_EXTRA if set_ == "diff" else []))
    for t in sorted(ids):
        r = by[t]
        out = _base(r)
        if set_ == "diff":
            rids = ";".join(str(x["rid"]) for x in (r.get("top_rids") or [])[:10])
            out += [r.get("rr_alpha_tag") or "", r.get("rr_description") or "",
                    r.get("notes") or "", r.get("hits", 0), _ts(r.get("first_heard")),
                    _ts(r.get("last_heard")), rids]
        w.writerow(out)
    return buf.getvalue()


def export_rids(radios):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(RID_HEADER)
    for r in sorted(radios, key=lambda x: x["rid"]):
        w.writerow([r["rid"], r.get("label") or "", r.get("inferred_agency") or "",
                    r.get("notes") or "", _ts(r.get("first_heard")), _ts(r.get("last_heard"))])
    return buf.getvalue()
```

Note: `diff` export rows need up to 10 RIDs, but `TgStore.rows()` returns `top_rids` (3). In Task 8 the HTTP export passes `store.rows()` after replacing each row's `top_rids` with `store.detail(t)["rids"][:10]` for the diff set — see Task 8's `_export_rows`.

- [ ] **Step 4: Write `tg_git.py`**

```python
"""Commit the overrides CSVs to a dedicated branch (never main) via a deploy key.
platform-managed — terraform re-apply rewrites it. Pattern: rf-inventory's
/api/commit. The checkout lives under /var/lib/p25-archive/git (scanner-owned)."""
import os
import shutil
import subprocess

AUTHOR_NAME = "p25-archive"
AUTHOR_EMAIL = "p25-archive@scanner-compute.srvr"


def _env(key):
    env = dict(os.environ)
    if key:
        env["GIT_SSH_COMMAND"] = (f"ssh -i {key} -o IdentitiesOnly=yes"
                                  " -o StrictHostKeyChecking=accept-new")
    return env


def _git(repo, key, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          env=_env(key), timeout=60)


def commit_push(repo_dir, url, key, branch, files, message):
    if key and not os.path.exists(key):
        return False, f"no deploy key at {key} - generate it on .83 and add it to GitHub"
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        os.makedirs(repo_dir, exist_ok=True)
        for args in (("init", "-q"), ("remote", "add", "origin", url)):
            r = _git(repo_dir, key, *args)
            if r.returncode != 0:
                return False, f"git {args[0]} failed: {r.stderr.strip()}"
    r = _git(repo_dir, key, "fetch", "-q", "--depth", "1", "origin", branch)
    if r.returncode == 0:
        _git(repo_dir, key, "checkout", "-q", "-B", branch, "FETCH_HEAD")
    else:
        r = _git(repo_dir, key, "fetch", "-q", "--depth", "1", "origin", "main")
        if r.returncode != 0:
            return False, f"git fetch failed: {r.stderr.strip()}"
        _git(repo_dir, key, "checkout", "-q", "-B", branch, "FETCH_HEAD")
    rel = []
    for src, dst in files:
        target = os.path.join(repo_dir, dst)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(src, target)
        rel.append(dst)
    _git(repo_dir, key, "add", *rel)
    if not _git(repo_dir, key, "status", "--porcelain", *rel).stdout.strip():
        return True, "nothing to commit (already up to date)"
    c = _git(repo_dir, key, "-c", f"user.name={AUTHOR_NAME}", "-c", f"user.email={AUTHOR_EMAIL}",
             "commit", "-q", "-m", message, *rel)
    if c.returncode != 0:
        return False, f"git commit failed: {c.stderr.strip()}"
    p = _git(repo_dir, key, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    if p.returncode != 0:
        return False, f"committed, push failed: {p.stderr.strip()}"
    return True, f"committed + pushed to {branch}"
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_tg_export -v`
Expected: all PASS.

- [ ] **Step 6: Commit**

```bash
git add terraform/modules/scanner-compute/tg_export.py terraform/modules/scanner-compute/tg_git.py terraform/modules/scanner-compute/tests/test_tg_export.py
git commit -m "scanner-compute: RR-submission CSV exports + overrides git push

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: Wire into p25-archive (Cfg, bootstrap, loop, labels on calls)

**Files:**
- Modify: `p25_archive.py` (imports/constants near line 35-60; `Cfg` at ~349; `do_GET` `talkgroups` + `calls` branches at ~470-484; `make_server` ~570; `main` ~612)
- Test: `tests/test_p25_archive_http.py` (extend), `tests/test_p25_archive_core.py` (extend)

**Interfaces:**
- Consumes: `tg_store.TgStore/init`, `tg_overrides.OverrideFile/migrate_tags_tsv`, `tg_activity.aggregate/ingest_encrypted`, `rr_import.client_from_env/fetch_moswin` (Tasks 2-5).
- Produces:
  - `Cfg(base, db_path, history, tags, html, tg_overrides=None, rid_overrides=None, infer=True, events=None, rr_env=None, tg_html=None, tg_js=None, git=None)` with attributes `tg_over: OverrideFile`, `rid_over: OverrideFile`, `infer: bool`, `events: Path|None`, `rr_env: str`, `tg_html: Path`, `tg_js: Path`, `git: dict` (`repo`, `url`, `key`, `branch`)
  - `Cfg.store(conn) -> TgStore`
  - `tg_bootstrap(cfg) -> None` (schema, migration, TSV publish)
  - `tg_tick(cfg, conn, state: dict, now) -> None` (one loop iteration; `state` holds `mismatch` memory)
  - `/api/archive/calls` rows gain `label`, `label_source`; `/api/archive/talkgroups` values become `{"name","label","source","confidence","category","group"}`

- [ ] **Step 1: Write the failing tests** (append to `tests/test_p25_archive_http.py` class `HttpTest`)

```python
    def test_calls_carry_resolved_labels(self):
        code, _, body = self.get(f"/api/archive/calls?from={NOW - 3600}&to={NOW}")
        calls = {c["tgid"]: c for c in json.loads(body)["calls"]}
        self.assertEqual(calls[4237]["label"], "Sheriff / Law Disp")
        self.assertEqual(calls[4237]["label_source"], "user")
        self.assertEqual(calls[4237]["talkgroup"], "Sheriff / Law Disp (Police)")   # stored, untouched

    def test_talkgroups_shape(self):
        code, _, body = self.get("/api/archive/talkgroups")
        t = json.loads(body)["4237"]
        self.assertEqual((t["label"], t["source"], t["category"], t["group"]),
                         ("Sheriff / Law Disp", "user", "police", "police"))
        self.assertEqual(t["name"], t["label"])

    def test_bootstrap_migrated_and_published(self):
        self.assertTrue(self.cfg.tg_over.exists())
        self.assertIn("4237\tSheriff / Law Disp\tuser", self.cfg.tags.read_text())
```

And append to `tests/test_p25_archive_core.py`:

```python
class TgTickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "tags.tsv").write_text("")
        self.cfg = pa.Cfg(base, str(base / "a.db"), base / "h.jsonl", base / "tags.tsv",
                          base / "p.html", events=base / "ev.jsonl")
        pa.tg_bootstrap(self.cfg)
        self.conn = p25_db.connect(self.cfg.db_path, init=False)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_first_heard_publishes_and_logs(self):
        p25_db.insert_call(self.conn, 100.0, 102.0, 2.0, 4241, "TG 4241", "88124", "/x.mp3")
        with patch.object(pa, "log") as lg:
            pa.tg_tick(self.cfg, self.conn, {}, 200.0)
        self.assertIn("4241\tCape TG?\tinferred", self.cfg.tags.read_text())
        self.assertTrue(any("first heard 4241" in c.args[0] for c in lg.call_args_list))

    def test_mismatch_logged_once(self):
        for i in range(6):
            p25_db.insert_call(self.conn, 100.0 + i, 101.0 + i, 1.0, 4241, "TG", "99556", "/x")
        state = {}
        with patch.object(pa, "log") as lg:
            pa.tg_tick(self.cfg, self.conn, state, 200.0)
            pa.tg_tick(self.cfg, self.conn, state, 230.0)
        msgs = [c.args[0] for c in lg.call_args_list if "mismatch" in c.args[0]]
        self.assertEqual(len(msgs), 1)
        self.assertIn("Scott", msgs[0])

    def test_rr_sync_skipped_without_key(self):
        with patch.object(pa.rr_import, "fetch_moswin") as f:
            pa.tg_tick(self.cfg, self.conn, {}, 200.0)
        f.assert_not_called()
```

(`test_p25_archive_core.py` already imports `pa`, `p25_db`, `tempfile`, `Path`; add `from unittest.mock import patch` at the top if absent.)

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_p25_archive_http tests.test_p25_archive_core -v`
Expected: FAIL — `KeyError: 'label'` / `AttributeError: module 'p25_archive' has no attribute 'tg_bootstrap'`.

- [ ] **Step 3: Implement**

Add to the imports block after `import p25_db  # noqa: E402`:

```python
import rr_import  # noqa: E402
import tg_activity  # noqa: E402
import tg_overrides  # noqa: E402
import tg_store  # noqa: E402
```

Add constants after `HTML_PATH = ...`:

```python
TG_HTML_PATH = Path(os.environ.get("P25ARCH_TG_HTML", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "p25_talkgroups.html")))
TG_JS_PATH = Path(os.environ.get("P25ARCH_TG_JS", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "tg_edit.js")))
TG_OVERRIDES = os.environ.get("TG_OVERRIDES")            # default: <base>/talkgroup_overrides.csv
RID_OVERRIDES = os.environ.get("RID_OVERRIDES")          # default: <base>/rid_overrides.csv
INFER_ENABLED = os.environ.get("INFER_ENABLED", "true").lower() not in ("0", "false", "no")
RR_ENV = os.environ.get("RR_ENV", "/etc/scanner-compute/rr.env")
RR_SYNC_DAYS = float(os.environ.get("RR_SYNC_DAYS", "7"))
RR_ZIP = os.environ.get("RR_ZIP", "63701")
RR_SID = os.environ.get("RR_SID") or None
EVENTS_PATH = os.environ.get("EVENTS_PATH", "/var/lib/scanner-compute/call-events.jsonl")
TG_GIT = {"repo": os.environ.get("TG_GIT_REPO", "/var/lib/p25-archive/git"),
          "url": os.environ.get("TG_GIT_URL", "git@github.com:robertegardner/platform.git"),
          "key": os.environ.get("TG_GIT_KEY", "/etc/scanner-compute/p25-deploy_key"),
          "branch": os.environ.get("TG_GIT_BRANCH", "talkgroup-overrides")}
```

Replace `class Cfg` with:

```python
class Cfg:
    def __init__(self, base, db_path, history, tags, html, tg_overrides_path=None,
                 rid_overrides_path=None, infer=True, events=None, rr_env=None, tg_html=None,
                 tg_js=None, git=None):
        self.base, self.db_path = Path(base), str(db_path)
        self.history, self.tags, self.html = Path(history), Path(tags), Path(html)
        self.tg_over = tg_overrides.OverrideFile(
            tg_overrides_path or self.base / "talkgroup_overrides.csv", tg_overrides.TG_FIELDS)
        self.rid_over = tg_overrides.OverrideFile(
            rid_overrides_path or self.base / "rid_overrides.csv", tg_overrides.RID_FIELDS)
        self.infer = infer
        self.events = Path(events) if events else None
        self.rr_env = rr_env or str(self.base / "rr.env")
        self.tg_html = Path(tg_html) if tg_html else self.html.with_name("p25_talkgroups.html")
        self.tg_js = Path(tg_js) if tg_js else self.html.with_name("tg_edit.js")
        self.git = git or {"repo": str(self.base / "git"), "url": "", "key": None,
                           "branch": "talkgroup-overrides"}

    def store(self, conn):
        return tg_store.TgStore(conn, self.tg_over, self.rid_over, self.infer, self.tags)
```

Add after `load_talkgroups` (keep `load_talkgroups` — `test_p25_archive_core.TalkgroupTest` still uses it):

```python
def tg_bootstrap(cfg):
    conn = p25_db.connect(cfg.db_path)
    try:
        tg_store.init(conn)
        n = tg_overrides.migrate_tags_tsv(cfg.tags, cfg.tg_over)
        if n is not None:
            log(f"tg: migrated {n} hand label(s) from {cfg.tags} -> {cfg.tg_over.path}")
        cfg.store(conn).after_change()
    finally:
        conn.close()


def tg_tick(cfg, conn, state, now):
    store = cfg.store(conn)
    changed = False
    while True:
        r = tg_activity.aggregate(conn)
        for t in r["new_tgids"]:
            log(f"tg: first heard {t} ({store.resolve(t)['label']})")
            changed = True
        if not r["calls"]:
            break
    if cfg.events:
        tg_activity.ingest_encrypted(conn, cfg.events)
    seen = state.setdefault("mismatch", {})
    for row in store.rows():
        m = row["mismatch"]
        key = (m["observed"] if m else None)
        if seen.get(row["tgid"]) != key:
            if m:
                log(f"tg: mismatch {row['tgid']} prefix={m['expected']} RIDs mostly"
                    f" {m['observed']} ({m['share']:.0%})")
            seen[row["tgid"]] = key
    last = float(tg_store.get_meta(conn, "rr_last_sync_ts", "0"))
    if now - last >= RR_SYNC_DAYS * 86400:
        client = rr_import.client_from_env(cfg.rr_env)
        if client:
            try:
                rows = rr_import.fetch_moswin(client, conn, RR_ZIP, RR_SID)
                c = store.rr_apply(rows, now)
                tg_store.set_meta(conn, "rr_last_sync", json.dumps(dict(c, ts=now, via="api")))
                log(f"tg: RR sync added={c['added']} updated={c['updated']}"
                    f" unchanged={c['unchanged']}")
                changed = False                  # rr_apply already published
            except rr_import.RRError as e:
                tg_store.set_meta(conn, "rr_last_error", json.dumps({"ts": now, "error": str(e)}))
                log(f"tg: RR sync failed: {e}")
            tg_store.set_meta(conn, "rr_last_sync_ts", now)
    if changed:
        store.after_change()


def tg_loop(cfg, stop, period=30):
    conn, state = None, {}
    while not stop.is_set():
        try:
            if conn is None:
                conn = p25_db.connect(cfg.db_path, init=False)
            tg_tick(cfg, conn, state, time.time())
        except Exception as e:  # noqa: BLE001
            log(f"tg loop: {e}")
        stop.wait(period)
```

In `do_GET`, replace the `calls` and `talkgroups` branches:

```python
                if r == "calls":
                    t0, t1 = _range(q, now)
                    tg = [int(x) for x in q.get("tg", [""])[0].split(",")
                          if re.fullmatch(r"\d+", x.strip(), re.ASCII)]
                    calls = p25_db.calls_between(conn, t0, t1, tg or None)
                    res = cfg.store(conn).resolve_all()
                    for c in calls:
                        lr = res.get(c["tgid"]) if c["tgid"] is not None else None
                        c["label"] = lr["label"] if lr else c["talkgroup"]
                        c["label_source"] = lr["source"] if lr else None
                    return self._json(200, {"from": t0, "to": t1, "calls": calls})
```

```python
                if r == "talkgroups":
                    res = cfg.store(conn).resolve_all()
                    return self._json(200, {str(t): {"name": v["label"], "label": v["label"],
                                                     "source": v["source"],
                                                     "confidence": v["confidence"],
                                                     "category": v["group"], "group": v["group"]}
                                            for t, v in res.items()})
```

In `make_server`, after `p25_db.connect(cfg.db_path).close()` add `tg_bootstrap(cfg)`.

In `main()`, build `Cfg` with the env-driven paths and start the loop:

```python
    cfg = Cfg(BASE, p25_db.DB_PATH, R2_HISTORY, TGID_TAGS, HTML_PATH,
              tg_overrides_path=TG_OVERRIDES, rid_overrides_path=RID_OVERRIDES,
              infer=INFER_ENABLED, events=EVENTS_PATH, rr_env=RR_ENV, tg_html=TG_HTML_PATH,
              tg_js=TG_JS_PATH, git=TG_GIT)
```

and after the prune thread:

```python
    threading.Thread(target=tg_loop, args=(cfg, stop), daemon=True, name="talkgroups").start()
```

- [ ] **Step 4: Run the whole module suite**

Run: `python3 -m unittest discover -s tests -v 2>&1 | tail -20`
Expected: all PASS (existing archive tests included — `test_coverage_and_talkgroups` still sees `category == "police"`).

- [ ] **Step 5: Commit**

```bash
git add terraform/modules/scanner-compute/p25_archive.py terraform/modules/scanner-compute/tests/test_p25_archive_http.py terraform/modules/scanner-compute/tests/test_p25_archive_core.py
git commit -m "scanner-compute: p25-archive resolves labels, aggregates activity, RR schedule

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 8: Talkgroup HTTP routes

**Files:**
- Create: `tg_http.py`
- Modify: `p25_archive.py` (`do_GET` page routing + dispatch; `do_POST`; `do_DELETE`)
- Test: `tests/test_tg_http.py`

**Interfaces:**
- Consumes: `Cfg.store(conn)`, `cfg.tg_over/rid_over/rr_env/git/tg_html/tg_js` (Task 7); `tg_store.filter_rows/get_meta/set_meta`; `rr_import.parse_csv/client_from_env/fetch_moswin/RRError`; `tg_export.*`; `tg_git.commit_push`.
- Produces: `handle_get(h, cfg, r, q, conn, now) -> bool`, `handle_post(h, cfg, path) -> bool`, `handle_delete(h, cfg, path) -> bool`, `MAX_BODY = 1 << 20`. Each returns `False` when the path isn't a talkgroup route. Routes exactly as the spec's HTTP API table.

- [ ] **Step 1: Write the failing tests**

```python
"""Talkgroup/radio HTTP routes on p25-archive."""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402
import tg_activity  # noqa: E402

NOW = 1_759_400_000.0
RR_HDR = "Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category\n"


class TgHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        for name, body in (("page.html", "<html></html>"), ("p25_talkgroups.html", "<html>tg</html>"),
                           ("tg_edit.js", "window.TgEdit={}"), ("tags.tsv", "")):
            (base / name).write_text(body)
        self.cfg = pa.Cfg(base, str(base / "a.db"), base / "h.jsonl", base / "tags.tsv",
                          base / "page.html")
        conn = p25_db.connect(self.cfg.db_path)
        (base / "c.mp3").write_bytes(b"\xff" * 10)
        for i in range(6):
            p25_db.insert_call(conn, NOW - 100 + i, NOW - 99 + i, 1.0, 4241, "TG 4241",
                               "88124", str(base / "c.mp3"))
        conn.close()
        self.srv = pa.make_server(self.cfg, "127.0.0.1", 0)
        c = p25_db.connect(self.cfg.db_path, init=False)
        tg_activity.aggregate(c)
        c.close()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=None, ctype="application/json"):
        data = body if isinstance(body, bytes) else (
            json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(self.url + path, data=data, method=method,
                                   headers={"Content-Type": ctype} if data is not None else {})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def j(self, *a, **k):
        code, h, body = self.req(*a, **k)
        return code, json.loads(body)

    def test_pages(self):
        code, h, body = self.req("GET", "/archive/talkgroups")
        self.assertEqual((code, body), (200, b"<html>tg</html>"))
        code, h, body = self.req("GET", "/archive/tg_edit.js")
        self.assertEqual(code, 200)
        self.assertIn("javascript", h["Content-Type"])

    def test_list_unknown_and_detail(self):
        code, d = self.j("GET", "/api/archive/talkgroups/list?view=unknown")
        self.assertEqual(code, 200)
        row = d["rows"][0]
        self.assertEqual((row["tgid"], row["hits"], row["source"]), (4241, 6, "inferred"))
        self.assertIn("rr", d)
        code, d = self.j("GET", "/api/archive/talkgroups/4241")
        self.assertEqual((code, len(d["clips"]), d["rids"][0]["rid"]), (200, 5, 88124))

    def test_save_accept_revert(self):
        code, d = self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "Cape Fire Disp",
                                                                 "tag": "Fire Dispatch"})
        self.assertEqual((code, d["source"], d["label"]), (200, "user", "Cape Fire Disp"))
        self.assertIn("4241\tCape Fire Disp\tuser", self.cfg.tags.read_text())
        code, d = self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": ""})
        self.assertEqual(code, 400)
        code, d = self.j("DELETE", "/api/archive/talkgroups/4241/override")
        self.assertEqual((code, d["source"]), (200, "inferred"))
        code, d = self.j("POST", "/api/archive/talkgroups/4241/accept", {"from": "inferred"})
        self.assertEqual((code, d["label"]), (200, "Cape TG"))
        code, d = self.j("POST", "/api/archive/talkgroups/4241/accept", {"from": "rr"})
        self.assertEqual(code, 400)

    def test_import_csv_and_export(self):
        code, d = self.j("POST", "/api/archive/talkgroups/import",
                         (RR_HDR + "4241,1091,Cape Fire,D,,Fire Dispatch,Cape\nbad,,,,,,\n").encode(),
                         ctype="text/csv")
        self.assertEqual((code, d["added"], len(d["skipped"])), (200, 1, 1))
        code, h, body = self.req("GET", "/api/archive/talkgroups/export.csv?set=all")
        self.assertEqual(code, 200)
        self.assertIn('attachment; filename="moswin-talkgroups-all.csv"', h["Content-Disposition"])
        self.assertIn(b"4241,1091,Cape Fire", body)
        code, h, body = self.req("GET", "/api/archive/talkgroups/export.csv?set=bogus")
        self.assertEqual(code, 400)

    def test_diff_export_and_mark_submitted(self):
        self.j("POST", "/api/archive/talkgroups/4241", {"alpha_tag": "Cape Fire"})
        code, h, body = self.req("GET", "/api/archive/talkgroups/export.csv?set=diff")
        self.assertIn(b"RIDs Observed", body)
        self.assertIn(b"88124", body)
        code, d = self.j("POST", "/api/archive/talkgroups/mark-submitted", {"set": "dirty"})
        self.assertEqual((code, d["marked"]), (200, 1))
        code, d = self.j("GET", "/api/archive/talkgroups/list?dirty=1")
        self.assertEqual(d["rows"], [])

    def test_radios(self):
        code, d = self.j("POST", "/api/archive/radios/88124", {"label": "Engine 1"})
        self.assertEqual(code, 200)
        code, d = self.j("GET", "/api/archive/radios")
        self.assertEqual((d["radios"][0]["rid"], d["radios"][0]["label"]), (88124, "Engine 1"))
        code, h, body = self.req("GET", "/api/archive/radios/export.csv")
        self.assertIn(b"88124,Engine 1,Cape Girardeau", body)

    def test_rr_sync_without_key_is_409(self):
        code, d = self.j("POST", "/api/archive/talkgroups/rr-sync", {})
        self.assertEqual(code, 409)

    def test_rr_sync_with_key(self):
        rows = [{"tgid": 4241, "alpha_tag": "Cape Fire", "description": "", "category": "",
                 "tag": "", "mode": "D"}]
        with patch.object(pa.tg_http.rr_import, "client_from_env", return_value=object()), \
             patch.object(pa.tg_http.rr_import, "fetch_moswin", return_value=rows):
            code, d = self.j("POST", "/api/archive/talkgroups/rr-sync", {})
        self.assertEqual((code, d["added"]), (200, 1))

    def test_status(self):
        code, d = self.j("GET", "/api/archive/talkgroups/status")
        self.assertEqual((code, d["rr"]["configured"]), (200, False))

    def test_commit_reports_git_result(self):
        with patch.object(pa.tg_http.tg_git, "commit_push", return_value=(False, "no deploy key")):
            code, d = self.j("POST", "/api/archive/talkgroups/commit", {})
        self.assertEqual((code, d["ok"], d["message"]), (200, False, "no deploy key"))

    def test_body_cap(self):
        code, d = self.j("POST", "/api/archive/talkgroups/import", b"x" * (pa.tg_http.MAX_BODY + 1),
                         ctype="text/csv")
        self.assertEqual(code, 413)

    def test_unknown_route_404(self):
        self.assertEqual(self.req("GET", "/api/archive/talkgroups/abc")[0], 404)
        self.assertEqual(self.req("POST", "/api/archive/nope", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_tg_http -v`
Expected: FAIL — `AttributeError: module 'p25_archive' has no attribute 'tg_http'`.

- [ ] **Step 3: Write `tg_http.py`**

```python
"""Talkgroup / radio-ID routes for p25-archive (behind scanner-api's proxy and
off-LAN write guard). platform-managed — terraform re-apply rewrites it."""
import json
import os
import re
import sys
import time
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import p25_db  # noqa: E402
import rr_import  # noqa: E402
import tg_export  # noqa: E402
import tg_git  # noqa: E402
import tg_store  # noqa: E402

MAX_BODY = 1 << 20


def log(msg):
    print(f"tg: {msg}", flush=True)


def _send(h, code, data, ctype, extra=None):
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-cache")
    for k, v in (extra or {}).items():
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(data)


def _csv(h, text, name):
    _send(h, 200, text.encode("utf-8"), "text/csv; charset=utf-8",
          {"Content-Disposition": f'attachment; filename="{name}"'})


def serve_page(h, path, ctype):
    try:
        data = path.read_bytes()
    except OSError:
        return h._json(500, {"error": "page missing"})
    _send(h, 200, data, ctype)


def _meta_json(conn, k):
    try:
        return json.loads(tg_store.get_meta(conn, k) or "null")
    except ValueError:
        return None


def status(cfg, conn):
    key = cfg.git.get("key")
    return {"rr": {"configured": rr_import.load_creds(cfg.rr_env) is not None,
                   "last_sync": _meta_json(conn, "rr_last_sync"),
                   "last_error": _meta_json(conn, "rr_last_error"),
                   "sid": tg_store.get_meta(conn, "rr_sid")},
            "git": {"branch": cfg.git.get("branch"),
                    "key_present": bool(key and os.path.exists(key)),
                    "last": _meta_json(conn, "git_last")},
            "overrides": cfg.tg_over.path}


def _export_rows(store, set_):
    rows = store.rows()
    if set_ == "diff":
        for r in rows:
            if r["source"] == "user":
                r["top_rids"] = store.detail(r["tgid"])["rids"][:10]
    return rows


def handle_get(h, cfg, r, q, conn, now):
    qq = {k: v[0] for k, v in q.items()}
    if r == "talkgroups/status":
        return h._json(200, status(cfg, conn)) or True
    if r == "talkgroups/list":
        store = cfg.store(conn)
        rows = tg_store.filter_rows(store.rows(), qq, now)
        return h._json(200, {"rows": rows, "rr": status(cfg, conn)["rr"]}) or True
    if r == "talkgroups/export.csv":
        set_ = qq.get("set", "all")
        store = cfg.store(conn)
        try:
            text = tg_export.export_talkgroups(_export_rows(store, set_), set_)
        except ValueError as e:
            return h._json(400, {"error": str(e)}) or True
        return _csv(h, text, f"moswin-talkgroups-{set_}.csv") or True
    if r == "radios":
        return h._json(200, {"radios": cfg.store(conn).radios()}) or True
    if r == "radios/export.csv":
        return _csv(h, tg_export.export_rids(cfg.store(conn).radios()), "moswin-radio-ids.csv") or True
    m = re.fullmatch(r"talkgroups/(\d+)", r)
    if m:
        return h._json(200, cfg.store(conn).detail(int(m[1]))) or True
    if r.startswith("talkgroups/") or r.startswith("radios/"):
        return h._json(404, {"error": "not found"}) or True
    return False


def _read(h):
    n = int(h.headers.get("Content-Length") or 0)
    if n > MAX_BODY:
        h.rfile.read(n)   # drain so the client sees the 413, not a reset
        return None, 413
    return (h.rfile.read(n) if n else b""), 200


def _json_body(raw):
    try:
        d = json.loads(raw or b"{}")
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def handle_post(h, cfg, path):
    if not (path.startswith("/api/archive/talkgroups") or path.startswith("/api/archive/radios")):
        return False
    r = path[len("/api/archive/"):]
    raw, code = _read(h)
    if code != 200:
        return h._json(413, {"error": "body too large (1 MB max)"}) or True
    now = time.time()
    conn = p25_db.connect(cfg.db_path, init=False)
    try:
        store = cfg.store(conn)
        try:
            if r == "talkgroups/import":
                rows, skipped = rr_import.parse_csv(raw.decode("utf-8", "replace"))
                c = store.rr_apply(rows, now)
                tg_store.set_meta(conn, "rr_last_sync", json.dumps(dict(c, ts=now, via="csv")))
                log(f"RR CSV import added={c['added']} updated={c['updated']}"
                    f" unchanged={c['unchanged']} skipped={len(skipped)}")
                return h._json(200, dict(c, skipped=skipped)) or True
            d = _json_body(raw)
            if d is None:
                return h._json(400, {"error": "JSON object body required"}) or True
            if r == "talkgroups/rr-sync":
                client = rr_import.client_from_env(cfg.rr_env)
                if client is None:
                    return h._json(409, {"error": "RR API: no app key — use CSV import"}) or True
                try:
                    rows = rr_import.fetch_moswin(client, conn)
                except rr_import.RRError as e:
                    tg_store.set_meta(conn, "rr_last_error", json.dumps({"ts": now, "error": str(e)}))
                    return h._json(502, {"error": str(e)}) or True
                c = store.rr_apply(rows, now)
                tg_store.set_meta(conn, "rr_last_sync", json.dumps(dict(c, ts=now, via="api")))
                tg_store.set_meta(conn, "rr_last_sync_ts", now)
                log(f"RR sync (manual) added={c['added']} updated={c['updated']}")
                return h._json(200, c) or True
            if r == "talkgroups/mark-submitted":
                ids = tg_export.select_tgids(store.rows(), d.get("set", "dirty"))
                return h._json(200, {"marked": store.mark_submitted(ids, now)}) or True
            if r == "talkgroups/commit":
                ok, msg = tg_git.commit_push(
                    cfg.git["repo"], cfg.git["url"], cfg.git["key"], cfg.git["branch"],
                    [(cfg.tg_over.path, "terraform/registry/talkgroup_overrides.csv"),
                     (cfg.rid_over.path, "terraform/registry/rid_overrides.csv")]
                    if os.path.exists(cfg.rid_over.path) else
                    [(cfg.tg_over.path, "terraform/registry/talkgroup_overrides.csv")],
                    "registry: update MOSWIN talkgroup overrides (p25-archive)")
                tg_store.set_meta(conn, "git_last", json.dumps({"ts": now, "ok": ok, "message": msg}))
                return h._json(200, {"ok": ok, "message": msg}) or True
            m = re.fullmatch(r"talkgroups/(\d+)/accept", r)
            if m:
                return h._json(200, store.accept(int(m[1]), d.get("from"), now)) or True
            m = re.fullmatch(r"talkgroups/(\d+)", r)
            if m:
                return h._json(200, store.save_override(int(m[1]), d, now)) or True
            m = re.fullmatch(r"radios/(\d+)", r)
            if m:
                return h._json(200, store.set_rid(int(m[1]), d)) or True
            return h._json(404, {"error": "not found"}) or True
        except ValueError as e:
            return h._json(400, {"error": str(e)}) or True
    finally:
        conn.close()


def handle_delete(h, cfg, path):
    m = re.fullmatch(r"/api/archive/talkgroups/(\d+)/override", path)
    if not m:
        return False
    conn = p25_db.connect(cfg.db_path, init=False)
    try:
        store = cfg.store(conn)
        store.delete_override(int(m[1]))
        return h._json(200, store.resolve(int(m[1]))) or True
    finally:
        conn.close()
```

(`h._json` returns `None`, so `... or True` returns `True`.)

- [ ] **Step 4: Dispatch from `p25_archive.py`**

Add `import tg_http  # noqa: E402` to the imports. In `do_GET`, before the `if p in ("/archive", ...)` page block:

```python
        if p == "/archive/talkgroups":
            return tg_http.serve_page(self, cfg.tg_html, "text/html; charset=utf-8")
        if p == "/archive/tg_edit.js":
            return tg_http.serve_page(self, cfg.tg_js, "application/javascript; charset=utf-8")
```

Inside the `try:` of the API section, as the first statement after `try:`:

```python
                if tg_http.handle_get(self, cfg, r, q, conn, now):
                    return
```

Replace the head of `do_POST`:

```python
    def do_POST(self):
        self._started = False
        cfg = self.server.cfg
        path = urlparse(self.path).path
        if tg_http.handle_post(self, cfg, path):
            return
        if path != "/api/archive/incidents":
            return self._json(404, {"error": "not found"})
```

(remove the old `if urlparse(self.path).path != "/api/archive/incidents":` line).

In `do_DELETE`, before the incidents regex:

```python
        if tg_http.handle_delete(self, cfg, urlparse(self.path).path):
            return
```

- [ ] **Step 5: Run the whole module suite**

Run: `python3 -m unittest discover -s tests 2>&1 | tail -5`
Expected: `OK`.

- [ ] **Step 6: Commit**

```bash
git add terraform/modules/scanner-compute/tg_http.py terraform/modules/scanner-compute/p25_archive.py terraform/modules/scanner-compute/tests/test_tg_http.py
git commit -m "scanner-compute: talkgroup/radio HTTP routes (edit, import, export, sync, commit)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 9: Shared edit dialog + timeline popover

**Files:**
- Create: `tg_edit.js`
- Modify: `p25_archive.html` (CSS block, `#chips`/`#pop` markup, `cat()`, `layout()` names, `renderXS()`, `playObj()`, canvas `mouseup` lane branch, `init()`)
- Test: `tests/test_p25_archive_page.py` (extend), `tests/test_tg_edit_js.py`

**Interfaces:**
- Consumes: `GET/POST /api/archive/talkgroups/<tgid>`, `DELETE .../override`, `GET /api/archive/talkgroups` (Tasks 7-8).
- Produces: `window.TgEdit = {open(tgid, onSaved), TAGS: [...], api(path, opts)}` — `onSaved(resolvedRow)` called after save/revert.

- [ ] **Step 1: Write the failing tests**

`tests/test_tg_edit_js.py`:

```python
"""Static checks for tg_edit.js (shared edit dialog)."""
import shutil
import subprocess
import unittest
from pathlib import Path

JS = Path(__file__).resolve().parent.parent / "tg_edit.js"


class EditJsTest(unittest.TestCase):
    def setUp(self):
        self.js = JS.read_text(encoding="utf-8")

    def test_api_surface(self):
        self.assertIn("window.TgEdit", self.js)
        for s in ("open:", "TAGS:", "'/api/archive/talkgroups/'", "Law Dispatch", "Fire-Tac",
                  "maxlength=\"32\"", "16"):
            self.assertIn(s, self.js, s)

    def test_no_absolute_api_urls(self):
        self.assertNotRegex(self.js, r"https?://[^\"' ]*/api/")

    def test_escapes_rr_values(self):
        self.assertIn("esc(", self.js)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_parses(self):
        r = subprocess.run(["node", "--check", str(JS)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
```

Append to `tests/test_p25_archive_page.py` class `PageTest`:

```python
    def test_talkgroup_popover(self):
        for i in ("pop", "chips"):
            self.assertRegex(self.html, rf'id="{i}"', i)
        self.assertIn('src="/archive/tg_edit.js"', self.html)
        self.assertIn("function openPop(", self.html)
        self.assertIn("data-tg=", self.html)
        self.assertIn("TgEdit.open(", self.html)
        self.assertIn("function renderChips(", self.html)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_tg_edit_js tests.test_p25_archive_page -v`
Expected: FAIL (file missing / ids missing).

- [ ] **Step 3: Write `tg_edit.js`**

```javascript
// Shared talkgroup edit dialog for /archive and /archive/talkgroups.
// platform-managed — terraform re-apply rewrites it.
(function(){
'use strict';
var TAGS=['Law Dispatch','Law Tac','Law Talk','Fire Dispatch','Fire-Tac','Fire-Talk','EMS Dispatch',
 'EMS-Tac','EMS-Talk','Hospital','Interop','Emergency Ops','Multi-Dispatch','Multi-Tac','Multi-Talk',
 'Public Works','Transportation','Schools','Security','Utilities','Corrections','Data','Other'];
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function api(path,opts){return fetch(path,opts).then(function(r){return r.json().then(function(d){
 if(!r.ok)throw new Error(d.error||('HTTP '+r.status));return d})})}
var css='#tgedit{background:var(--panel,#141518);color:var(--text,#e6e7ea);border:1px solid var(--line,#26282d);border-radius:10px;width:min(460px,94vw);padding:1rem}'+
 '#tgedit form{display:flex;flex-direction:column;gap:.5rem}#tgedit label{display:flex;flex-direction:column;gap:.2rem;font-size:.85rem;color:var(--dim,#9a9ea6)}'+
 '#tgedit input,#tgedit select,#tgedit textarea{font:inherit;font-size:16px;color:var(--text,#e6e7ea);background:var(--bg,#0b0c0e);border:1px solid var(--line,#26282d);border-radius:6px;padding:.4rem}'+
 '#tgedit .rr{color:var(--amber,#ffae3a);font-size:.75rem}#tgedit .warn{color:var(--amber,#ffae3a)}#tgedit .row{display:flex;gap:.5rem;flex-wrap:wrap}'+
 '#tgedit .row>label{flex:1}#tgedit .acts{display:flex;gap:.5rem;justify-content:flex-end;flex-wrap:wrap}'+
 '#tgedit button{font:inherit;padding:.45rem .9rem;border-radius:6px;border:1px solid var(--line,#26282d);background:var(--panel,#141518);color:var(--text,#e6e7ea)}'+
 '#tgedit button.primary{border-color:var(--accent,#5aa9ff);color:var(--accent,#5aa9ff)}#tgedit .err{color:var(--red,#ff5a4f);min-height:1.2em}';
function ensure(){
 var d=document.getElementById('tgedit');if(d)return d;
 var st=document.createElement('style');st.textContent=css;document.head.appendChild(st);
 d=document.createElement('dialog');d.id='tgedit';document.body.appendChild(d);return d}
function rrNote(cur,rr){return rr&&rr!==cur?'<span class="rr">RR: '+esc(rr)+'</span>':''}
function open(tgid,onSaved){
 var d=ensure();d.innerHTML='<p>loading '+esc(tgid)+'&hellip;</p>';if(!d.open)d.showModal();
 api('/api/archive/talkgroups/'+encodeURIComponent(tgid)).then(function(t){render(d,t,onSaved)})
  .catch(function(e){d.innerHTML='<p class="err">'+esc(e.message)+'</p><div class="acts"><button onclick="this.closest(\'dialog\').close()">close</button></div>'})}
function render(d,t,onSaved){
 var user=t.source==='user',v=function(k){return user?(t[k]||''):''},inf=t.inferred||{};
 var tagOpts='<option value=""></option>'+TAGS.map(function(x){return'<option'+(x===(user?t.tag:'')?' selected':'')+'>'+esc(x)+'</option>'}).join('');
 if(user&&t.tag&&TAGS.indexOf(t.tag)<0)tagOpts+='<option selected>'+esc(t.tag)+'</option>';
 var modes=['','D','DE','A'].map(function(m){return'<option'+(m===v('mode')?' selected':'')+'>'+m+'</option>'}).join('');
 d.innerHTML='<form method="dialog">'+
  '<strong>TG '+esc(t.tgid)+' &middot; 0x'+Number(t.tgid).toString(16)+'</strong>'+
  '<span style="color:var(--dim,#9a9ea6);font-size:.85rem">now: '+esc(t.label)+' ['+esc(t.source)+' '+esc(t.confidence)+'%]'+
  (inf.alpha_tag?' &middot; inferred: '+esc(inf.alpha_tag):'')+'</span>'+
  '<label>Alpha tag <span id="te-n"></span><input id="te-alpha" maxlength="32" required value="'+esc(v('alpha_tag')||(t.source==='rr'?t.label:''))+'">'+rrNote(v('alpha_tag'),t.rr_alpha_tag)+'</label>'+
  '<label>Description<input id="te-desc" maxlength="200" value="'+esc(v('description'))+'">'+rrNote(v('description'),t.rr_description)+'</label>'+
  '<label>Category<input id="te-cat" maxlength="100" value="'+esc(v('category')||(inf.category||''))+'">'+rrNote(v('category'),t.rr_category)+'</label>'+
  '<div class="row"><label>Tag<select id="te-tag">'+tagOpts+'</select>'+rrNote(v('tag'),t.rr_tag)+'</label>'+
  '<label>Mode<select id="te-mode">'+modes+'</select></label>'+
  '<label>Confidence<input id="te-conf" type="number" min="0" max="100" value="'+esc(user?(t.confidence):100)+'"></label></div>'+
  '<label>Notes<textarea id="te-notes" rows="2" maxlength="2000">'+esc(v('notes'))+'</textarea></label>'+
  '<div class="err" id="te-err"></div>'+
  '<div class="acts">'+(user?'<button type="button" id="te-rev">revert to '+(t.rr_alpha_tag?'RR':'inferred')+'</button>':'')+
  '<button type="button" id="te-cancel">cancel</button><button type="submit" class="primary" id="te-save">save</button></div></form>';
 var a=d.querySelector('#te-alpha'),n=d.querySelector('#te-n');
 function count(){var l=a.value.length;n.textContent=l+'/16';n.className=l>16?'warn':''}
 a.addEventListener('input',count);count();
 d.querySelector('#te-cancel').onclick=function(){d.close()};
 var rev=d.querySelector('#te-rev');
 if(rev)rev.onclick=function(){api('/api/archive/talkgroups/'+t.tgid+'/override',{method:'DELETE'})
  .then(function(r){d.close();if(onSaved)onSaved(r)}).catch(function(e){d.querySelector('#te-err').textContent=e.message})};
 d.querySelector('form').onsubmit=function(ev){ev.preventDefault();
  var body={alpha_tag:a.value,description:d.querySelector('#te-desc').value,category:d.querySelector('#te-cat').value,
   tag:d.querySelector('#te-tag').value,mode:d.querySelector('#te-mode').value,confidence:d.querySelector('#te-conf').value,
   notes:d.querySelector('#te-notes').value};
  d.querySelector('#te-save').disabled=true;
  api('/api/archive/talkgroups/'+t.tgid,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
   .then(function(r){d.close();if(onSaved)onSaved(r)})
   .catch(function(e){d.querySelector('#te-err').textContent=e.message;d.querySelector('#te-save').disabled=false})};
 a.focus()}
window.TgEdit={open:open,TAGS:TAGS,api:api,esc:esc};
})();
```

- [ ] **Step 4: Modify `p25_archive.html`**

a) Append to the `<style>` block (before `</style>`):

```css
#chips{display:flex;flex-wrap:wrap;gap:.4rem;padding:.3rem 1rem}#chips:empty{display:none}
.chip{background:#1f2a3a;border:1px solid var(--accent);color:var(--text);border-radius:999px;padding:.15rem .6rem;font-size:.85rem}
.chip b{margin-left:.4rem;cursor:pointer;color:var(--dim)}
.xl .tg[data-tg]{text-decoration:underline dotted var(--faint);cursor:pointer}
#np .tgl{color:var(--accent);cursor:pointer}
#pop{position:fixed;z-index:20;width:min(320px,92vw);background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:.7rem;box-shadow:0 8px 30px rgba(0,0,0,.6);display:flex;flex-direction:column;gap:.35rem}
#pop[hidden]{display:none}#pop .src{font-size:.75rem;color:var(--dim);border:1px solid var(--line);border-radius:4px;padding:0 .3rem}
#pop .lbl{font-size:1.05rem}#pop .meta{color:var(--dim);font-size:.85rem}#pop .mis{color:var(--amber);font-size:.85rem}
#pop .acts{display:flex;gap:.4rem;flex-wrap:wrap}#pop .acts button{flex:1;min-height:2.4rem}
```

b) Markup: after `<div id="tlwrap">…</div>` insert `<div id="chips"></div>`; just before `<div id="toast"></div>` insert `<div id="pop" hidden></div>`; just before `<script>` (the inline one) insert `<script src="/archive/tg_edit.js"></script>`. Change the hint text `click a talkgroup name = filter` to `tap a talkgroup name = filter / edit`.

c) Replace `cat()` and add a label helper (next to `laneKey`):

```javascript
function cat(c){if(c.tgid==null)return 'unknown';var t=S.tgs[String(c.tgid)];if(t)return t.group||t.category;var m=/\(([^)]+)\)\s*$/.exec(c.talkgroup||'');return m?m[1].toLowerCase():'other'}
function tgLabel(c){if(c.tgid==null)return 'unknown';var t=S.tgs[String(c.tgid)];return (t&&t.label)||c.label||c.talkgroup||('TG '+c.tgid)}
```

d) In `layout()` replace `name[k]=c.talkgroup||(c.tgid==null?'unknown':'TG '+c.tgid)` with `name[k]=tgLabel(c)`.

e) In `renderXS()` replace the row-building `rows.push(...)` with:

```javascript
  rows.push('<div class="xl'+(p[1]===S.playing?' on':'')+'" data-i="'+p[1]+'"><time>'+fmtT(c.start_ts,true)+'</time><span class="tg"'+
   (c.tgid!=null?' data-tg="'+c.tgid+'"':'')+'>'+esc(tgLabel(c))+'</span><span class="'+cls+'">'+esc(tx)+'</span></div>')});
```

and replace the `$('xs').addEventListener('click',…)` line with:

```javascript
$('xs').addEventListener('click',function(e){var g=e.target.closest('.tg[data-tg]');if(g){openPop(g.dataset.tg,e.clientX,e.clientY);return}
 var r=e.target.closest('.xl');if(r&&r.dataset.i!=null)playCall(+r.dataset.i)});
```

f) In `playObj()` replace the `$('np').textContent=…` statement with:

```javascript
 $('np').innerHTML=(c.tgid!=null?'<span class="tgl" data-tg="'+c.tgid+'">'+esc(tgLabel(c))+'</span>':'unknown')+' · radio '+esc(c.radio||'?')+' · '+fmtDT(c.start_ts)+' · '+c.duration.toFixed(1)+'s';
```

and add after the `$('pp').onclick=…` line:

```javascript
$('np').addEventListener('click',function(e){var g=e.target.closest('[data-tg]');if(g)openPop(g.dataset.tg,e.clientX,e.clientY)});
```

g) In the canvas `mouseup` handler replace the lane-label branch (the `if(d.x<LABEL_W){…return}` block) with:

```javascript
 if(d.x<LABEL_W){var y=e.clientY-cv.getBoundingClientRect().top,li=Math.floor(y/LANE_H),l=S.lanes[li];
  if(l&&l.rest){var all=l.rest.every(function(k){return S.tg.has(k)});l.rest.forEach(function(k){all?S.tg.delete(k):S.tg.add(k)});filterChanged()}
  else if(l&&/^\d+$/.test(l.key))openPop(l.key,e.clientX,e.clientY);
  return}
```

h) Add the popover/chips code just before `// ---- URL state ----`:

```javascript
// ---- talkgroup popover + filter chips ----
function filterChanged(){draw();renderXS();renderChips();saveURL()}
function renderChips(){var keys=Array.from(S.tg);if(!keys.length){$('chips').innerHTML='';return}
 $('chips').innerHTML=keys.map(function(k){var t=S.tgs[k];return'<span class="chip">'+esc((t&&t.label)||('TG '+k))+'<b data-rm="'+esc(k)+'">&#10005;</b></span>'}).join('')+
  '<button id="chipclear">clear</button>'}
$('chips').addEventListener('click',function(e){var b=e.target.closest('[data-rm]');if(b){S.tg.delete(b.dataset.rm);filterChanged();return}
 if(e.target.id==='chipclear'){S.tg.clear();filterChanged()}});
function ago(ts){if(!ts)return 'never';var s=Date.now()/1000-ts;return s<120?Math.round(s)+'s ago':s<7200?Math.round(s/60)+'m ago':s<172800?Math.round(s/3600)+'h ago':Math.round(s/86400)+'d ago'}
function closePop(){$('pop').hidden=true}
function openPop(tgid,x,y){var p=$('pop');p.hidden=false;p.innerHTML='<span class="meta">TG '+esc(tgid)+'&hellip;</span>';place(p,x,y);
 TgEdit.api(API+'talkgroups/'+encodeURIComponent(tgid)).then(function(t){
  var rids=(t.top_rids||[]).map(function(r){return esc(r.label||r.rid)+(r.county?' ('+esc(r.county)+')':'')}).join(', ');
  p.innerHTML='<div><span class="meta">'+esc(t.tgid)+' · 0x'+Number(t.tgid).toString(16)+'</span> <span class="src">'+esc(t.source)+' '+esc(t.confidence)+'%</span></div>'+
   '<div class="lbl">'+esc(t.label)+'</div>'+
   '<div class="meta">'+esc(t.hits)+' calls · last '+ago(t.last_heard)+(t.encrypted_count?' · '+esc(t.encrypted_count)+' encrypted':'')+'</div>'+
   (rids?'<div class="meta">RIDs '+rids+'</div>':'')+
   (t.mismatch?'<div class="mis">&#9888; RIDs mostly '+esc(t.mismatch.observed)+' ('+Math.round(t.mismatch.share*100)+'%), prefix says '+esc(t.mismatch.expected)+'</div>':'')+
   '<div class="acts"><button data-a="add">'+(S.tg.has(String(t.tgid))?'Unfilter':'Filter +')+'</button><button data-a="only">Only this</button><button data-a="edit">Edit &#9998;</button></div>';
  place(p,x,y);
  p.querySelectorAll('[data-a]').forEach(function(b){b.onclick=function(){var k=String(t.tgid);
   if(b.dataset.a==='add'){S.tg.has(k)?S.tg.delete(k):S.tg.add(k);filterChanged();closePop()}
   else if(b.dataset.a==='only'){S.tg.clear();S.tg.add(k);filterChanged();closePop()}
   else{closePop();TgEdit.open(t.tgid,function(){refreshTgs()})}}})
 }).catch(function(e){p.innerHTML='<span class="mis">'+esc(e.message)+'</span>'})}
function place(p,x,y){var w=p.offsetWidth,h=p.offsetHeight;p.style.left=Math.max(8,Math.min(x,innerWidth-w-8))+'px';p.style.top=Math.max(8,Math.min(y+8,innerHeight-h-8))+'px'}
document.addEventListener('click',function(e){var p=$('pop');if(!p.hidden&&!p.contains(e.target)&&!e.target.closest('[data-tg]')&&e.target!==cv)closePop()});
document.addEventListener('keydown',function(e){if(e.key==='Escape')closePop()});
function refreshTgs(){return fetch(API+'talkgroups').then(function(r){return r.json()}).then(function(t){S.tgs=t;layout();draw();renderXS();renderChips()}).catch(function(){})}
```

i) In `init()` replace the first line `fetch(API+'talkgroups')…` with `refreshTgs();`, and after the `if(p.get('tg'))…` line add `renderChips();`.

j) Replace every remaining `draw();renderXS();saveURL()` triple that follows an `S.tg` mutation with `filterChanged()` (search the file: `grep -n "S.tg" p25_archive.html`).

- [ ] **Step 5: Run tests**

Run: `python3 -m unittest tests.test_tg_edit_js tests.test_p25_archive_page -v`
Expected: all PASS (node `--check` runs if node is installed on codeserver).

- [ ] **Step 6: Visual check in a browser against seeded data**

Run (from the module dir, `SCRATCH` = the session scratchpad) the existing seeder and a local server:

```bash
python3 tests/seed_archive.py $SCRATCH/p25seed 2>/dev/null || true
P25ARCH_DIR=$SCRATCH/p25seed P25ARCH_DB=$SCRATCH/p25seed/archive.db \
TGID_TAGS=$SCRATCH/p25seed/tags.tsv P25ARCH_PORT=18083 python3 p25_archive.py
```

(Check `tests/seed_archive.py --help`/header for its real arguments first and adapt.) Open `http://127.0.0.1:18083/archive` with headless chromium/playwright at 390×844 and 1280×800; screenshot: lane-name tap → popover; Filter + → chip; Edit → dialog; save → lane name updates. Fix layout issues before committing.

- [ ] **Step 7: Commit**

```bash
git add terraform/modules/scanner-compute/tg_edit.js terraform/modules/scanner-compute/p25_archive.html terraform/modules/scanner-compute/tests/test_tg_edit_js.py terraform/modules/scanner-compute/tests/test_p25_archive_page.py
git commit -m "scanner-compute: timeline talkgroup popover (filter / only / edit) + shared edit dialog

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 10: Talkgroups page

**Files:**
- Create: `p25_talkgroups.html`
- Test: `tests/test_p25_talkgroups_page.py`

**Interfaces:**
- Consumes: `/api/archive/talkgroups/{list,status,export.csv,import,rr-sync,mark-submitted,commit,<id>/accept}`, `/api/archive/radios[/<rid>|/export.csv]`, `/api/archive/clip/<id>`, `window.TgEdit` (Tasks 8-9).

- [ ] **Step 1: Write the failing test**

```python
"""Static checks on /archive/talkgroups."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = Path(__file__).resolve().parent.parent / "p25_talkgroups.html"


class TgPageTest(unittest.TestCase):
    def setUp(self):
        self.html = PAGE.read_text(encoding="utf-8")

    def test_structure(self):
        self.assertIn("<title>P25 Talkgroups</title>", self.html)
        for i in ("tabs", "v-unknown", "v-all", "v-radios", "v-export", "flt", "csvfile",
                  "syncnow", "commit", "rrstat"):
            self.assertRegex(self.html, rf'id="{i}"', i)
        self.assertIn('src="/archive/tg_edit.js"', self.html)
        self.assertIn('name="viewport"', self.html)

    def test_actions_present(self):
        for s in ("accept", "'inferred'", "'rr'", "export.csv?set=all", "export.csv?set=dirty",
                  "export.csv?set=diff", "radios/export.csv", "mark-submitted", "#tg="):
            self.assertIn(s, self.html, s)

    def test_only_relative_api_urls(self):
        self.assertNotRegex(self.html, r"https?://[^\"' ]*/api/")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_script_parses(self):
        js = "\n".join(re.findall(r"<script>(.*?)</script>", self.html, re.S))
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js)
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
```

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest tests.test_p25_talkgroups_page -v`
Expected: FAIL — file missing.

- [ ] **Step 3: Write `p25_talkgroups.html`**

```html
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>P25 Talkgroups</title>
<link rel="icon" href="data:,">
<style>
:root{--bg:#0b0c0e;--panel:#141518;--line:#26282d;--text:#e6e7ea;--dim:#9a9ea6;--faint:#62666e;
--accent:#5aa9ff;--amber:#ffae3a;--red:#ff5a4f;--green:#3fcf8e}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
header{display:flex;align-items:center;gap:1rem;padding:.6rem 1rem;border-bottom:1px solid var(--line);flex-wrap:wrap}
header h1{font-size:1.05rem;margin:0}header nav{margin-left:auto;display:flex;gap:1rem}
a{color:var(--accent);text-decoration:none}
button,input,select{font:inherit;color:var(--text);background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:.35rem .6rem}
button{cursor:pointer}button.sel{border-color:var(--accent);color:var(--accent)}button:disabled{opacity:.4}
#tabs{display:flex;gap:.4rem;padding:.6rem 1rem;border-bottom:1px solid var(--line);overflow-x:auto}
.view{padding:.6rem 1rem}.view[hidden]{display:none}
#flt{display:flex;flex-wrap:wrap;gap:.4rem;margin-bottom:.6rem}#flt input[type=search]{flex:1;min-width:10rem}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:.4rem;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:500;font-size:.8rem}
.b{font-size:.72rem;border:1px solid var(--line);border-radius:4px;padding:0 .3rem;color:var(--dim);white-space:nowrap}
.b.user{border-color:var(--green);color:var(--green)}.b.rr{border-color:var(--accent);color:var(--accent)}.b.inferred{border-color:var(--amber);color:var(--amber)}
.mis{color:var(--amber)}.dim{color:var(--dim)}.mono{font-family:ui-monospace,monospace}
.acts{display:flex;gap:.3rem;flex-wrap:wrap}.acts button{padding:.3rem .5rem}
.clips{display:flex;gap:.2rem;flex-wrap:wrap}.clips button{padding:.1rem .45rem}
.card h3{margin:.2rem 0;font-size:1rem}
.export section{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:.8rem;margin-bottom:.8rem}
.export h2{font-size:.95rem;margin:.1rem 0 .5rem}.export .row{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
#toast{position:fixed;bottom:1rem;left:50%;transform:translateX(-50%);background:#22252b;padding:.5rem 1rem;border-radius:8px;opacity:0;transition:opacity .3s;max-width:92vw}
#toast.show{opacity:1}
@media(max-width:700px){
 table.cards thead{display:none}table.cards tr{display:block;border:1px solid var(--line);border-radius:10px;margin-bottom:.6rem;padding:.4rem;background:var(--panel)}
 table.cards td{display:block;border:0;padding:.15rem .3rem}table.cards td[data-l]::before{content:attr(data-l) ' ';color:var(--faint);font-size:.75rem}
 .acts button{flex:1;min-height:2.4rem}}
</style></head><body>
<header><h1>P25 Talkgroups</h1><span class="dim">MOSWIN · label &amp; submit</span>
<nav><a href="/">live</a><a href="/archive">timeline</a></nav></header>
<div id="tabs"><button data-v="unknown" class="sel">Unknown</button><button data-v="all">All</button>
<button data-v="radios">Radios</button><button data-v="export">Export</button></div>
<div id="v-unknown" class="view"><p class="dim">Talkgroups without your label, most-heard first. Tap ▶ to hear recent calls.</p>
<table class="cards"><thead><tr><th>TG</th><th>Label</th><th>Hits</th><th>Last</th><th>Top RIDs</th><th>Guess</th><th>Calls</th><th></th></tr></thead><tbody id="unk"></tbody></table></div>
<div id="v-all" class="view" hidden>
<div id="flt"><input type="search" id="f-q" placeholder="search tgid / label / notes">
<select id="f-source"><option value="">any source</option><option>user</option><option>rr</option><option>inferred</option><option>none</option></select>
<input id="f-county" placeholder="county" size="9"><input id="f-category" placeholder="category" size="9">
<select id="f-tag"><option value="">any tag</option></select>
<select id="f-days"><option value="">any time</option><option value="1">24 h</option><option value="7">7 d</option><option value="30">30 d</option></select>
<label class="dim"><input type="checkbox" id="f-dirty"> dirty only</label></div>
<table class="cards"><thead><tr><th>TG</th><th>Label</th><th>Category</th><th>Tag</th><th>Hits</th><th>Last</th><th></th></tr></thead><tbody id="all"></tbody></table></div>
<div id="v-radios" class="view" hidden>
<table class="cards"><thead><tr><th>RID</th><th>Label</th><th>County</th><th>Hits</th><th>Talkgroups</th><th>Last</th></tr></thead><tbody id="rids"></tbody></table></div>
<div id="v-export" class="view export" hidden>
<section><h2>Download</h2><div class="row">
<a href="/api/archive/talkgroups/export.csv?set=all"><button>talkgroups (all)</button></a>
<a href="/api/archive/talkgroups/export.csv?set=dirty"><button>talkgroups (dirty)</button></a>
<a href="/api/archive/talkgroups/export.csv?set=diff"><button>diff vs RR (for submission)</button></a>
<a href="/api/archive/radios/export.csv"><button>radio IDs</button></a></div>
<div class="row" style="margin-top:.6rem"><button id="markdirty">mark dirty as submitted</button><button id="markdiff">mark diff as submitted</button></div></section>
<section><h2>RadioReference</h2><div id="rrstat" class="dim">&hellip;</div>
<div class="row" style="margin-top:.5rem"><button id="syncnow">Sync now</button>
<input type="file" id="csvfile" accept=".csv,text/csv"><button id="importcsv">Import CSV</button></div></section>
<section><h2>Overrides file</h2><div id="gitstat" class="dim">&hellip;</div>
<div class="row" style="margin-top:.5rem"><button id="commit">Commit overrides to git</button></div></section>
</div>
<div id="toast"></div>
<script src="/archive/tg_edit.js"></script>
<script>
'use strict';
var $=function(i){return document.getElementById(i)},API='/api/archive/',esc=TgEdit.esc,api=TgEdit.api;
var view='unknown',rows=[],au=new Audio();
function toast(m){var t=$('toast');t.textContent=m;t.classList.add('show');clearTimeout(t._t);t._t=setTimeout(function(){t.classList.remove('show')},3500)}
function ago(ts){if(!ts)return '—';var s=Date.now()/1000-ts;return s<120?Math.round(s)+'s':s<7200?Math.round(s/60)+'m':s<172800?Math.round(s/3600)+'h':Math.round(s/86400)+'d'}
function badge(r){return '<span class="b '+esc(r.source)+'">'+esc(r.source)+' '+esc(r.confidence)+'%</span>'+(r.dirty?' <span class="b">dirty</span>':'')}
function hex(t){return '0x'+Number(t).toString(16)}
function rid(x){return esc(x.label||x.rid)+(x.county?' <span class="dim">'+esc(x.county)+'</span>':'')}
function show(v){view=v;document.querySelectorAll('#tabs button').forEach(function(b){b.classList.toggle('sel',b.dataset.v===v)});
 ['unknown','all','radios','export'].forEach(function(k){$('v-'+k).hidden=k!==v});load()}
document.querySelectorAll('#tabs button').forEach(function(b){b.onclick=function(){show(b.dataset.v)}});
function qs(){var p=new URLSearchParams();if(view==='unknown'){p.set('view','unknown');return p}
 [['q','f-q'],['source','f-source'],['county','f-county'],['category','f-category'],['tag','f-tag'],['days','f-days']].forEach(function(a){var v=$(a[1]).value;if(v)p.set(a[0],v)});
 if($('f-dirty').checked)p.set('dirty','1');return p}
function load(){if(view==='radios')return loadRids();if(view==='export')return loadStatus();
 api(API+'talkgroups/list?'+qs()).then(function(d){rows=d.rows;view==='unknown'?renderUnk():renderAll()}).catch(function(e){toast(e.message)})}
function renderUnk(){
 $('unk').innerHTML=rows.map(function(r){var inf=r.inferred||{};
  return '<tr><td data-l="TG" class="mono">'+r.tgid+' <span class="dim">'+hex(r.tgid)+'</span></td>'+
  '<td data-l=""><div class="card"><h3>'+esc(r.label)+'</h3>'+badge(r)+(r.encrypted_count?' <span class="b">enc '+r.encrypted_count+'</span>':'')+
  (r.mismatch?'<div class="mis">&#9888; RIDs mostly '+esc(r.mismatch.observed)+' ('+Math.round(r.mismatch.share*100)+'%)</div>':'')+'</div></td>'+
  '<td data-l="hits">'+r.hits+'</td><td data-l="last">'+ago(r.last_heard)+'</td>'+
  '<td data-l="RIDs">'+(r.top_rids||[]).map(rid).join('<br>')+'</td>'+
  '<td data-l="guess">'+esc(inf.alpha_tag||'')+(r.rr_alpha_tag?'<br><span class="dim">RR: '+esc(r.rr_alpha_tag)+'</span>':'')+'</td>'+
  '<td data-l="calls"><div class="clips" data-clips="'+r.tgid+'"><button data-load="'+r.tgid+'">&#9654; recent</button></div></td>'+
  '<td><div class="acts">'+(inf.alpha_tag?'<button data-acc="inferred" data-t="'+r.tgid+'">Accept guess</button>':'')+
  (r.rr_alpha_tag?'<button data-acc="rr" data-t="'+r.tgid+'">Accept RR</button>':'')+
  '<button data-edit="'+r.tgid+'">Edit</button></div></td></tr>'}).join('')||'<tr><td colspan="8" class="dim">nothing unlabelled — nice.</td></tr>'}
function renderAll(){
 $('all').innerHTML=rows.map(function(r){return '<tr><td data-l="TG" class="mono">'+r.tgid+'</td><td data-l="">'+esc(r.label)+' '+badge(r)+'</td>'+
  '<td data-l="cat">'+esc(r.category)+'</td><td data-l="tag">'+esc(r.tag)+'</td><td data-l="hits">'+r.hits+'</td><td data-l="last">'+ago(r.last_heard)+'</td>'+
  '<td><div class="acts"><button data-edit="'+r.tgid+'">Edit</button></div></td></tr>'}).join('')||'<tr><td colspan="7" class="dim">no matches</td></tr>'}
document.addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;
 if(b.dataset.edit)return TgEdit.open(b.dataset.edit,function(){toast('saved');load()});
 if(b.dataset.acc)return api(API+'talkgroups/'+b.dataset.t+'/accept',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({from:b.dataset.acc==='rr'?'rr':'inferred'})}).then(function(r){toast(r.tgid+' → '+r.label);load()}).catch(function(e){toast(e.message)});
 if(b.dataset.load)return api(API+'talkgroups/'+b.dataset.load).then(function(d){
  var box=document.querySelector('[data-clips="'+b.dataset.load+'"]');
  box.innerHTML=(d.clips||[]).map(function(c,i){return '<button data-clip="'+c.id+'" title="'+esc(c.transcript||'')+'">&#9654;'+(i+1)+'</button>'}).join('')||'<span class="dim">no clips (pruned)</span>'});
 if(b.dataset.clip){au.src=API+'clip/'+b.dataset.clip;au.play().catch(function(){});return}});
['f-q','f-source','f-county','f-category','f-tag','f-days','f-dirty'].forEach(function(i){$(i).addEventListener(i==='f-q'?'input':'change',function(){clearTimeout(load._t);load._t=setTimeout(load,250)})});
$('f-tag').innerHTML+=TgEdit.TAGS.map(function(t){return '<option>'+esc(t)+'</option>'}).join('');
function loadRids(){api(API+'radios').then(function(d){
 $('rids').innerHTML=d.radios.map(function(r){return '<tr><td data-l="RID" class="mono">'+r.rid+'</td>'+
  '<td data-l="label"><input data-rid="'+r.rid+'" value="'+esc(r.label)+'" placeholder="label" maxlength="64" style="width:100%"></td>'+
  '<td data-l="county">'+esc(r.inferred_agency||'')+'</td><td data-l="hits">'+r.hit_count+'</td>'+
  '<td data-l="TGs">'+(r.talkgroups||[]).slice(0,4).map(function(t){return esc(t.label||t.tgid)+' <span class="dim">×'+t.count+'</span>'}).join(', ')+'</td>'+
  '<td data-l="last">'+ago(r.last_heard)+'</td></tr>'}).join('')||'<tr><td colspan="6" class="dim">no radio IDs yet</td></tr>'}).catch(function(e){toast(e.message)})}
$('rids').addEventListener('change',function(e){var i=e.target.closest('[data-rid]');if(!i)return;
 api(API+'radios/'+i.dataset.rid,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({label:i.value})})
  .then(function(){toast('RID '+i.dataset.rid+' saved')}).catch(function(e){toast(e.message)})});
function loadStatus(){api(API+'talkgroups/status').then(function(s){
 var r=s.rr,ls=r.last_sync;
 $('rrstat').innerHTML=(r.configured?'API key configured'+(r.sid?' · MOSWIN sid '+esc(r.sid):''):'RR API: no app key — use CSV import')+
  (ls?'<br>last import '+ago(ls.ts)+' ago via '+esc(ls.via)+': +'+ls.added+' added, '+ls.updated+' updated, '+ls.unchanged+' unchanged':'')+
  (r.last_error?'<br><span class="mis">last error: '+esc(r.last_error.error)+'</span>':'');
 $('syncnow').disabled=!r.configured;
 var g=s.git;$('gitstat').innerHTML='branch <span class="mono">'+esc(g.branch)+'</span> · '+(g.key_present?'deploy key present':'<span class="mis">no deploy key</span>')+
  (g.last?'<br>last: '+esc(g.last.message)+' ('+ago(g.last.ts)+' ago)':'')+'<br><span class="dim">'+esc(s.overrides)+'</span>'}).catch(function(e){toast(e.message)})}
function post(path,body,ctype){return api(API+path,{method:'POST',headers:{'Content-Type':ctype||'application/json'},body:body})}
$('syncnow').onclick=function(){this.disabled=true;post('talkgroups/rr-sync','{}').then(function(c){toast('RR: +'+c.added+' / '+c.updated+' updated')}).catch(function(e){toast(e.message)}).then(loadStatus)};
$('importcsv').onclick=function(){var f=$('csvfile').files[0];if(!f)return toast('choose a CSV first');
 f.text().then(function(t){return post('talkgroups/import',t,'text/csv')}).then(function(c){
  toast('imported: +'+c.added+' added, '+c.updated+' updated, '+c.skipped.length+' skipped'+(c.skipped.length?' (line '+c.skipped[0].line+': '+c.skipped[0].error+')':''));loadStatus()}).catch(function(e){toast(e.message)})};
$('markdirty').onclick=function(){if(confirm('Clear the dirty flag on every dirty talkgroup?'))post('talkgroups/mark-submitted',JSON.stringify({set:'dirty'})).then(function(d){toast(d.marked+' marked submitted')}).catch(function(e){toast(e.message)})};
$('markdiff').onclick=function(){if(confirm('Mark every diff-vs-RR talkgroup as submitted?'))post('talkgroups/mark-submitted',JSON.stringify({set:'diff'})).then(function(d){toast(d.marked+' marked submitted')}).catch(function(e){toast(e.message)})};
$('commit').onclick=function(){this.disabled=true;var b=this;post('talkgroups/commit','{}').then(function(d){toast(d.message)}).catch(function(e){toast(e.message)}).then(function(){b.disabled=false;loadStatus()})};
var m=/#tg=(\d+)/.exec(location.hash);
show('unknown');
if(m)TgEdit.open(m[1],function(){toast('saved');load()});
</script>
</body></html>
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest tests.test_p25_talkgroups_page -v`
Expected: PASS.

- [ ] **Step 5: Visual check** — same local server as Task 9 Step 6; open `/archive/talkgroups` at 390×844 and 1280×800, exercise Unknown → Accept guess, Edit, Radios inline edit, Export downloads. Fix layout before committing.

- [ ] **Step 6: Commit**

```bash
git add terraform/modules/scanner-compute/p25_talkgroups.html terraform/modules/scanner-compute/tests/test_p25_talkgroups_page.py
git commit -m "scanner-compute: /archive/talkgroups page (unknown, all, radios, export)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 11: scanner-api changes (scanner repo) — CONFIRM WITH USER FIRST

**This task touches the live ingest path's label source.** Before Step 1, show the user the diff plan below and get an explicit yes (the original prompt requires it).

**Files (scanner repo, `/home/rgardner/projects/scanner`, new branch `feat/tg-labels`):**
- Modify: `v2/scanner_api.py` (`load_tags` ~566; `State.__init__` ~594; `label_for` ~624; `open_event` ~627; `poll_op25_once` ~667; `status_payload` ~720; `_proxy_archive` ~861; `pollStatus` JS ~458)
- Test: `v2/tests/test_tags_reload.py`, `v2/tests/test_status_call.py` (update), `v2/tests/test_archive_proxy.py` (extend)

**Interfaces:**
- Consumes: the published TSV `tgid<TAB>label<TAB>source` (Task 3).
- Produces: `/api/status.call = {"tgid","talkgroup","radio","label_source","encrypted"}`; call events gain `"t"` (epoch float) and `"encrypted"` (bool) — consumed by `tg_activity.ingest_encrypted` (Task 4).

- [ ] **Step 1: Verify op25's encryption field on the live box**

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 \
 'for i in \$(seq 1 40); do curl -s -X POST -H Content-Type:application/json \
  -d \"[{\\\"command\\\":\\\"update\\\",\\\"arg1\\\":0,\\\"arg2\\\":0}]\" http://127.0.0.1:8080; echo; sleep 0.5; done' " \
 | python3 -c "import sys,json
for l in sys.stdin:
  try: ms=json.loads(l)
  except: continue
  for m in ms:
    if 'encrypt' in json.dumps(m): print(m.get('json_type'), {k:v for k,v in m.items() if 'encr' in k or k in ('tgid','srcaddr')})" | sort | uniq -c | head
```

Record which `json_type` carries an `encrypted` key (expected: `change_freq` and/or per-talkgroup data under `trunk_update`). If none does, implement Step 3's `_encrypted_from` as returning `None` always, note "op25 does not expose encryption in terminal JSON — encrypted_count stays 0" in the commit message and in Task 12's docs. Do not guess a field name.

- [ ] **Step 2: Write the failing tests**

`v2/tests/test_tags_reload.py`:

```python
"""TSV hot reload + label precedence."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scanner_api as sa  # noqa: E402


class TagFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "tags.tsv")
        with open(self.path, "w") as f:
            f.write("# header\n4229\tJackson PD\tuser\n4237\tSheriff / Law Disp (Police)\n")
        self.tf = sa.TagFile(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_two_and_three_columns(self):
        self.assertEqual(self.tf.get("4229"), ("Jackson PD", "user"))
        self.assertEqual(self.tf.get(4237), ("Sheriff / Law Disp (Police)", "user"))
        self.assertIsNone(self.tf.get("1"))

    def test_reload_on_mtime_change(self):
        self.tf.get("4229")
        with open(self.path, "w") as f:
            f.write("4229\tJPD\trr\n")
        t = time.time() + 5
        os.utime(self.path, (t, t))
        self.assertEqual(self.tf.get("4229"), ("JPD", "rr"))

    def test_missing_file(self):
        self.assertIsNone(sa.TagFile(os.path.join(self.tmp.name, "nope")).get("1"))


class PrecedenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p = os.path.join(self.tmp.name, "tags.tsv")
        with open(p, "w") as f:
            f.write("4229\tJackson PD\tuser\n")
        self.orig = sa.TAGS
        sa.TAGS = sa.TagFile(p)
        sa.STATE.cur_tag = "Jackson PD (Police)"       # op25's stale startup tag

    def tearDown(self):
        sa.TAGS = self.orig
        sa.STATE.cur_tag = None
        self.tmp.cleanup()

    def test_tsv_beats_op25_tag(self):
        self.assertEqual(sa.STATE.label_for("4229"), ("Jackson PD", "user"))

    def test_op25_tag_then_raw(self):
        self.assertEqual(sa.STATE.label_for("9999"), ("Jackson PD (Police)", "op25"))
        sa.STATE.cur_tag = None
        self.assertEqual(sa.STATE.label_for("9999"), ("TG 9999", "none"))


if __name__ == "__main__":
    unittest.main()
```

In `v2/tests/test_status_call.py`, update every expected `call` dict (run `grep -n '"radio"' v2/tests/test_status_call.py`) to include the two new keys, e.g. `test_open_call_exposed`:

```python
                         {"tgid": "4229", "talkgroup": "Jackson PD (Police)", "radio": "87198",
                          "label_source": None, "encrypted": None})
```

Append to `v2/tests/test_archive_proxy.py` a test asserting `Content-Disposition` is forwarded (mirror the file's existing fake-upstream pattern: have the fake archive respond with `Content-Disposition: attachment; filename="x.csv"` and assert the proxied response carries it).

- [ ] **Step 3: Implement in `v2/scanner_api.py`**

Replace `load_tags` with:

```python
class TagFile:
    """tgid -> (label, source) from the TSV p25-archive publishes
    (tgid<TAB>label[<TAB>source]); re-read whenever its mtime changes, so a
    label saved at ems.rg2.io/archive/talkgroups shows on the next call."""

    def __init__(self, path):
        self.path, self._mtime, self._tags = path, None, {}
        self._lock = threading.Lock()

    def _maybe_reload(self):
        try:
            m = os.stat(self.path).st_mtime_ns
        except OSError:
            self._mtime, self._tags = None, {}
            return
        if m == self._mtime:
            return
        tags = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if not line.strip() or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) >= 2 and parts[0].strip().isdigit():
                        src = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else "user"
                        tags[parts[0].strip()] = (parts[1].strip(), src)
        except OSError as e:
            log(f"tags: could not read {self.path}: {e}")
            return
        self._tags, self._mtime = tags, m
        log(f"tags: loaded {len(tags)} label(s) from {self.path}")

    def get(self, tgid):
        with self._lock:
            self._maybe_reload()
            return self._tags.get(str(tgid))


TAGS = TagFile(TGID_TAGS)
```

In `State.__init__` delete `self.tags = load_tags(TGID_TAGS)` and add `self.cur_encrypted = None`.

Replace `label_for` and update `open_event`:

```python
    def label_for(self, tgid):
        """(label, source): published TSV > op25's tag (frozen at op25 start) > raw."""
        hit = TAGS.get(tgid)
        if hit:
            return hit
        if self.cur_tag:
            return self.cur_tag, "op25"
        return f"TG {tgid}", "none"

    def open_event(self, tgid):
        label, src = self.label_for(tgid)
        self.open_call = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "t": time.time(),
            "talkgroup": label,
            "label_source": src,
            "tgid": str(tgid),
            "radio": str(self.cur_srcaddr) if self.cur_srcaddr else None,
            "encrypted": self.cur_encrypted,
            "filename": None, "path": None, "size_kb": None, "transcript": None,
            "_last_seen": time.monotonic(),
        }
```

In `on_tgid`, where the open call is refreshed for the same tgid (next to the `radio` backfill), add:

```python
                if self.cur_encrypted is not None and self.open_call.get("encrypted") is None:
                    self.open_call["encrypted"] = self.cur_encrypted
```

In `poll_op25_once`, add a helper above it and use it in both branches (field name per Step 1's finding; this is the `change_freq`/top-level case):

```python
def _encrypted_from(m):
    v = m.get("encrypted")
    if v is None:
        return None
    try:
        return bool(int(v))
    except (TypeError, ValueError):
        return None
```

```python
            if jt == "trunk_update":
                ...existing...
                enc = _encrypted_from(m)
                if enc is not None:
                    STATE.cur_encrypted = enc
            elif jt == "change_freq":
                ...existing...
                STATE.cur_encrypted = _encrypted_from(m)
                if STATE.cur_tgid is None:
                    STATE.cur_srcaddr = None
                    STATE.cur_encrypted = None
```

In `status_payload` change the `call` key tuple to `("tgid", "talkgroup", "radio", "label_source", "encrypted")`.

In `_proxy_archive`, add `"Content-Disposition"` to the forwarded response header tuple.

In `CAPTIONS_HTML`'s `pollStatus`, replace the `active:` branch so the label links to the editor with a source badge:

```javascript
 if(c&&c.detail){if(c.detail.indexOf('active:')===0){var k=s.call;
   if(k&&k.tgid){$('p25tg').innerHTML='<a href="/archive/talkgroups#tg='+encodeURIComponent(k.tgid)+'">'+esc(k.talkgroup||('TG '+k.tgid))+'</a>'+
     (k.label_source&&k.label_source!=='user'?' <span style="font-size:.7rem;border:1px solid #555;border-radius:4px;padding:0 .3rem;color:#aaa">'+esc(k.label_source)+'</span>':'')}
   else $('p25tg').textContent=c.detail.replace('active:','').trim()||'MOSWIN P25';
   $('p25sub').textContent='call in progress'}
```

(Confirm `esc` exists in `CAPTIONS_HTML`'s script — `grep -n "function esc" v2/scanner_api.py`; it is used by `renderXscript`.)

- [ ] **Step 4: Run the scanner tests**

Run: `cd /home/rgardner/projects/scanner/v2 && python3 -m unittest discover -s tests -v 2>&1 | tail -15`
Expected: all PASS.

- [ ] **Step 5: Commit (scanner repo)**

```bash
cd /home/rgardner/projects/scanner && git checkout -b feat/tg-labels
git add v2/scanner_api.py v2/tests/
git commit -m "scanner-api: hot-reload published talkgroup labels; label_source + encrypted on calls

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 12: Provisioning + docs

**Files:**
- Modify: `terraform/modules/scanner-compute/main.tf` (templatefile map, lines ~176-179)
- Modify: `terraform/modules/scanner-compute/provision-scanner.sh.tpl` (P25 archive section ~984-1060)
- Modify: `docs/superpowers/specs/2026-10-03-p25-talkgroup-labeling-design.md` (deviations), `README.md`, `CLAUDE.md`, `docs/session_notes.md`

- [ ] **Step 1: Add the new files to the templatefile map** (`main.tf`, after `p25_archive_html`):

```hcl
    moswin_inference_py     = file("${path.module}/moswin_inference.py")
    tg_overrides_py         = file("${path.module}/tg_overrides.py")
    tg_store_py             = file("${path.module}/tg_store.py")
    tg_activity_py          = file("${path.module}/tg_activity.py")
    rr_import_py            = file("${path.module}/rr_import.py")
    tg_export_py            = file("${path.module}/tg_export.py")
    tg_git_py               = file("${path.module}/tg_git.py")
    tg_http_py              = file("${path.module}/tg_http.py")
    tg_edit_js              = file("${path.module}/tg_edit.js")
    p25_talkgroups_html     = file("${path.module}/p25_talkgroups.html")
```

- [ ] **Step 2: Ship them + TSV symlink + secrets in the provisioner.** After the existing `cat > /opt/scanner-compute/p25_archive.html …` heredoc and before the `chmod 0755` line, add:

```bash
cat > /opt/scanner-compute/moswin_inference.py <<'TGINFEOF'
${moswin_inference_py}
TGINFEOF
cat > /opt/scanner-compute/tg_overrides.py <<'TGOVEOF'
${tg_overrides_py}
TGOVEOF
cat > /opt/scanner-compute/tg_store.py <<'TGSTEOF'
${tg_store_py}
TGSTEOF
cat > /opt/scanner-compute/tg_activity.py <<'TGACTEOF'
${tg_activity_py}
TGACTEOF
cat > /opt/scanner-compute/rr_import.py <<'TGRREOF'
${rr_import_py}
TGRREOF
cat > /opt/scanner-compute/tg_export.py <<'TGEXEOF'
${tg_export_py}
TGEXEOF
cat > /opt/scanner-compute/tg_git.py <<'TGGITEOF'
${tg_git_py}
TGGITEOF
cat > /opt/scanner-compute/tg_http.py <<'TGHTTPEOF'
${tg_http_py}
TGHTTPEOF
cat > /opt/scanner-compute/tg_edit.js <<'TGJSEOF'
${tg_edit_js}
TGJSEOF
cat > /opt/scanner-compute/p25_talkgroups.html <<'TGHTMLEOF'
${p25_talkgroups_html}
TGHTMLEOF
chown scanner:scanner /opt/scanner-compute/moswin_inference.py /opt/scanner-compute/tg_overrides.py \
  /opt/scanner-compute/tg_store.py /opt/scanner-compute/tg_activity.py /opt/scanner-compute/rr_import.py \
  /opt/scanner-compute/tg_export.py /opt/scanner-compute/tg_git.py /opt/scanner-compute/tg_http.py \
  /opt/scanner-compute/tg_edit.js /opt/scanner-compute/p25_talkgroups.html

# Talkgroup labels: p25-archive publishes the tags TSV (spec 2026-10-03). op25's
# trunk.tsv + scanner-api read /opt/scanner-compute/moswin-tgid-tags.tsv, so
# that path becomes a symlink to a scanner-writable file (temp+rename needs a
# writable DIRECTORY). The first move carries the hand labels across; p25-archive
# migrates them into talkgroup_overrides.csv on its first start.
if [ -f /opt/scanner-compute/moswin-tgid-tags.tsv ] && [ ! -L /opt/scanner-compute/moswin-tgid-tags.tsv ]; then
  mv /opt/scanner-compute/moswin-tgid-tags.tsv /var/lib/p25-archive/tgid-tags.tsv
fi
touch /var/lib/p25-archive/tgid-tags.tsv
chown scanner:scanner /var/lib/p25-archive/tgid-tags.tsv
ln -sfn /var/lib/p25-archive/tgid-tags.tsv /opt/scanner-compute/moswin-tgid-tags.tsv

# RadioReference creds (keep-if-absent; never committed). The app key is issued
# by RR separately from Premium; until it's filled in, CSV import still works.
if [ ! -f /etc/scanner-compute/rr.env ]; then
  cat > /etc/scanner-compute/rr.env <<'EOF'
# RadioReference web service (p25-archive talkgroup sync). Fill all three.
RR_USER=
RR_PASS=
RR_APP_KEY=
EOF
fi
chown scanner:scanner /etc/scanner-compute/rr.env
chmod 0600 /etc/scanner-compute/rr.env

# Deploy key for "Commit overrides to git" (branch talkgroup-overrides, never main).
# Generated once; add the .pub to GitHub (platform repo -> Deploy keys, WRITE).
if [ ! -f /etc/scanner-compute/p25-deploy_key ]; then
  ssh-keygen -q -t ed25519 -N "" -C "p25-archive@scanner-compute" -f /etc/scanner-compute/p25-deploy_key
  echo "    NEW deploy key - add to GitHub (write): $(cat /etc/scanner-compute/p25-deploy_key.pub)"
fi
chown scanner:scanner /etc/scanner-compute/p25-deploy_key /etc/scanner-compute/p25-deploy_key.pub
chmod 0600 /etc/scanner-compute/p25-deploy_key
install -d -o scanner -g scanner -m 0750 /var/lib/p25-archive/git
command -v git >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -q git
```

p25-archive must write the REAL path: `tg_store.publish_tsv` already calls `os.path.realpath`, so the default `TGID_TAGS=/opt/scanner-compute/moswin-tgid-tags.tsv` works through the symlink — no env change needed.

Also ensure the p25-archive unit can read scanner-api's events file: `EVENTS_PATH` defaults to `/var/lib/scanner-compute/call-events.jsonl` (scanner-owned, same user) — no change.

- [ ] **Step 3: Validate**

```bash
cd /home/rgardner/projects/platform && rsync -az terraform tools docs deploy@192.168.6.163:/home/deploy/platform/ \
 && ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform validate'
grep -c "TGINFEOF\|TGHTMLEOF" terraform/modules/scanner-compute/provision-scanner.sh.tpl   # expect 4
for d in TGINFEOF TGOVEOF TGSTEOF TGACTEOF TGRREOF TGEXEOF TGGITEOF TGHTTPEOF TGJSEOF TGHTMLEOF; do
  grep -l "$d" terraform/modules/scanner-compute/*.py terraform/modules/scanner-compute/*.js terraform/modules/scanner-compute/*.html 2>/dev/null; done   # expect no output
```

Expected: `Success! The configuration is valid.`; no delimiter collisions.

- [ ] **Step 4: Amend the spec for the deviations made in this plan** (edit `docs/superpowers/specs/2026-10-03-p25-talkgroup-labeling-design.md`):
  - Tags TSV: "chowns the TSV" → "moves it to `/var/lib/p25-archive/tgid-tags.tsv` and symlinks the old path (temp+rename needs a writable directory)".
  - TSV publish: "debounced (2 s)" → "synchronous after each change (a few hundred lines; no debounce needed)".
  - `alpha_tag`: "≤ 16 chars (validated on save)" → "hard max 32; UI counter warns above RR's 16 (migrated hand labels exceed 16)".
  - Lane hit-testing: drop "moves from mouseup to pointer events" — mobile browsers synthesize mouse events for taps; the popover covers phone use.
  - RR sync: "One request per sync" → "four requests per sync (categories, talkgroups, tags; zip→county→sid only on first run, then cached)".
  - Accept: note accepted inference becomes confidence 60 with the `?` stripped; accepted RR becomes 100.
  - Encryption: record Task 11 Step 1's finding.

- [ ] **Step 5: README labeling workflow.** Append to `README.md`:

```markdown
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
   `/var/lib/p25-archive/talkgroup_overrides.csv` and reach the live scanner within seconds.
4. **Export** — *diff vs RR* CSV = your labels RR lacks or disagrees with, with evidence.
5. **Submit** — paste into an RR database submission / the MOSWIN forum thread, then
   *mark as submitted*. *Commit overrides to git* pushes the CSVs to branch
   `talkgroup-overrides` (merge when you like).
```

- [ ] **Step 6: CLAUDE.md + session notes.** Add a dated bullet at the top of CLAUDE.md "Current state" summarizing: talkgroup labeling live at `ems.rg2.io/archive/talkgroups`; TSV is now a symlink to `/var/lib/p25-archive/tgid-tags.tsv` and is GENERATED (edit labels in the UI or `talkgroup_overrides.csv`, never the TSV); rr.env + p25-deploy_key on .83; branch `talkgroup-overrides`. Add the same to `docs/session_notes.md`.

- [ ] **Step 7: Run all platform module tests once more, then commit**

```bash
cd terraform/modules/scanner-compute && python3 -m unittest discover -s tests 2>&1 | tail -3 && cd -
git add terraform/modules/scanner-compute/main.tf terraform/modules/scanner-compute/provision-scanner.sh.tpl docs README.md CLAUDE.md
git commit -m "scanner-compute: provision talkgroup labeling (files, TSV symlink, rr.env, deploy key) + docs

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 13: Deploy + verify (gated — confirm with the user before each live step)

- [ ] **Step 1: Back up live state on .83** (no changes yet):

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 \
 'cp -a /opt/scanner-compute/moswin-tgid-tags.tsv /opt/scanner-compute/moswin-tgid-tags.tsv.pre-tglabels; \
  python3 -c \"import sqlite3;s=sqlite3.connect(\\\"/var/lib/p25-archive/archive.db\\\");d=sqlite3.connect(\\\"/var/lib/p25-archive/archive.db.pre-tglabels\\\");s.backup(d)\"; ls -la /var/lib/p25-archive/*.pre-tglabels /opt/scanner-compute/*.pre-tglabels'"
```

- [ ] **Step 2: Apply platform** (ask first): sync tree, `terraform plan -target=module.scanner_compute`, show the plan, then `terraform taint 'module.scanner_compute.null_resource.provision' && terraform apply -target=module.scanner_compute`. Capture the printed deploy-key `.pub` line.

- [ ] **Step 3: Verify p25-archive**

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 \
 'systemctl is-active p25-archive p25-recorder; journalctl -u p25-archive --since -5min | grep -E \"tg:|migrated|first heard|mismatch\" | head -20; \
  ls -la /opt/scanner-compute/moswin-tgid-tags.tsv; head -5 /var/lib/p25-archive/tgid-tags.tsv; cat /var/lib/p25-archive/talkgroup_overrides.csv; \
  curl -s 127.0.0.1:8083/api/archive/talkgroups/list?view=unknown | python3 -c \"import sys,json;[print(r[\\\"tgid\\\"],r[\\\"label\\\"],r[\\\"source\\\"],r[\\\"hits\\\"],r[\\\"mismatch\\\"]) for r in json.load(sys.stdin)[\\\"rows\\\"][:10]]\"'"
```

Expected: both active; "migrated 8 hand label(s)"; symlink present; overrides CSV with 8 rows; unknown list led by 4241 with ~hundreds of hits.

- [ ] **Step 4: Deploy scanner-api** (ask first): on .83, `git -C <scanner checkout> fetch && checkout feat/tg-labels` + the repo's deploy for `scanner_api.py` (per CLAUDE.md: provisioner copies scanner_api.py from the scanner checkout — confirm the exact path with `grep -n scanner_api provision-scanner.sh.tpl` first), `systemctl restart scanner-api`. Verify:

```bash
curl -s https://ems.rg2.io/api/status | python3 -m json.tool | grep -A6 '"call"'
```

Expected during a call: `label_source` present. Then on the phone: label a TG in `/archive/talkgroups`, confirm the live panel shows it on that TG's next call and the timeline lane renames.

- [ ] **Step 5: Deploy key** — user adds the printed `.pub` to GitHub (platform repo → Settings → Deploy keys → allow write). Then Export tab → *Commit overrides to git*; verify `git fetch origin talkgroup-overrides && git show origin/talkgroup-overrides:terraform/registry/talkgroup_overrides.csv`.

- [ ] **Step 6: RR (when the app key arrives)** — fill `/etc/scanner-compute/rr.env`, Export → *Sync now*. If it fails, read `rr_last_error` on the Export tab and fix `rr_import.py` element names against RR's WSDL (`https://api.radioreference.com/soap2/?wsdl`), add a fixture from the real response to `tests/test_rr_import.py`, re-run tests, re-provision.

- [ ] **Step 7: Rollback (only if needed):** restore `moswin-tgid-tags.tsv.pre-tglabels` over the symlink (`rm` the link, `cp` the backup), `git checkout main` the platform module + re-apply, scanner-api back to `main` + restart. The new tables can stay.

- [ ] **Step 8: Finish** — use superpowers:finishing-a-development-branch for both repos (PRs: platform `feat/p25-talkgroup-labeling`, scanner `feat/tg-labels`); update memory `discone-nwr-tonight.md`/a new `p25-talkgroup-labeling` memory with the live state.
