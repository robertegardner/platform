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
            try:
                self._rows = self._read()
                self._mtime = m
            except OSError:
                # File vanished or became unreadable; return cached rows without updating mtime
                pass
        return self._rows

    def _read(self):
        rows = {}
        try:
            with open(self.path, newline="", encoding="utf-8-sig", errors="replace") as f:
                for r in csv.DictReader(f):
                    k = (r.get(self.key) or "").strip()
                    if not (k.isascii() and k.isdigit()):
                        continue
                    rows[int(k)] = {f: (r.get(f) or "").strip() for f in self.fields[1:]}
        except csv.Error:
            # CSV parsing error; return the rows parsed so far
            pass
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
        with open(tsv_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2 or not parts[0].strip().isdigit():
                    continue
                if len(parts) >= 3 and parts[2].strip() not in ("", "user"):
                    continue
                name = parts[1].strip()
                m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", name)
                alpha, group = (m[1], m[2]) if m else (name, "")
                alpha = alpha[:ALPHA_MAX]
                if not alpha:
                    continue
                rows[int(parts[0])] = {"alpha_tag": alpha, "description": "",
                                       "category": group, "tag": "", "mode": "",
                                       "confidence": "100", "notes": "migrated from tags TSV"}
    except OSError:
        pass
    ov.write_all(rows)
    return len(rows)
