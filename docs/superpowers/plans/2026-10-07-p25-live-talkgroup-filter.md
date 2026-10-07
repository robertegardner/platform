# P25 Live Talkgroup Filter Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the user keep a live listen on only chosen P25 talkgroups (or mute unwanted ones) from the ems.rg2.io P25 panel, in a browser (call-by-call player) and on GUI-less players (`/ems-filtered.mp3`).

**Architecture:** One shared filter file (`/var/lib/p25-archive/live_filter.json`, module `live_filter.py`). Phase A: p25-archive serves `GET/POST /api/archive/filter` and `GET /api/archive/live`; the scanner-api P25 panel gains a Live | Filtered switch, a call-by-call clip player, and a filter drawer. Phase B: p25-recorder gains an independent second sink — a fixed 2 s delay line that decides each frame at emit time — sending to :23462/3, published by a new liquidsoap unit `ems-filtered.service` as `/ems-filtered.mp3`.

**Tech Stack:** Python 3 stdlib (unittest, http.server, sqlite3), vanilla JS inline in `CAPTIONS_HTML`, node (for JS unit checks), liquidsoap 2.2.4, systemd, Terraform `templatefile` provisioning.

**Spec:** `docs/superpowers/specs/2026-10-07-p25-live-talkgroup-filter-design.md`

## Global Constraints

- Two repos, same branch name `feat/p25-live-tg-filter` in each: **platform** (`~/projects/platform`, already on the branch) and **scanner** (`~/projects/scanner`, create from `main`).
- Platform tests: `cd ~/projects/platform/terraform/modules/scanner-compute && python3 -m unittest discover -s tests`. Scanner tests: `cd ~/projects/scanner/v2 && python3 -m unittest discover -s tests`.
- Filter file schema exactly: `{"default": "play"|"mute", "tg": {"<tgid>": "play"|"mute"}, "updated": <epoch float>}`; tgid 1–65535 decimal; ≤ 2000 entries; missing/corrupt → play-all, never an error to the listener.
- Live forwarding to liquidsoap (:23460/1) must never wait on the filter path or the archive (existing p25-recorder rule).
- Filtered stream: output ports **23462/23463**, delay **`P25FILT_DELAY_SEC` default 2.0**, env `P25FILT_ENABLE` (default true), `P25FILT_OUT_PORT`, `P25FILT_PATH`.
- `/api/archive/live` window = **300 s**; browser skips ahead when the queue head is **> 120 s** old; poll every **1.5 s**; drawer saves debounced **500 ms**.
- Mount `/ems-filtered.mp3`, name `MOSWIN Filtered`; `ems-filtered.liq` is keep-if-absent; service uses `systemctl enable` + `systemctl restart` (never `enable --now`).
- p25-archive POSTs must go through scanner-api's existing `/api/archive/*` proxy (write guard). The proxy has no PUT — use POST.
- Never `terraform fmt -recursive`. Never `rsync --delete` the terraform tree. Deploy with `-target=module.scanner_compute` only (pi-acquisition / pi_wxsat must NOT be applied while AIS/Meteor are paused).
- Subagents `git add` files by explicit path; never commit the user's untracked `logs/`.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`.

## Review Focus

1. **Client `after` beyond the DB's max id** (DB recreated, or a stale tab) — `/live` must resync to the current max id instead of returning nothing forever. Test in Task 2.
2. **Talkgroup id arrives as a string** (`/api/status` gives `"tgid": "4237"`) — the recorder's delay line must still match an int-keyed filter. Test in Task 5.
3. **Filter file deleted or garbled while the recorder runs** — Watcher must fall back to play-all without raising. Test in Task 1.
4. **A clip 404s or fails to decode (pruned/partial)** — the browser player must skip to the next call, not stall. Static check in Task 4 (`'error'` handler calls `fNext`).
5. **Filtered-copy queue full / filter thread stuck** — live forwarding still delivers every datagram in order. Test in Task 5.

---

## Phase A — shared filter + browser call-by-call player

### Task 1: `live_filter.py` — the shared filter module

**Files:**
- Create: `terraform/modules/scanner-compute/live_filter.py`
- Test: `terraform/modules/scanner-compute/tests/test_live_filter.py`

**Interfaces:**
- Produces:
  - `class FilterError(ValueError)`
  - `class Filter(default="play", tg=None, updated=None)` with attrs `default: str`, `tg: dict[int, str]`, `updated: float|None`; `allows(tgid) -> bool` (accepts int, numeric str, or None); `to_dict() -> dict` (tg keys as str, sorted).
  - `validate(d: dict) -> Filter` (raises `FilterError`)
  - `load(path) -> Filter` (missing/corrupt → `Filter()`)
  - `save(path, filt: Filter, now=None) -> Filter` (atomic; stamps `updated`)
  - `class Watcher(path, period=1.0, clock=time.monotonic)` with `current() -> Filter`

- [ ] **Step 1: Write the failing tests**

```python
"""live_filter: the shared live talkgroup filter (spec 2026-10-07).
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import live_filter as lf  # noqa: E402


class AllowsTest(unittest.TestCase):
    def test_default_play_with_mute_override(self):
        f = lf.Filter("play", {5: "mute"})
        self.assertFalse(f.allows(5))
        self.assertTrue(f.allows(6))

    def test_default_mute_with_play_override(self):
        f = lf.Filter("mute", {5: "play"})
        self.assertTrue(f.allows(5))
        self.assertFalse(f.allows(6))

    def test_untagged_follows_default(self):
        self.assertTrue(lf.Filter("play").allows(None))
        self.assertFalse(lf.Filter("mute").allows(None))

    def test_string_tgid_matches_int_key(self):
        self.assertFalse(lf.Filter("play", {4237: "mute"}).allows("4237"))

    def test_garbage_tgid_treated_as_untagged(self):
        self.assertFalse(lf.Filter("mute").allows("abc"))


class ValidateTest(unittest.TestCase):
    def test_round_trip(self):
        f = lf.validate({"default": "mute", "tg": {"4237": "play", "12": "mute"}})
        self.assertEqual(f.default, "mute")
        self.assertEqual(f.tg, {4237: "play", 12: "mute"})
        self.assertEqual(f.to_dict()["tg"], {"12": "mute", "4237": "play"})

    def test_rejects(self):
        bad = [None, [], {"default": "loud"}, {"tg": []}, {"tg": {"0": "play"}},
               {"tg": {"65536": "play"}}, {"tg": {"x": "play"}}, {"tg": {"5": "on"}},
               {"tg": {str(i): "play" for i in range(1, 2002)}}]
        for d in bad:
            with self.assertRaises(lf.FilterError, msg=repr(d)[:60]):
                lf.validate(d)

    def test_missing_fields_default(self):
        f = lf.validate({})
        self.assertEqual((f.default, f.tg), ("play", {}))


class FileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "live_filter.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_file_is_play_all(self):
        f = lf.load(self.path)
        self.assertEqual((f.default, f.tg), ("play", {}))

    def test_corrupt_file_is_play_all(self):
        self.path.write_text("{nope")
        self.assertTrue(lf.load(self.path).allows(1))

    def test_save_is_atomic_and_stamped(self):
        lf.save(self.path, lf.Filter("mute", {7: "play"}), now=123.0)
        d = json.loads(self.path.read_text())
        self.assertEqual(d, {"default": "mute", "tg": {"7": "play"}, "updated": 123.0})
        self.assertEqual(os.listdir(self.tmp.name), ["live_filter.json"])   # no temp left
        self.assertEqual(lf.load(self.path).tg, {7: "play"})


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "live_filter.json"
        self.t = [0.0]
        self.w = lf.Watcher(self.path, period=1.0, clock=lambda: self.t[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_reloads_after_change_and_period(self):
        self.assertTrue(self.w.current().allows(5))
        lf.save(self.path, lf.Filter("play", {5: "mute"}))
        self.assertTrue(self.w.current().allows(5))        # within period: cached
        self.t[0] = 1.5
        self.assertFalse(self.w.current().allows(5))

    def test_deleted_or_garbled_file_falls_back_to_play_all(self):
        lf.save(self.path, lf.Filter("mute"))
        self.t[0] = 1.0
        self.assertFalse(self.w.current().allows(5))
        self.path.write_text("garbage")
        self.t[0] = 2.0
        self.assertTrue(self.w.current().allows(5))
        self.path.unlink()
        self.t[0] = 3.0
        self.assertTrue(self.w.current().allows(5))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify failure**

Run: `cd ~/projects/platform/terraform/modules/scanner-compute && python3 -m unittest tests.test_live_filter -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'live_filter'`

- [ ] **Step 3: Implement**

```python
#!/usr/bin/env python3
"""Shared live talkgroup filter (spec 2026-10-07): ONE server-side play/mute
filter, read by p25-archive (/api/archive/filter + /live — the ems.rg2.io
call-by-call player) and p25-recorder (the /ems-filtered.mp3 delay line).
platform-managed — terraform re-apply rewrites it.

File (P25FILT_PATH, default /var/lib/p25-archive/live_filter.json):
  {"default": "play"|"mute", "tg": {"<tgid>": "play"|"mute"}, "updated": ts}
`default` covers unlisted AND untagged talkgroups. A missing or corrupt file
means play-all — never an error to a listener.
"""
import json
import os
import re
import tempfile
import time
from pathlib import Path

MAX_ENTRIES = 2000
STATES = ("play", "mute")
_TGID = re.compile(r"^[1-9][0-9]{0,4}$", re.ASCII)


class FilterError(ValueError):
    pass


def _tgid(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


class Filter:
    __slots__ = ("default", "tg", "updated")

    def __init__(self, default="play", tg=None, updated=None):
        self.default, self.tg, self.updated = default, dict(tg or {}), updated

    def allows(self, tgid):
        t = _tgid(tgid)
        state = self.tg.get(t) if t is not None else None
        return (state or self.default) == "play"

    def to_dict(self):
        return {"default": self.default,
                "tg": {str(k): v for k, v in sorted(self.tg.items())},
                "updated": self.updated}


def validate(d):
    """JSON object -> Filter, or raise FilterError."""
    if not isinstance(d, dict):
        raise FilterError("filter must be a JSON object")
    default = d.get("default", "play")
    if default not in STATES:
        raise FilterError("default must be play or mute")
    raw = d.get("tg") or {}
    if not isinstance(raw, dict):
        raise FilterError("tg must be an object")
    if len(raw) > MAX_ENTRIES:
        raise FilterError(f"at most {MAX_ENTRIES} talkgroups")
    tg = {}
    for k, v in raw.items():
        k = str(k).strip()
        if not _TGID.match(k) or int(k) > 65535:
            raise FilterError(f"bad talkgroup id {k[:12]!r}")
        if v not in STATES:
            raise FilterError(f"talkgroup {k}: state must be play or mute")
        tg[int(k)] = v
    upd = d.get("updated")
    return Filter(default, tg, float(upd) if isinstance(upd, (int, float)) else None)


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return validate(json.load(f))
    except FileNotFoundError:
        return Filter()
    except (OSError, ValueError) as e:          # JSONDecodeError + FilterError are ValueErrors
        print(f"live_filter: {path}: {e} - treating as play-all", flush=True)
        return Filter()


def save(path, filt, now=None):
    """Atomic temp+rename in the same dir; stamps `updated`. -> filt."""
    filt.updated = time.time() if now is None else now
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".live_filter.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(filt.to_dict(), f, indent=1)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return filt


class Watcher:
    """Hot-loop reader: stat at most every `period` s; reload on any
    mtime/size/inode change (save() renames, so the inode always changes)."""

    def __init__(self, path, period=1.0, clock=time.monotonic):
        self.path, self.period, self.clock = Path(path), period, clock
        self._next, self._key, self._f = float("-inf"), None, Filter()

    def current(self):
        now = self.clock()
        if now >= self._next:
            self._next = now + self.period
            try:
                st = self.path.stat()
                key = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                key = None
            if key != self._key:
                self._key = key
                self._f = load(self.path) if key else Filter()
        return self._f
```

- [ ] **Step 4: Run to verify pass**

Run: `python3 -m unittest tests.test_live_filter -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
cd ~/projects/platform
git add terraform/modules/scanner-compute/live_filter.py terraform/modules/scanner-compute/tests/test_live_filter.py
git commit -m "scanner-compute: live_filter.py — shared P25 live talkgroup filter

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: p25-archive endpoints — `/api/archive/filter` + `/api/archive/live`

**Files:**
- Modify: `terraform/modules/scanner-compute/p25_db.py` (add 3 functions after `calls_between`)
- Modify: `terraform/modules/scanner-compute/p25_archive.py` (imports, constants, `Cfg`, two payload functions, `do_GET`, `do_POST`, module docstring)
- Test: `terraform/modules/scanner-compute/tests/test_live_filter_http.py`

**Interfaces:**
- Consumes: `live_filter.load/validate/save/FilterError` (Task 1).
- Produces (HTTP, consumed by Task 4's UI):
  - `GET /api/archive/filter` → `{"default", "tg": {"<id>": state}, "updated", "talkgroups": [{"tgid": int, "label": str, "group": str, "last_heard": float|null, "calls_24h": int, "state": "play"|"mute"|null}, ...]}` sorted by `last_heard` desc (nulls last).
  - `POST /api/archive/filter` body `{"default", "tg"}` → 200 saved filter dict | 400 `{"error"}` | 500.
  - `GET /api/archive/live[?after=<id>]` → `{"calls": [{"id", "start_ts", "duration", "tgid", "label", "url"}], "last_id": int}`.
  - `p25_db.calls_after(conn, after_id, since_ts, limit=200) -> list[dict]`, `p25_db.max_call_id(conn) -> int`, `p25_db.tg_recent(conn, since_ts, day_ts) -> {tgid: {"last_heard", "calls_24h"}}`.
  - `Cfg(..., filter_path=None)` → `cfg.filter_path: Path` (default `<base>/live_filter.json`).

- [ ] **Step 1: Write the failing tests**

```python
"""p25_archive live-filter endpoints: /api/archive/filter + /api/archive/live.
Run: python3 -m unittest discover -s tests   (from the scanner-compute module dir)"""
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import live_filter  # noqa: E402
import p25_archive as pa  # noqa: E402
import p25_db  # noqa: E402


class LiveFilterHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        html = base / "page.html"
        html.write_text("<!doctype html>")
        tags = base / "tags.tsv"
        tags.write_text("4237\tSheriff / Law Disp (Police)\n")
        self.cfg = pa.Cfg(base, str(base / "a.db"), base / "hist.jsonl", tags, html, infer=False)
        self.srv = pa.make_server(self.cfg, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.conn = p25_db.connect(self.cfg.db_path)
        self.clip = base / "c.mp3"
        self.clip.write_bytes(b"\xff" * 64)

    def tearDown(self):
        self.conn.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def add(self, tgid, age, talkgroup=None):
        now = time.time()
        return p25_db.insert_call(self.conn, now - age, now - age + 2, 2.0, tgid, talkgroup,
                                  None, str(self.clip))

    def req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.url + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    # ---- /filter ----
    def test_filter_default_when_no_file(self):
        code, d = self.req("GET", "/api/archive/filter")
        self.assertEqual(code, 200)
        self.assertEqual((d["default"], d["tg"]), ("play", {}))
        self.assertEqual(d["talkgroups"], [])

    def test_filter_post_round_trip_and_talkgroup_rows(self):
        self.add(4237, 60, "Sheriff / Law Disp (Police)")
        self.add(4237, 30, "Sheriff / Law Disp (Police)")
        self.add(5000, 3 * 86400)                       # heard 3 days ago
        code, d = self.req("POST", "/api/archive/filter",
                           {"default": "mute", "tg": {"4237": "play", "999": "mute"}})
        self.assertEqual(code, 200)
        self.assertIsInstance(d["updated"], float)
        code, d = self.req("GET", "/api/archive/filter")
        self.assertEqual(d["default"], "mute")
        rows = {r["tgid"]: r for r in d["talkgroups"]}
        self.assertEqual(set(rows), {4237, 5000, 999})  # heard in 7 d + listed
        self.assertEqual(rows[4237]["calls_24h"], 2)
        self.assertEqual(rows[4237]["state"], "play")
        self.assertEqual(rows[5000]["calls_24h"], 0)
        self.assertIsNone(rows[5000]["state"])
        self.assertIsNone(rows[999]["last_heard"])
        self.assertEqual(rows[4237]["group"], "police")
        self.assertEqual([r["tgid"] for r in d["talkgroups"]], [4237, 5000, 999])

    def test_filter_post_rejects_bad_body(self):
        for body in ({"default": "loud"}, {"tg": {"abc": "play"}}, ["x"]):
            code, d = self.req("POST", "/api/archive/filter", body)
            self.assertEqual(code, 400, body)
            self.assertIn("error", d)
        self.assertFalse(self.cfg.filter_path.exists())

    # ---- /live ----
    def test_live_without_after_returns_only_last_id(self):
        cid = self.add(4237, 10)
        code, d = self.req("GET", "/api/archive/live")
        self.assertEqual((code, d["calls"], d["last_id"]), (200, [], cid))

    def test_live_pages_by_after_and_applies_filter(self):
        a = self.add(4237, 20, "Sheriff / Law Disp (Police)")
        live_filter.save(self.cfg.filter_path, live_filter.Filter("play", {5000: "mute"}))
        b = self.add(5000, 15)
        c = self.add(None, 10)                          # untagged -> default (play)
        code, d = self.req("GET", f"/api/archive/live?after={a - 1}")
        self.assertEqual([x["id"] for x in d["calls"]], [a, c])
        self.assertEqual(d["last_id"], c)
        self.assertEqual(d["calls"][0]["url"], f"/api/archive/clip/{a}")
        self.assertEqual(d["calls"][0]["label"], "Sheriff / Law Disp")   # resolved (tags TSV migrated to a user label)
        code, d = self.req("GET", f"/api/archive/live?after={c}")
        self.assertEqual((d["calls"], d["last_id"]), ([], c))
        self.assertTrue(b)

    def test_live_untagged_muted_when_default_mute(self):
        a = self.add(None, 10)
        live_filter.save(self.cfg.filter_path, live_filter.Filter("mute", {}))
        code, d = self.req("GET", f"/api/archive/live?after={a - 1}")
        self.assertEqual((d["calls"], d["last_id"]), ([], a))

    def test_live_window_excludes_old_calls(self):
        old = self.add(4237, 400)
        new = self.add(4237, 5)
        code, d = self.req("GET", f"/api/archive/live?after={old - 1}")
        self.assertEqual([x["id"] for x in d["calls"]], [new])

    def test_live_after_beyond_max_resyncs(self):
        cid = self.add(4237, 5)
        code, d = self.req("GET", f"/api/archive/live?after={cid + 500}")
        self.assertEqual((d["calls"], d["last_id"]), ([], cid))

    def test_live_bad_after_treated_as_fresh(self):
        cid = self.add(4237, 5)
        code, d = self.req("GET", "/api/archive/live?after=abc")
        self.assertEqual((code, d["calls"], d["last_id"]), (200, [], cid))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest tests.test_live_filter_http -v`
Expected: FAIL — routes missing (`/api/archive/filter` and `/live` return 404 → `KeyError`s) and `AttributeError: 'Cfg' object has no attribute 'filter_path'`.

- [ ] **Step 3: Add the DB helpers** — in `p25_db.py`, directly after `calls_between`:

```python
def calls_after(conn, after_id, since_ts, limit=200):
    """Calls with id > after_id that started at/after since_ts, in id (= close) order."""
    return _rows(conn.execute(
        f"SELECT {_cols()} FROM calls WHERE id > ? AND start_ts >= ? ORDER BY id LIMIT ?",
        (after_id, since_ts, limit)))


def max_call_id(conn):
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM calls").fetchone()[0]


def tg_recent(conn, since_ts, day_ts):
    """tgid -> {last_heard, calls_24h} over tagged calls since since_ts."""
    cur = conn.execute(
        "SELECT tgid, MAX(start_ts), SUM(start_ts >= ?) FROM calls"
        " WHERE start_ts >= ? AND tgid IS NOT NULL GROUP BY tgid", (day_ts, since_ts))
    return {r[0]: {"last_heard": r[1], "calls_24h": int(r[2] or 0)} for r in cur}
```

- [ ] **Step 4: Wire p25_archive.py**

1. Imports — add beside the other local imports (alphabetical with the block): `import live_filter  # noqa: E402`
2. Constants — after `CONT_RE = ...`:

```python
FILTER_PATH = os.environ.get("P25FILT_PATH")             # default: <base>/live_filter.json
LIVE_WINDOW_SEC = 300            # /api/archive/live never reaches further back
```

3. `Cfg.__init__` — add parameter `filter_path=None` at the end of the signature and, after `self.git = ...`:

```python
        self.filter_path = Path(filter_path) if filter_path else self.base / "live_filter.json"
```

   and in `main()` where `Cfg(...)` is constructed, pass `filter_path=FILTER_PATH`.

4. New functions — directly above `class Cfg:` (in the `# ---- HTTP` section):

```python
def filter_payload(conn, cfg, now):
    """The live filter + every talkgroup worth showing in the drawer: listed in
    the filter or heard in the last 7 days, newest-heard first."""
    filt = live_filter.load(cfg.filter_path)
    recent = p25_db.tg_recent(conn, now - 7 * 86400, now - 86400)
    res = cfg.store(conn).resolve_all()
    rows = []
    for t in set(filt.tg) | set(recent):
        r = res.get(t) or tg_store.resolve(t, infer=cfg.infer)
        a = recent.get(t, {})
        rows.append({"tgid": t, "label": r["label"], "group": r["group"],
                     "last_heard": a.get("last_heard"), "calls_24h": a.get("calls_24h", 0),
                     "state": filt.tg.get(t)})
    rows.sort(key=lambda x: (x["last_heard"] is None, -(x["last_heard"] or 0), x["tgid"]))
    d = filt.to_dict()
    d["talkgroups"] = rows
    return d


def live_payload(conn, cfg, after, now):
    """New finished calls for the call-by-call player. after=None (fresh player)
    or an id past the end (DB recreated / stale tab) -> just the resync point."""
    top = p25_db.max_call_id(conn)
    if after is None or after > top:
        return {"calls": [], "last_id": top}
    rows = p25_db.calls_after(conn, after, now - LIVE_WINDOW_SEC)
    filt = live_filter.load(cfg.filter_path)
    keep = [c for c in rows if filt.allows(c["tgid"])]
    res = cfg.store(conn).resolve_all() if keep else {}
    out = []
    for c in keep:
        lr = res.get(c["tgid"]) if c["tgid"] is not None else None
        out.append({"id": c["id"], "start_ts": c["start_ts"], "duration": c["duration"],
                    "tgid": c["tgid"],
                    "label": lr["label"] if lr else (c["talkgroup"] or "unknown talkgroup"),
                    "url": f"/api/archive/clip/{c['id']}"})
    return {"calls": out, "last_id": rows[-1]["id"] if rows else after}
```

5. `do_GET` — inside the inner `try:`, immediately BEFORE `if tg_http.handle_get(self, cfg, r, q, conn, now):`:

```python
                if r == "filter":
                    return self._json(200, filter_payload(conn, cfg, now))
                if r == "live":
                    a = q.get("after", [""])[0]
                    after = int(a) if re.fullmatch(r"\d+", a, re.ASCII) else None
                    return self._json(200, live_payload(conn, cfg, after, now))
```

6. `do_POST` — immediately after `path = urlparse(self.path).path`, BEFORE `if tg_http.handle_post(...)`:

```python
        if path == "/api/archive/filter":
            try:
                filt = live_filter.validate(self._body())
            except live_filter.FilterError as e:
                return self._json(400, {"error": str(e)})
            try:
                live_filter.save(cfg.filter_path, filt)
            except OSError as e:
                log(f"filter save failed: {e}")
                return self._json(500, {"error": "filter save failed"})
            return self._json(200, filt.to_dict())
```

7. Module docstring — add under the data listing: `  live_filter.json                shared live talkgroup filter (live_filter.py)`.

- [ ] **Step 5: Run the new tests, then the whole suite**

Run: `python3 -m unittest tests.test_live_filter_http -v && python3 -m unittest discover -s tests`
Expected: all PASS (existing suite unchanged).

- [ ] **Step 6: Commit**

```bash
cd ~/projects/platform
git add terraform/modules/scanner-compute/p25_db.py terraform/modules/scanner-compute/p25_archive.py terraform/modules/scanner-compute/tests/test_live_filter_http.py
git commit -m "p25-archive: /api/archive/filter + /api/archive/live (shared live talkgroup filter)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: Ship `live_filter.py` via the provisioner + deploy Phase A backend

**Files:**
- Modify: `terraform/modules/scanner-compute/main.tf` (templatefile map, beside `p25_archive_py`)
- Modify: `terraform/modules/scanner-compute/provision-scanner.sh.tpl` (P25 archive section, after the `p25_archive.py` heredoc; and the `chown` at the end of that block)

**Interfaces:**
- Consumes: `live_filter.py` (Task 1), p25-archive routes (Task 2).
- Produces: `/opt/scanner-compute/live_filter.py` on .83, owned `scanner`; live endpoints at `http://127.0.0.1:8083/api/archive/{filter,live}` and via `https://ems.rg2.io/api/archive/...`.

- [ ] **Step 1: main.tf** — add after `p25_archive_py = file("${path.module}/p25_archive.py")`:

```hcl
    live_filter_py          = file("${path.module}/live_filter.py")
```

- [ ] **Step 2: provision-scanner.sh.tpl** — after the `P25ARCHEOF` heredoc block add:

```bash
cat > /opt/scanner-compute/live_filter.py <<'LIVEFILTEOF'
${live_filter_py}
LIVEFILTEOF
```

and extend the existing line `chown scanner:scanner /opt/scanner-compute/p25_db.py /opt/scanner-compute/p25_recorder.py \` block so it reads:

```bash
chown scanner:scanner /opt/scanner-compute/p25_db.py /opt/scanner-compute/p25_recorder.py \
  /opt/scanner-compute/p25_archive.py /opt/scanner-compute/p25_archive.html \
  /opt/scanner-compute/live_filter.py
```

Also add to the keep-if-absent `p25-archive.env` heredoc (new installs only), after `#P25REC_MIN_SEC=0.5`:

```
#P25FILT_PATH=/var/lib/p25-archive/live_filter.json
#P25FILT_ENABLE=true
#P25FILT_DELAY_SEC=2.0
```

- [ ] **Step 3: Validate** (platform rule: ship then validate on thebeast)

```bash
cd ~/projects/platform
rsync -az terraform tools docs deploy@192.168.6.163:/home/deploy/platform/
ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform validate'
```
Expected: `Success! The configuration is valid.`

- [ ] **Step 4: Commit**

```bash
git add terraform/modules/scanner-compute/main.tf terraform/modules/scanner-compute/provision-scanner.sh.tpl
git commit -m "scanner-compute: ship live_filter.py

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

- [ ] **Step 5: Deploy (OPS — confirm with the user first; restarts p25-recorder ⇒ a ~2 s /ems.mp3 blip)**

```bash
ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform taint module.scanner_compute.null_resource.provision && terraform plan -target=module.scanner_compute -no-color | tail -5'
```
Expected plan: exactly `1 to add, 0 to change, 1 to destroy` (the provision null_resource). If anything else appears, STOP and report. Then:

```bash
ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform apply -target=module.scanner_compute -auto-approve -no-color 2>&1 | tail -25'
```

- [ ] **Step 6: Verify live**

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 'systemctl is-active p25-archive p25-recorder ems-stream; curl -s 127.0.0.1:8083/api/archive/filter | head -c 400; echo; curl -s 127.0.0.1:8083/api/archive/live'"
```
Expected: three `active`; filter JSON with `"default": "play"` and a non-empty `talkgroups` list; live → `{"calls": [], "last_id": <N>}`.

---

### Task 4: P25 panel — Live | Filtered switch, call-by-call player, filter drawer (scanner repo)

**Files:**
- Modify: `~/projects/scanner/v2/scanner_api.py` (`CAPTIONS_HTML` only: CSS, P25 panel markup, script)
- Test: `~/projects/scanner/v2/tests/test_filtered_ui.py`

**Interfaces:**
- Consumes: Task 2 HTTP contract; `GET /api/whoami` → `{"admin": bool, ...}` (existing).
- Produces: JS `FQ` object between `/*FQ-BEGIN*/` and `/*FQ-END*/` markers: `FQ.allows(filter, tgid) -> bool`, `FQ.label(filter) -> str`, `FQ.merge(queue, calls, seen, nowSec, maxLag) -> {queue, skipped}`, `FQ.groups(rows) -> [{group, rows}]`, `FQ.setGroup(filter, rows, state) -> {default, tg}`. Element ids `src-live`, `src-filt`, `fpanel`, `faudio`, `fplay`, `fnow`, `fstat`, `fbtn`, `fdrawer`, `flist`, `fnote`, `faddtg`, `faddbtn` (Task 7 adds to these).

- [ ] **Step 1: Branch the scanner repo**

```bash
cd ~/projects/scanner && git checkout main && git pull --ff-only && git checkout -b feat/p25-live-tg-filter
```

- [ ] **Step 2: Write the failing tests** — `v2/tests/test_filtered_ui.py`:

```python
"""ems.rg2.io P25 panel: Live | Filtered switch, call-by-call player, filter
drawer. The pure FQ helpers are run under node (skipped if node is absent)."""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import scanner_api as sa  # noqa: E402

HTML = sa.CAPTIONS_HTML


def run_js(expr):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    m = re.search(r"/\*FQ-BEGIN\*/(.*?)/\*FQ-END\*/", HTML, re.S)
    src = m.group(1) + "\nprocess.stdout.write(JSON.stringify(" + expr + "));"
    out = subprocess.run([node, "-e", src], capture_output=True, text=True, timeout=10)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


class MarkupTest(unittest.TestCase):
    def test_elements_and_endpoints_present(self):
        for s in ('id="src-live"', 'id="src-filt"', 'id="fpanel"', 'id="faudio"',
                  'id="fplay"', 'id="fnow"', 'id="fstat"', 'id="fbtn"', 'id="fdrawer"',
                  'id="flist"', 'id="fnote"', 'id="faddtg"', 'id="faddbtn"',
                  "'/api/archive/live", "'/api/archive/filter'", "'/api/whoami'",
                  "/*FQ-BEGIN*/", "/*FQ-END*/"):
            self.assertIn(s, HTML, s)

    def test_filtered_audio_joins_pause_others(self):
        self.assertIn("['noaaaudio','p25audio','faudio','audio']", HTML)

    def test_clip_error_skips_to_next(self):
        self.assertRegex(HTML, r"faudio'\)\.addEventListener\('error',function\(\)\{[^}]*fNext\(\)")

    def test_filter_saved_with_post_json(self):
        self.assertIn("fetch('/api/archive/filter',{method:'POST',headers:{'Content-Type':'application/json'}", HTML)

    def test_no_python_format_braces_broken(self):
        self.assertNotIn("{{", HTML.split("<script>")[1][:200])   # still a plain literal


class FqTest(unittest.TestCase):
    def test_allows(self):
        self.assertEqual(run_js(
            "[FQ.allows({default:'play',tg:{'5':'mute'}},5),FQ.allows({default:'play',tg:{'5':'mute'}},6),"
            "FQ.allows({default:'mute',tg:{'5':'play'}},5),FQ.allows({default:'mute',tg:{}},null),"
            "FQ.allows(null,5)]"), [False, True, True, False, True])

    def test_label(self):
        self.assertEqual(run_js(
            "[FQ.label({default:'mute',tg:{'1':'play','2':'mute'}}),FQ.label({default:'play',tg:{'1':'mute'}}),"
            "FQ.label({default:'play',tg:{}}),FQ.label(null)]"),
            ["Filter · only 1", "Filter · 1 muted", "Filter · all", "Filter"])

    def test_merge_dedupes_and_keeps_order(self):
        self.assertEqual(run_js(
            "(function(){var s={};var a=FQ.merge([],[{id:1,start_ts:100},{id:2,start_ts:101}],s,105,120);"
            "var b=FQ.merge(a.queue,[{id:2,start_ts:101},{id:3,start_ts:102}],s,106,120);"
            "return [b.queue.map(function(c){return c.id}),b.skipped]})()"), [[1, 2, 3], 0])

    def test_merge_skips_stale_backlog_to_newest(self):
        self.assertEqual(run_js(
            "(function(){var m=FQ.merge([],[{id:1,start_ts:0},{id:2,start_ts:50},{id:3,start_ts:290}],{},300,120);"
            "return [m.queue.map(function(c){return c.id}),m.skipped]})()"), [[3], 2])

    def test_groups_order_and_unknown_to_other(self):
        self.assertEqual(run_js(
            "FQ.groups([{tgid:1,group:'other'},{tgid:2,group:'fire'},{tgid:3,group:'weird'},{tgid:4,group:'fire'}])"
            ".map(function(g){return [g.group,g.rows.map(function(r){return r.tgid})]})"),
            [["fire", [2, 4]], ["other", [1, 3]]])

    def test_set_group_does_not_mutate(self):
        self.assertEqual(run_js(
            "(function(){var f={default:'play',tg:{'1':'play'}};var n=FQ.setGroup(f,[{tgid:1},{tgid:2}],'mute');"
            "return [f.tg,n.tg,n.default]})()"),
            [{"1": "play"}, {"1": "mute", "2": "mute"}, "play"])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run to verify failure**

Run: `cd ~/projects/scanner/v2 && python3 -m unittest tests.test_filtered_ui -v`
Expected: FAIL (markers missing; `run_js` → `AttributeError: 'NoneType' object has no attribute 'group'`).

- [ ] **Step 4: CSS** — insert immediately before the `</style></head><body>` line of `CAPTIONS_HTML`:

```css
[hidden]{display:none!important}
.srcsw{display:flex;gap:.3rem}
.srcsw button{flex:1;background:var(--bg-button);border:1px solid var(--line);border-radius:8px;color:var(--text);padding:.45rem;font-size:.82rem;cursor:pointer}
.srcsw button.sel{border-color:var(--amber);background:#2c2520}
.fnow{font-size:.9rem;min-height:1.3em;color:var(--text)}
.fbar{display:flex;justify-content:space-between;align-items:center;gap:.5rem;font-size:.78rem;color:var(--text-dim)}
.fdrawer{border:1px solid var(--line);border-radius:10px;padding:.6rem;max-height:50vh;overflow:auto;display:flex;flex-direction:column;gap:.45rem}
.fdef{display:flex;justify-content:space-between;align-items:center;font-size:.82rem}
.fadd{display:flex;gap:.4rem}.fadd input{flex:1;background:var(--bg-raise);border:1px solid var(--line);border-radius:6px;color:var(--text);padding:.35rem .5rem}
.fgh{display:flex;justify-content:space-between;align-items:center;text-transform:uppercase;font-size:.68rem;letter-spacing:.12em;color:var(--text-dim);margin-top:.35rem}
.ftg{font-size:.85rem;padding:.15rem 0}.ftg.off{color:var(--text-faint)}.ftg .sub{color:var(--text-dim);font-size:.72rem}
.btn.sm{min-height:0;min-width:0;padding:.2rem .45rem;font-size:.7rem}
.xs-line.dim{opacity:.35}
```

- [ ] **Step 5: Markup** — in the `p-p25` panel, replace the single line
`<audio id="p25audio" controls preload="none"></audio>` with:

```html
<div class="srcsw" id="p25src"><button id="src-live" class="sel">Live &middot; all talkgroups</button><button id="src-filt">Filtered</button></div>
<audio id="p25audio" controls preload="none"></audio>
<div id="fpanel" hidden>
<div class="fnow" id="fnow">press Listen &mdash; filtered calls play as they finish</div>
<audio id="faudio" controls preload="none"></audio>
<div class="fbar"><button class="btn primary" id="fplay">&#9654; Listen</button><span id="fstat"></span><button class="btn" id="fbtn">Filter</button></div>
</div>
<div class="fdrawer" id="fdrawer" hidden>
<div class="fdef"><span>Unlisted talkgroups</span><span class="srcsw"><button data-def="play">play</button><button data-def="mute">mute</button></span></div>
<div class="fadd"><input id="faddtg" inputmode="numeric" placeholder="talkgroup id"><button class="btn sm" id="faddbtn">+ add TG</button></div>
<div class="note" id="fnote"></div>
<div id="flist"></div>
</div>
```

- [ ] **Step 6: Script changes**

1. Change the `allAudio` line to:
```js
var allAudio=['noaaaudio','p25audio','faudio','audio'].map($).filter(Boolean);
```
2. In `renderXscript`, change the per-entry line so muted-talkgroup lines are dimmed:
```js
 entries.slice().reverse().forEach(function(e){var t=(e.ts||'').slice(11,19),dim=FLT&&e.tgid!=null&&!FQ.allows(FLT,e.tgid);
  html+='<div class="xs-line'+(dim?' dim':'')+'"><time>'+esc(t)+'</time><span class="xt">'+esc(e.text||'')+'</span></div>'});
```
3. Insert this block immediately before the `// ---- ATC tuner (preempts NOAA) ----` comment:

```js
// ---- P25 filtered listening (shared server filter; spec 2026-10-07) ----
/*FQ-BEGIN*/
var FQ={
 allows:function(f,tgid){var s=(f&&f.tg&&tgid!=null)?f.tg[String(tgid)]:null;return (s||(f&&f.default)||'play')==='play'},
 label:function(f){if(!f)return 'Filter';var m=0,p=0,k;for(k in f.tg){if(f.tg[k]==='mute')m++;else p++}
  return f.default==='mute'?'Filter · only '+p:(m?'Filter · '+m+' muted':'Filter · all')},
 merge:function(queue,calls,seen,nowSec,maxLag){var q=queue.slice(),skipped=0;
  calls.forEach(function(c){if(!seen[c.id]){seen[c.id]=1;q.push(c)}});
  if(q.length>1&&nowSec-q[0].start_ts>maxLag){skipped=q.length-1;q=q.slice(-1)}
  return {queue:q,skipped:skipped}},
 groups:function(rows){var order=['fire','ems','police','interop','other'],by={};
  rows.forEach(function(r){var g=order.indexOf(r.group)>=0?r.group:'other';(by[g]=by[g]||[]).push(r)});
  return order.filter(function(g){return by[g]}).map(function(g){return {group:g,rows:by[g]}})},
 setGroup:function(f,rows,state){var tg={},k;for(k in f.tg)tg[k]=f.tg[k];
  rows.forEach(function(r){tg[String(r.tgid)]=state});return {default:f.default,tg:tg}}
};
/*FQ-END*/
var FLT=null,fQueue=[],fSeen={},fAfter=null,fPlaying=null,fArmed=false,fSrc='live',fCanEdit=true,fSaveT=null,fGroups=[];
function fltLoad(){return fetch('/api/archive/filter',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
 FLT=d;$('fbtn').textContent=FQ.label(d);if(!$('fdrawer').hidden)renderDrawer()}).catch(function(){})}
function fAgo(ts){var s=Math.max(0,Date.now()/1000-ts);return s<90?Math.round(s)+'s ago':s<5400?Math.round(s/60)+'m ago':s<172800?Math.round(s/3600)+'h ago':Math.round(s/86400)+'d ago'}
function fClock(ts){return new Date(ts*1000).toLocaleTimeString([],{hour12:false})}
function fDur(s){s=Math.round(s||0);return Math.floor(s/60)+':'+('0'+s%60).slice(-2)}
function fShowNow(){var c=fPlaying;
 $('fnow').innerHTML=c?esc(c.label)+' <span class="sub">&middot; '+fClock(c.start_ts)+' &middot; '+fDur(c.duration)+'</span>':(fArmed?'listening &mdash; waiting for a filtered call&hellip;':'press Listen &mdash; filtered calls play as they finish');
 $('fstat').textContent=fQueue.length?fQueue.length+' queued':''}
function fNext(){var a=$('faudio');fPlaying=fArmed?(fQueue.shift()||null):null;fShowNow();if(!fPlaying)return;
 a.src=fPlaying.url;var p=a.play();
 if(p&&p.catch)p.catch(function(e){if(e&&e.name==='NotAllowedError'){fQueue.unshift(fPlaying);fPlaying=null;fArmed=false;$('fplay').innerHTML='&#9654; Listen';fShowNow()}})}
function fPoll(){if(fSrc!=='filt')return;
 fetch('/api/archive/live'+(fAfter==null?'':'?after='+fAfter),{cache:'no-store'}).then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(d){
  fAfter=d.last_id;if(!fArmed){fShowNow();return}
  var m=FQ.merge(fQueue,d.calls||[],fSeen,Date.now()/1000,120);fQueue=m.queue;
  if(m.skipped)showToast('skipped '+m.skipped+' older call'+(m.skipped>1?'s':''));
  if(!fPlaying)fNext();else fShowNow()}).catch(function(){$('fstat').textContent='archive unavailable — retrying'})}
function setSrc(s){fSrc=s;try{localStorage.setItem('p25src',s)}catch(e){}
 $('src-live').classList.toggle('sel',s==='live');$('src-filt').classList.toggle('sel',s==='filt');
 $('p25audio').hidden=s!=='live';$('fpanel').hidden=s!=='filt';
 if(s==='filt'){$('p25audio').pause();fltLoad();fPoll()}else{fArmed=false;fPlaying=null;fQueue=[];$('faudio').pause();$('fdrawer').hidden=true;$('fplay').innerHTML='&#9654; Listen'}}
function renderDrawer(){var f=FLT;if(!f)return;
 Array.prototype.forEach.call(document.querySelectorAll('#fdrawer [data-def]'),function(b){b.classList.toggle('sel',b.dataset.def===f.default)});
 $('fnote').textContent=fCanEdit?'':'view only — changing the filter needs admin sign-in';
 fGroups=FQ.groups(f.talkgroups||[]);var html='';
 fGroups.forEach(function(g,gi){
  html+='<div class="fgh"><span>'+esc(g.group)+'</span><span>'+(fCanEdit?'<button class="btn sm" data-grp="'+gi+'" data-st="play">all on</button> <button class="btn sm" data-grp="'+gi+'" data-st="mute">all off</button>':'')+'</span></div>';
  g.rows.forEach(function(r){var on=FQ.allows(f,r.tgid);
   html+='<div class="ftg'+(on?'':' off')+'"><label><input type="checkbox" data-tg="'+r.tgid+'"'+(on?' checked':'')+(fCanEdit?'':' disabled')+'> '+esc(r.label)+
    ' <span class="sub">'+r.tgid+(r.last_heard?' &middot; '+fAgo(r.last_heard):'')+(r.calls_24h?' &middot; '+r.calls_24h+'/24h':'')+'</span></label></div>'})});
 $('flist').innerHTML=html||'<div class="note">no talkgroups heard in the last 7 days</div>'}
function fChanged(){$('fbtn').textContent=FQ.label(FLT);renderDrawer();clearTimeout(fSaveT);fSaveT=setTimeout(fSave,500)}
function fSave(){fetch('/api/archive/filter',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({default:FLT.default,tg:FLT.tg})})
 .then(function(r){if(r.status===403){fCanEdit=false;showToast('filter is view-only off-LAN (admin required)');return fltLoad()}
  if(!r.ok)throw 0;return r.json().then(function(d){FLT.updated=d.updated})})
 .catch(function(){showToast('filter save failed — reverted');fltLoad()})}
$('src-live').addEventListener('click',function(){setSrc('live')});
$('src-filt').addEventListener('click',function(){setSrc('filt')});
$('fplay').addEventListener('click',function(){fArmed=!fArmed;$('fplay').innerHTML=fArmed?'&#9632; Stop':'&#9654; Listen';
 if(fArmed){var a=$('faudio');a.src='';fNext()}else{fPlaying=null;fQueue=[];$('faudio').pause();fShowNow()}});
$('faudio').addEventListener('ended',function(){fPlaying=null;fNext()});
$('faudio').addEventListener('error',function(){if(!fPlaying)return;fPlaying=null;fNext()});
$('fbtn').addEventListener('click',function(){var d=$('fdrawer');d.hidden=!d.hidden;if(!d.hidden){renderDrawer();fltLoad()}});
$('fdrawer').addEventListener('change',function(e){var t=e.target;if(!t.dataset||!t.dataset.tg||!FLT||!fCanEdit)return;
 FLT.tg[t.dataset.tg]=t.checked?'play':'mute';fChanged()});
$('fdrawer').addEventListener('click',function(e){var t=e.target;if(!FLT||!fCanEdit||!t.dataset)return;
 if(t.dataset.def){FLT.default=t.dataset.def;fChanged()}
 else if(t.dataset.grp!=null){FLT.tg=FQ.setGroup(FLT,fGroups[+t.dataset.grp].rows,t.dataset.st).tg;fChanged()}});
$('faddbtn').addEventListener('click',function(){if(!FLT||!fCanEdit)return;var v=$('faddtg').value.trim();
 if(!/^[1-9][0-9]{0,4}$/.test(v)||+v>65535){showToast('enter a talkgroup id (1-65535)');return}
 FLT.tg[v]='play';FLT.talkgroups=FLT.talkgroups||[];
 if(!FLT.talkgroups.some(function(r){return String(r.tgid)===v}))FLT.talkgroups.push({tgid:+v,label:'TG '+v,group:'other',last_heard:null,calls_24h:0,state:'play'});
 $('faddtg').value='';fChanged()});
fetch('/api/whoami',{cache:'no-store'}).then(function(r){return r.json()}).then(function(w){fCanEdit=!!w.admin}).catch(function(){});
```

   NOTE: `CAPTIONS_HTML` is a plain (non-raw) Python string — the block above contains no backslashes, keep it that way.

4. Replace the startup line `pollR2();pollMonitor();pollStatus();pollTranscript();` with:
```js
pollR2();pollMonitor();pollStatus();pollTranscript();fltLoad();
(function(){var s='live';try{s=localStorage.getItem('p25src')||'live'}catch(e){}if(s==='filt')setSrc('filt')})();
```
   and append to the `setInterval` line: `setInterval(fPoll,1500);setInterval(fltLoad,30000);`

- [ ] **Step 7: Run tests**

Run: `cd ~/projects/scanner/v2 && python3 -m unittest discover -s tests`
Expected: all PASS (new + existing).

- [ ] **Step 8: Headless smoke check against the live backend** (codeserver has chromium + puppeteer-core — see radio repo `/dash` screenshots). Serve the edited page locally pointed at production by running scanner_api locally is NOT possible (needs .83 state); instead deploy (Step 10) then load `https://ems.rg2.io/` headless from the LAN, click `#src-filt`, `#fplay`, wait 60 s, and assert `#fnow` text changed from the idle prompt OR `#fstat` shows no "archive unavailable". Record the result in the task report.

- [ ] **Step 9: Commit**

```bash
cd ~/projects/scanner
git add v2/scanner_api.py v2/tests/test_filtered_ui.py
git commit -m "ems.rg2.io P25 panel: Filtered listening (call-by-call player + talkgroup filter drawer)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

- [ ] **Step 10: Deploy (OPS — confirm with the user first; restarts scanner-api, a few seconds)**

Run: `~/projects/scanner/v2/deploy.sh`
Expected ends with `active`. Then on the LAN: `curl -s https://ems.rg2.io/ | grep -c 'id="src-filt"'` → `1`. Ask the user to try Filtered on their phone/desktop.

---

## Phase B — server-filtered stream `/ems-filtered.mp3`

### Task 5: p25-recorder — independent delay-line sink

**Files:**
- Modify: `terraform/modules/scanner-compute/p25_recorder.py`
- Test: `terraform/modules/scanner-compute/tests/test_p25_recorder.py` (append classes)

**Interfaces:**
- Consumes: `live_filter.Watcher(path).current().allows(tgid)` (Task 1); existing `Segmenter`, `Call`, `_int`, `FRAME_SEC`.
- Produces:
  - `DRAIN = b"\x00\x00"` module constant.
  - `class DelayTap(send, allows, delay=FILT_DELAY_SEC)` — Segmenter sink (`opened/frame/closed`) + `pump(now)`; `send(slot:int, data:bytes)`; `allows(tgid:int|None)->bool`.
  - `filter_loop(q, stop, seg, tap)`.
  - `forward_loop(socks, out_sock, out_addrs, q, stop, fq=None)` and `tag_loop(q, stop, period=1.0, fq=None)` — new optional `fq`.
  - `serve(..., filt_addrs=None, filt_path=FILT_PATH, filt_delay=FILT_DELAY_SEC)`.

- [ ] **Step 1: Write the failing tests** — append to `tests/test_p25_recorder.py` (before the `if __name__` guard if present; `FRAME`, `DRAIN`, `TAG_A`, `TAG_B`, `feed_frames` already exist at the top). Add `import json` to the imports.

```python
class DelayTapTest(unittest.TestCase):
    """/ems-filtered.mp3: frames wait `delay`, then pass only if the call's
    talkgroup is allowed AT EMIT TIME. TAG_A=4237 allowed, TAG_B=4229 not."""

    def setUp(self):
        self.sent = []
        self.allow = {4237}
        self.untagged = True
        self.tap = rec.DelayTap(lambda p, d: self.sent.append((p, d)), self.allows, delay=2.0)
        self.seg = rec.Segmenter(self.tap, gap_sec=1.5)

    def allows(self, tgid):
        return self.untagged if tgid is None else tgid in self.allow

    def frames(self):
        return [p for p, d in self.sent if len(d) == 320]

    def call(self, tag, n=100, tag_at=0.99, port=0, t0=100.0):
        for i in range(n):
            t = t0 + i * 0.02
            self.seg.feed(port, FRAME, t)               # feed first: tags only apply to OPEN calls
            if tag is not None and abs(t - (t0 + tag_at)) < 0.01:
                self.seg.set_tag(tag, t)
        self.seg.feed(port, DRAIN, t0 + n * 0.02)

    def test_muted_call_dropped_whole_including_pre_tag_frames(self):
        self.call(TAG_B)
        self.tap.pump(120.0)
        self.assertEqual(self.sent, [])

    def test_allowed_call_passes_whole_then_drain(self):
        self.call(TAG_A)
        self.tap.pump(120.0)
        self.assertEqual(len(self.frames()), 100)
        self.assertEqual(self.sent[-1], (0, rec.DRAIN))

    def test_frames_held_for_delay(self):
        self.call(TAG_A, n=10, tag_at=0.0)
        self.tap.pump(101.99)
        self.assertEqual(self.sent, [])
        self.tap.pump(102.05)                           # due = recv + 2.0 -> frames 0..2
        self.assertEqual(len(self.frames()), 3)

    def test_untagged_follows_default(self):
        self.call(None)
        self.tap.pump(120.0)
        self.assertEqual(len(self.frames()), 100)
        self.sent.clear()
        self.untagged = False
        self.call(None, t0=200.0)
        self.tap.pump(220.0)
        self.assertEqual(self.sent, [])

    def test_string_tgid_from_status_matches(self):
        self.call({"tgid": "4237", "talkgroup": "x", "radio": "1"})
        self.tap.pump(120.0)
        self.assertEqual(len(self.frames()), 100)

    def test_mid_call_talkgroup_change_flips_at_split(self):
        for i in range(300):
            t = 100.0 + i * 0.02
            if i == 25:
                self.seg.set_tag(TAG_A, t)
            if i == 160:                                # 3.2 s in: past RELABEL_SEC -> split
                self.seg.set_tag(TAG_B, t)
            self.seg.feed(0, FRAME, t)
        self.seg.feed(0, DRAIN, 106.0)
        self.tap.pump(130.0)
        self.assertEqual(len(self.frames()), 160)
        self.assertEqual([d for p, d in self.sent].count(rec.DRAIN), 1)

    def test_filter_edit_applies_at_emit_time(self):
        self.untagged = False                           # prove it is the TAG that passes
        self.call(TAG_A, tag_at=0.0)
        self.tap.pump(102.5)                            # frames received <= 100.5 out
        n = len(self.frames())
        self.assertEqual(n, 26)
        self.allow.clear()
        self.tap.pump(130.0)
        self.assertEqual(len(self.frames()), n)
        self.assertEqual(self.sent[-1], (0, rec.DRAIN))  # started, so it is ended cleanly

    def test_slots_go_to_their_own_port(self):
        self.seg.set_tag(TAG_A, 100.0)
        for i in range(10):
            self.seg.feed(0, FRAME, 100.0 + i * 0.02)
            self.seg.feed(1, FRAME, 100.0 + i * 0.02)
        self.tap.pump(120.0)
        self.assertEqual(sorted(set(self.frames())), [0, 1])


class FilteredForwardTest(unittest.TestCase):
    def test_full_filter_queue_never_blocks_live_forwarding(self):
        ins = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        outs = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        for s in ins + outs:
            s.bind(("127.0.0.1", 0))
            s.settimeout(2)
        q, fq = queue.Queue(maxsize=1), queue.Queue(maxsize=1)   # both "stuck"
        stop = threading.Event()
        fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        t = threading.Thread(target=rec.forward_loop,
                             args=(ins, fwd, [o.getsockname() for o in outs], q, stop),
                             kwargs={"fq": fq}, daemon=True)
        t.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent = [bytes([i % 256]) * 320 for i in range(200)] + [DRAIN]
        for p in sent:
            tx.sendto(p, ins[0].getsockname())
        self.assertEqual([outs[0].recv(4096) for _ in sent], sent)
        stop.set()
        t.join(2)

    def _serve(self, filt):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "live_filter.json"
        path.write_text(json.dumps(filt))
        ins = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
        outs = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(4)]
        for s in ins + outs:
            s.bind(("127.0.0.1", 0))
            s.settimeout(2)
        stop = threading.Event()

        def no_archive():
            raise RuntimeError("no archive in this test")

        t = threading.Thread(
            target=rec.serve,
            args=(ins, socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                  [o.getsockname() for o in outs[:2]], stop),
            kwargs={"make_seg": no_archive, "retry_sec": 60, "tags": False,
                    "filt_addrs": [o.getsockname() for o in outs[2:]],
                    "filt_path": str(path), "filt_delay": 0.1},
            daemon=True)
        t.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent = [FRAME] * 20 + [DRAIN]
        for p in sent:
            tx.sendto(p, ins[0].getsockname())
        live = [outs[0].recv(4096) for _ in sent]
        return tmp, stop, t, outs[2], live, sent

    def test_serve_publishes_untagged_audio_when_default_play(self):
        tmp, stop, t, fout, live, sent = self._serve({"default": "play", "tg": {}})
        self.assertEqual(live, sent)
        self.assertEqual([fout.recv(4096) for _ in sent], sent)
        stop.set()
        t.join(5)
        tmp.cleanup()

    def test_serve_filtered_output_silent_when_default_mute(self):
        tmp, stop, t, fout, live, sent = self._serve({"default": "mute", "tg": {}})
        self.assertEqual(live, sent)                    # live never filtered
        fout.settimeout(1.0)
        with self.assertRaises(socket.timeout):
            fout.recv(4096)
        stop.set()
        t.join(5)
        tmp.cleanup()
```

- [ ] **Step 2: Run to verify failure**

Run: `python3 -m unittest tests.test_p25_recorder -v`
Expected: new tests FAIL (`AttributeError: module 'p25_recorder' has no attribute 'DelayTap'`, `forward_loop() got an unexpected keyword argument 'fq'`); existing tests still PASS.

- [ ] **Step 3: Implement** — edits to `p25_recorder.py`:

1. Docstring: append a paragraph:
```
A second, independent sink feeds /ems-filtered.mp3 (spec 2026-10-07): its own
queue + Segmenter + DelayTap, so it works with the archive down. Every frame
waits P25FILT_DELAY_SEC, then goes to :23462/3 only if its call passes the
shared live filter (live_filter.py) AT EMIT TIME — the ~1 s tag lag is absorbed,
so muted calls don't leak their first frames and allowed ones aren't clipped.
```
2. Imports: add `import collections`; after `import p25_db  # noqa: E402` add `import live_filter  # noqa: E402`.
3. Constants, after `FRAME_SEC = 0.02`:
```python
FILT_ENABLE = os.environ.get("P25FILT_ENABLE", "true").lower() not in ("0", "false", "no")
FILT_OUT_PORT = int(os.environ.get("P25FILT_OUT_PORT", "23462"))
FILT_DELAY_SEC = float(os.environ.get("P25FILT_DELAY_SEC", "2.0"))
FILT_PATH = os.environ.get("P25FILT_PATH", str(ARCHIVE_DIR / "live_filter.json"))
DRAIN = (0).to_bytes(2, "little", signed=True)
_END = object()                  # delay-line marker: the call closed
```
4. `Call.__slots__`: add `"fwd"` and in `__init__` set `self.fwd = False`.
5. New class after `class Recorder` / `salvage` (before `fetch_tag`):
```python
class DelayTap:
    """Segmenter sink for /ems-filtered.mp3: a fixed delay line. Each frame is
    due at recv + delay and is sent (to its slot's port) only if its call's
    talkgroup passes allows() when it comes due; a closed call gets a drain
    flag iff any of its frames went out."""

    def __init__(self, send, allows, delay=FILT_DELAY_SEC):
        self.send, self.allows, self.delay = send, allows, delay
        self.line = collections.deque()

    def opened(self, c):
        c.fwd = False

    def frame(self, c, data):
        self.line.append((c.last + self.delay, c, data))

    def closed(self, c):
        self.line.append((c.last + FRAME_SEC + self.delay, c, _END))

    def pump(self, now):
        while self.line and self.line[0][0] <= now:
            _, c, data = self.line.popleft()
            if data is _END:
                if c.fwd:
                    self.send(c.port, DRAIN)
            elif self.allows(_int((c.tag or {}).get("tgid"))):
                c.fwd = True
                self.send(c.port, data)
```
6. `forward_loop` — signature `def forward_loop(socks, out_sock, out_addrs, q, stop, fq=None):` and after the existing `q.put_nowait` try/except add:
```python
            if fq is not None:
                try:
                    fq.put_nowait(("pcm", i, data, time.time()))
                except queue.Full:
                    pass
```
   (Reuse one timestamp: assign `ts = time.time()` once and use it in both puts.)
7. `tag_loop` — signature `def tag_loop(q, stop, period=1.0, fq=None):`; post the same tuple to `fq` (if not None) with its own `try/except queue.Full`.
8. New function after `record_loop`:
```python
def filter_loop(q, stop, seg, tap):
    """Drive the /ems-filtered.mp3 delay line: feed the segmenter from the
    filtered-copy queue and pump due frames at least every 10 ms. Errors are
    logged per item — this path must never take the recorder down."""
    while not stop.is_set():
        try:
            item = q.get(timeout=0.01)
        except queue.Empty:
            item = None
        try:
            if item is None:
                seg.tick(time.time())
            elif item[0] == "pcm":
                seg.feed(item[1], item[2], item[3])
                seg.tick(item[3])
            else:
                seg.set_tag(item[1], item[2])
            tap.pump(time.time())
        except Exception as e:  # noqa: BLE001
            log(f"filtered stream: {e}")
```
9. `serve` — new signature and body:
```python
def serve(socks, out_sock, out_addrs, stop, make_seg=open_archive,
          retry_sec=DB_RETRY_SEC, tags=True, filt_addrs=None, filt_path=FILT_PATH,
          filt_delay=FILT_DELAY_SEC):
    """Start the recorder (which opens the archive itself, with retry), the
    optional filtered-stream sink, and run the forwarder in this thread until
    stop. Forwarding starts immediately."""
    q = queue.Queue(maxsize=50000)
    fq = None
    if filt_addrs:
        fq = queue.Queue(maxsize=50000)
        fsock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        watcher = live_filter.Watcher(filt_path)

        def send(slot, data):
            try:
                fsock.sendto(data, filt_addrs[slot])
            except OSError:
                pass

        tap = DelayTap(send, lambda tgid: watcher.current().allows(tgid), filt_delay)
        threading.Thread(target=filter_loop, args=(fq, stop, Segmenter(tap), tap),
                         name="filter", daemon=True).start()
    recorder = threading.Thread(target=record_loop, args=(q, None, stop, make_seg, retry_sec),
                                name="record", daemon=True)
    recorder.start()
    if tags:
        threading.Thread(target=tag_loop, args=(q, stop), kwargs={"fq": fq},
                         name="tag", daemon=True).start()
    try:
        forward_loop(socks, out_sock, out_addrs, q, stop, fq=fq)
    except KeyboardInterrupt:
        stop.set()
    recorder.join(10)
```
10. `main` — before `serve(...)`:
```python
    filt_addrs = ([("127.0.0.1", FILT_OUT_PORT), ("127.0.0.1", FILT_OUT_PORT + 1)]
                  if FILT_ENABLE else None)
    if filt_addrs:
        log(f"filtered stream -> :{FILT_OUT_PORT}/{FILT_OUT_PORT + 1}, "
            f"delay {FILT_DELAY_SEC:g}s, filter {FILT_PATH}")
    serve(socks, out, out_addrs, stop, filt_addrs=filt_addrs)
```

- [ ] **Step 4: Run tests**

Run: `python3 -m unittest tests.test_p25_recorder -v && python3 -m unittest discover -s tests`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
cd ~/projects/platform
git add terraform/modules/scanner-compute/p25_recorder.py terraform/modules/scanner-compute/tests/test_p25_recorder.py
git commit -m "p25-recorder: delay-line sink for /ems-filtered.mp3 (live talkgroup filter)

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: Provision `ems-filtered` (liquidsoap + unit) and register the mount

**Files:**
- Modify: `terraform/modules/scanner-compute/provision-scanner.sh.tpl`
- Modify: `terraform/registry/mounts.json`

**Interfaces:**
- Consumes: p25-recorder output on :23462/3 (Task 5).
- Produces: `/opt/scanner-compute/ems-filtered.liq` (keep-if-absent), `ems-filtered.service` (enabled), Icecast mount `/ems-filtered.mp3`.

- [ ] **Step 1: liquidsoap config** — in `provision-scanner.sh.tpl`, directly after the FATAL `-u 23456` guard block that follows the `ems.liq` heredoc (the `fi` after `echo "FATAL: /opt/scanner-compute/ems.liq still binds -u 23456 ..."`), add:

```bash
# /ems-filtered.mp3: p25-recorder's live-filter delay line (:23462/3) ->
# liquidsoap -> rack Icecast (spec 2026-10-07). Keep-if-absent like ems.liq.
if [ -f /opt/scanner-compute/ems-filtered.liq ]; then
  echo "    ems-filtered.liq exists - keeping it"
else
  cat > /opt/scanner-compute/ems-filtered.liq <<'EOF'
#!/usr/bin/liquidsoap
# Filtered EMS publish: p25-recorder delay line (:23462/3) -> rack Icecast
# /ems-filtered.mp3 (hand-tunable; written-if-absent). Filter lives in
# /var/lib/p25-archive/live_filter.json (edit at ems.rg2.io, P25 -> Filtered).

settings.log.stdout.set(true)
settings.log.file.set(false)
settings.log.level.set(2)
settings.frame.audio.size.set(8000)

input = input.external.rawaudio(buffer=0.25, channels=2, samplerate=8000,
  restart_on_error=false,
  "python3 /opt/op25/op25/gr-op25_repeater/apps/audio.py -u 23462 -x 1.35 -s")

input = compress(input, attack = 2.0, gain = 0.0, knee = 13.0, ratio = 2.0, release = 12.3, threshold = -18.0)
input = normalize(input, gain_max = 6.0, gain_min = -6.0, target = -16.0, threshold = -65.0)
input_safe = mksafe(input)

output.icecast(%mp3(bitrate=32, samplerate=22050, stereo=true, internal_quality=0),
  description="Cape County MOSWIN (op25) - live talkgroup filter", genre="Public Safety", url="",
  fallible=false, host="${icecast_host}", port=${icecast_port}, mount="/ems-filtered.mp3",
  name="MOSWIN Filtered",
  password=environment.get(default="hackme", "ICECAST_SOURCE_PASSWORD"),
  input_safe)
EOF
  chown scanner:scanner /opt/scanner-compute/ems-filtered.liq
fi
```

- [ ] **Step 2: unit** — directly after the `ems-stream.service` heredoc (`EOF` following `WantedBy=multi-user.target`) add:

```bash
cat > /etc/systemd/system/ems-filtered.service <<'EOF'
[Unit]
Description=Filtered EMS publish: p25-recorder live-filter delay line -> rack Icecast /ems-filtered.mp3
After=p25-recorder.service
Wants=p25-recorder.service

[Service]
Type=simple
User=scanner
Group=scanner
EnvironmentFile=/etc/scanner-compute/icecast.env
ExecStart=/usr/bin/liquidsoap /opt/scanner-compute/ems-filtered.liq
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF
```

(Deliberately no `Wants=op25-ems` — it must not drag op25 onto the R2 during ATC/ACARS/VDL2.)

- [ ] **Step 3: enable + restart** — in the P25 archive section, change
`systemctl enable p25-recorder.service p25-continuous.service p25-archive.service r2-return.timer >/dev/null 2>&1`
to include `ems-filtered.service`, and after the line
`systemctl restart p25-continuous.service p25-archive.service r2-return.timer` add:

```bash
systemctl restart ems-filtered.service
```

and extend the status `echo` with ` · ems-filtered: $(systemctl is-active ems-filtered)`.

- [ ] **Step 4: mounts.json** — add to the `"mounts"` object (after `/scanner-atc.mp3`):

```json
  "/ems-filtered.mp3": {
   "domain": "scanner",
   "source": "MOSWIN P25 through the shared live talkgroup filter (p25-recorder 2 s delay line :23462/3 -> ems-filtered.service on scanner-compute); mksafe = always published, silent when nothing passes. Filter edited at ems.rg2.io (P25 -> Filtered)"
  },
```

Validate JSON: `python3 -m json.tool terraform/registry/mounts.json >/dev/null && echo ok` → `ok`.

- [ ] **Step 5: Template sanity** — every new `${...}` must be a templatefile var (`icecast_host`, `icecast_port` only); shell vars use `$(...)` so nothing needs `$$`. Ship + validate:

```bash
cd ~/projects/platform
rsync -az terraform tools docs deploy@192.168.6.163:/home/deploy/platform/
ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform validate'
```
Expected: `Success! The configuration is valid.`

- [ ] **Step 6: Commit**

```bash
git add terraform/modules/scanner-compute/provision-scanner.sh.tpl terraform/registry/mounts.json
git commit -m "scanner-compute: ems-filtered.service publishes /ems-filtered.mp3

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: P25 panel — stream / call-by-call choice (scanner repo)

**Files:**
- Modify: `~/projects/scanner/v2/scanner_api.py` (`CAPTIONS_HTML`)
- Modify: `~/projects/scanner/v2/tests/test_filtered_ui.py`

**Interfaces:**
- Consumes: Task 4 ids/functions (`fpanel`, `faudio`, `fplay`, `fNext`, `fShowNow`, `fArmed`, `fQueue`, `fPlaying`, `ICE`); mount `/ems-filtered.mp3` (Task 6).
- Produces: buttons `fmode-calls` / `fmode-stream`; JS var `fMode` (`'calls'|'stream'`), persisted in localStorage key `p25fmode`.

- [ ] **Step 1: Failing tests** — append to `MarkupTest`:

```python
    def test_stream_mode_choice(self):
        for s in ('id="fmode-calls"', 'id="fmode-stream"', "ICE+'/ems-filtered.mp3'", "'p25fmode'"):
            self.assertIn(s, HTML, s)

    def test_stream_mode_does_not_poll_clips(self):
        self.assertIn("if(fSrc!=='filt'||fMode!=='calls')return;", HTML)
```

Run: `python3 -m unittest tests.test_filtered_ui -v` → the two new tests FAIL.

- [ ] **Step 2: Markup** — in `#fpanel`, insert as its first child:

```html
<div class="srcsw"><button id="fmode-calls" class="sel">call-by-call</button><button id="fmode-stream">stream (/ems-filtered.mp3)</button></div>
```

- [ ] **Step 3: Script**
1. Add `fMode='calls'` to the `var FLT=null,...` declaration line.
2. Change the first line of `fPoll` to `function fPoll(){if(fSrc!=='filt'||fMode!=='calls')return;`
3. Add after `setSrc`:
```js
function setFMode(m){fMode=m;try{localStorage.setItem('p25fmode',m)}catch(e){}
 $('fmode-calls').classList.toggle('sel',m==='calls');$('fmode-stream').classList.toggle('sel',m==='stream');
 fArmed=false;fPlaying=null;fQueue=[];var a=$('faudio');a.pause();$('fplay').innerHTML='&#9654; Listen';
 if(m==='stream'){a.src=ICE+'/ems-filtered.mp3';$('fplay').hidden=true;$('fnow').textContent='server-filtered stream · ~2 s behind live · same URL works on speakers/apps'}
 else{a.removeAttribute('src');a.load();$('fplay').hidden=false;fShowNow()}}
$('fmode-calls').addEventListener('click',function(){setFMode('calls')});
$('fmode-stream').addEventListener('click',function(){setFMode('stream')});
```
4. Guard the `ended`/`error` handlers so stream mode never advances a clip queue:
```js
$('faudio').addEventListener('ended',function(){if(fMode!=='calls')return;fPlaying=null;fNext()});
$('faudio').addEventListener('error',function(){if(fMode!=='calls'||!fPlaying)return;fPlaying=null;fNext()});
```
   (replacing the Task 4 versions; keep `fNext()` inside the error handler so `test_clip_error_skips_to_next` still matches — adjust that test's regex to `r"faudio'\)\.addEventListener\('error',function\(\)\{[^}]*fNext\(\)"`, which still matches.)
5. Startup IIFE: after restoring `p25src`, add `try{if(localStorage.getItem('p25fmode')==='stream')setFMode('stream')}catch(e){}`.

- [ ] **Step 4: Run tests** — `python3 -m unittest discover -s tests` → all PASS.

- [ ] **Step 5: Commit**

```bash
cd ~/projects/scanner
git add v2/scanner_api.py v2/tests/test_filtered_ui.py
git commit -m "ems.rg2.io P25 Filtered: stream (/ems-filtered.mp3) or call-by-call

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

(Deploy happens in Task 8, after the mount exists.)

---

### Task 8: Deploy Phase B, verify on air, document

**Files:**
- Modify: `CLAUDE.md` (Current state — new top bullet), `docs/session_notes.md` (new dated entry), `README.md` P25 workflow section if one exists for talkgroups (add one paragraph).

- [ ] **Step 1: Pre-flight on .83** — ports free:

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 'ss -lunp | grep -E \":2346[23]\\b\" || echo free'"
```
Expected: `free`. If occupied, STOP and report.

- [ ] **Step 2: Apply (OPS — confirm with the user first; p25-recorder restart = ~2 s /ems.mp3 blip)**

```bash
cd ~/projects/platform && rsync -az terraform tools docs deploy@192.168.6.163:/home/deploy/platform/
ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform taint module.scanner_compute.null_resource.provision && terraform plan -target=module.scanner_compute -no-color | tail -5'
```
Expected `1 to add, 0 to change, 1 to destroy`; else STOP. Then
`ssh deploy@192.168.6.163 'cd /home/deploy/platform/terraform && terraform apply -target=module.scanner_compute -auto-approve -no-color 2>&1 | tail -25'`
Expected tail includes `ems-filtered: active`.

- [ ] **Step 3: Verify the mount + recorder**

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 'journalctl -u p25-recorder -n 5 --no-pager | grep filtered; systemctl is-active ems-filtered ems-stream; curl -s http://192.168.6.82:8000/status-json.xsl | python3 -c \"import json,sys;s=json.load(sys.stdin)[\\\"icestats\\\"][\\\"source\\\"];s=s if isinstance(s,list) else [s];print([x[\\\"listenurl\\\"] for x in s if \\\"ems\\\" in x[\\\"listenurl\\\"]])\"'"
```
Expected: the `filtered stream -> :23462/23463, delay 2s` log line; `active active`; both `/ems.mp3` and `/ems-filtered.mp3` listed.

- [ ] **Step 4: On-air A/B (only-one-talkgroup test)** — record the user's current filter first, then set "only the busiest TG", record 10 min, restore:

```bash
ssh deploy@192.168.6.163 "ssh -i ~/.ssh/id_rsa_homelab root@192.168.6.83 'bash -s'" <<'EOF'
set -e
cp /var/lib/p25-archive/live_filter.json /tmp/live_filter.before.json 2>/dev/null || echo '{"default":"play","tg":{}}' > /tmp/live_filter.before.json
TG=$(sqlite3 /var/lib/p25-archive/archive.db "SELECT tgid FROM calls WHERE start_ts > strftime('%s','now')-86400 AND tgid IS NOT NULL GROUP BY tgid ORDER BY COUNT(*) DESC LIMIT 1")
echo "only TG $TG"
curl -s -X POST -H 'Content-Type: application/json' -d "{\"default\":\"mute\",\"tg\":{\"$TG\":\"play\"}}" 127.0.0.1:8083/api/archive/filter
T0=$(date +%s)
timeout 600 ffmpeg -hide_banner -loglevel error -i http://192.168.6.82:8000/ems-filtered.mp3 -af silencedetect=n=-45dB:d=1 -f null - 2> /tmp/filt.sd || true
T1=$(date +%s)
curl -s -X POST -H 'Content-Type: application/json' -d @/tmp/live_filter.before.json 127.0.0.1:8083/api/archive/filter >/dev/null
echo "window $T0 $T1"
grep -c silence_end /tmp/filt.sd || true
sqlite3 /var/lib/p25-archive/archive.db "SELECT tgid, COUNT(*) FROM calls WHERE start_ts BETWEEN $T0 AND $T1 GROUP BY tgid ORDER BY 2 DESC"
EOF
```
Expected: the number of non-silent bursts (`silence_end` count) is close to the allowed TG's call count in the window (± calls merged by < 1 s gaps), and clearly less than the total call count when other TGs were busy. Then listen spot-check: ask the user to play `https://icecast.rg2.io/ems-filtered.mp3` with a narrow filter and confirm no clipped call openings / no muted-TG leakage. If the restore POST used the user's filter, confirm `/api/archive/filter` matches `/tmp/live_filter.before.json` (minus `updated`).

- [ ] **Step 5: Deploy the Task 7 UI (OPS — confirm first)**: `~/projects/scanner/v2/deploy.sh` → `active`.

- [ ] **Step 6: Docs** — add to the TOP of `CLAUDE.md` "Current state":

```markdown
- **2026-10-07: P25 live talkgroup filter LIVE** (spec/plan
  `docs/superpowers/{specs,plans}/2026-10-07-p25-live-talkgroup-filter*`). ONE shared filter
  `/var/lib/p25-archive/live_filter.json` (`live_filter.py`; `default` play|mute + per-TG
  overrides; edited at ems.rg2.io P25 → **Filtered** → Filter drawer, write-guarded).
  Browser: call-by-call player over `/api/archive/live` (plays each call as it finishes).
  Stream: **`/ems-filtered.mp3`** — p25-recorder's 2 s delay line decides each frame at emit
  time (no leaked/clipped call openings) → :23462/3 → `ems-filtered.service` (liquidsoap,
  keep-if-absent `ems-filtered.liq`). Live `/ems.mp3` untouched. **Rollback:** `systemctl
  disable --now ems-filtered`; `P25FILT_ENABLE=false` in `p25-archive.env` + restart
  p25-recorder.
```

and a dated entry in `docs/session_notes.md` with: what shipped, the Step 4 numbers (bursts vs calls), and any tuning (e.g. `P25FILT_DELAY_SEC`).

- [ ] **Step 7: Commit + PRs**

```bash
cd ~/projects/platform
git add CLAUDE.md docs/session_notes.md
git commit -m "docs: P25 live talkgroup filter live state

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
git push -u origin feat/p25-live-tg-filter
cd ~/projects/scanner && git push -u origin feat/p25-live-tg-filter
```
Open one PR per repo (`gh pr create`), bodies ending with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`, each linking the other. Merge only on the user's OK.
