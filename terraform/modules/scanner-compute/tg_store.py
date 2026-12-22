"""Talkgroup labels: schema, resolver, RR shadow data, tags-TSV publish.
platform-managed — terraform re-apply rewrites it.

Precedence: user override (CSV) > RadioReference (rr_* columns) > MOSWIN
inference > raw "TG n". User labels live ONLY in the overrides CSV; the
talkgroups table holds the RR shadow copy, flags (dirty/submitted) and a
materialized copy of the effective label for ad-hoc SQL inspection.
"""
import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import moswin_inference  # noqa: E402
import tg_overrides  # noqa: E402

_PUBLISH_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_RESOLVE_CACHE = {}
_LOCAL_VERS = {}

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
CREATE INDEX IF NOT EXISTS tg_rid_links_rid ON tg_rid_links(rid);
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
    def _flags(self, tgid=None):
        cols = ", ".join(["tgid"] + FLAG_COLS)
        if tgid is None:
            cur = self.conn.execute(f"SELECT {cols} FROM talkgroups")
        else:
            cur = self.conn.execute(f"SELECT {cols} FROM talkgroups WHERE tgid=?", (int(tgid),))
        return {r["tgid"]: dict(r) for r in cur}

    def _active_ids(self):
        return {r[0] for r in self.conn.execute("SELECT tgid FROM talkgroup_activity")}

    def _cache_key(self):
        try:
            row = self.conn.execute("PRAGMA database_list").fetchone()
            db_file = row[2] if row else ""
        except Exception:
            db_file = ""
        ov_path = str(getattr(self.tg_over, "path", "") or "")
        if db_file:
            return (db_file, ov_path, bool(self.infer))
        return (f"mem:{id(self.conn)}", ov_path, bool(self.infer))

    def _cache_stamp(self, key):
        db_file = key[0] if not key[0].startswith("mem:") else ""
        ov_path = getattr(self.tg_over, "path", None)
        def _st(p):
            if not p:
                return (0, 0)
            try:
                s = os.stat(p)
                return (s.st_mtime_ns, s.st_size)
            except OSError:
                return (0, 0)
        ov_stamp = _st(ov_path)
        db_stamp = _st(db_file)
        wal_stamp = _st(db_file + "-wal") if db_file else (0, 0)
        tc = self.conn.total_changes if not db_file else -1
        with _CACHE_LOCK:
            lv = _LOCAL_VERS.get(key, 0)
        return (ov_stamp, db_stamp, wal_stamp, tc, lv)

    def _bump_cache(self):
        key = self._cache_key()
        with _CACHE_LOCK:
            _LOCAL_VERS[key] = _LOCAL_VERS.get(key, 0) + 1
            _RESOLVE_CACHE.pop(key, None)

    def resolve_all(self):
        key = self._cache_key()
        stamp = self._cache_stamp(key)
        with _CACHE_LOCK:
            hit = _RESOLVE_CACHE.get(key)
            if hit is not None and hit[0] == stamp:
                return {t: dict(v) for t, v in hit[1].items()}
        ov, flags = self.tg_over.load(), self._flags()
        ids = set(ov) | set(flags) | self._active_ids()
        result = {t: resolve(t, ov.get(t), flags.get(t), self.infer) for t in ids}
        with _CACHE_LOCK:
            _RESOLVE_CACHE[key] = (stamp, {t: dict(v) for t, v in result.items()})
        return result

    def resolve(self, tgid):
        tgid = int(tgid)
        return resolve(tgid, self.tg_over.load().get(tgid), self._flags(tgid).get(tgid), self.infer)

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
        self._bump_cache()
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
        resolved = self.resolve_all()
        # Read existing materialized values to skip unchanged rows
        existing = {r["tgid"]: r for r in self.conn.execute(
            "SELECT tgid, alpha_tag, description, category, tag, mode, source, confidence, notes"
            " FROM talkgroups")}
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for t, r in resolved.items():
                ex = existing.get(t)
                # Skip if all materialized fields already match
                if (ex and ex["alpha_tag"] == r["alpha_tag"] and
                    ex["description"] == r["description"] and
                    ex["category"] == r["category"] and ex["tag"] == r["tag"] and
                    ex["mode"] == r["mode"] and ex["source"] == r["source"] and
                    ex["confidence"] == r["confidence"] and ex["notes"] == r["notes"]):
                    continue
                self._touch(t, alpha_tag=r["alpha_tag"], description=r["description"],
                            category=r["category"], tag=r["tag"], mode=r["mode"],
                            source=r["source"], confidence=r["confidence"], notes=r["notes"])
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def publish_tsv(self):
        """tgid<TAB>label<TAB>source for every non-'none' TG, temp+rename on the
        REAL path (the configured path may be a symlink). Lines are built INSIDE
        the lock so a slower, older snapshot can never overwrite a newer one."""
        if not self.tags_path:
            return False
        real = os.path.realpath(self.tags_path)
        with _PUBLISH_LOCK:
            # Build lines BEFORE creating the temp file (DB errors leave no stray tmp)
            try:
                lines = []
                for t, r in sorted(self.resolve_all().items()):
                    if r["source"] != "none":
                        # op25 reads the TSV with quotechar '"' -> no double quotes
                        label = (r['label'].replace("\t", " ").replace("\n", " ")
                                 .replace('"', "'"))
                        lines.append(f"{t}\t{label}\t{r['source']}\n")
            except Exception as e:
                log(f"tags TSV resolve failed: {e}")
                return False
            tmp_fd = None
            tmp = None
            try:
                tmp_fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real), prefix=".tags-",
                                               suffix=".tmp")
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                    tmp_fd = None
                    f.write("# generated by p25-archive (tg_store.publish_tsv) - edit labels at"
                            " ems.rg2.io/archive/talkgroups, not here\n")
                    for line in lines:
                        f.write(line)
                os.chmod(tmp, 0o644)             # mkstemp is 0600; op25 must read it
                os.replace(tmp, real)
                return True
            except Exception as e:
                log(f"tags TSV publish failed ({real}): {e}")
                if tmp_fd is not None:
                    os.close(tmp_fd)
                if tmp is not None:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                return False

    def after_change(self):
        self._bump_cache()
        try:
            self.materialize()
        except Exception as e:
            log(f"materialize failed: {e}")
        self.publish_tsv()

    # ---- views ----
    def _links(self, tgid=None):
        q = "SELECT tgid, rid, count FROM tg_rid_links"
        args = ()
        if tgid is not None:
            q, args = q + " WHERE tgid=?", (int(tgid),)
        out = {}
        for r in self.conn.execute(q + " ORDER BY count DESC, last_seen DESC, rowid", args):
            out.setdefault(r[0], []).append((r[1], r[2]))
        return out

    @staticmethod
    def _rid_info(lk, rid_ov):
        return [{"rid": rid, "count": n, "label": rid_ov.get(rid, {}).get("label", ""),
                 "county": moswin_inference.county_for_rid(rid)} for rid, n in lk]

    def _row(self, r, fl, a, lk, rid_ov):
        t = r["tgid"]
        row = dict(r)
        row.update({k: fl.get(k) for k in FLAG_COLS})
        row["dirty"] = fl.get("dirty") or 0
        row.update(hits=a.get("hits", 0), first_heard=a.get("first_heard"),
                   last_heard=a.get("last_heard"), total_seconds=a.get("total_seconds", 0),
                   encrypted_count=a.get("encrypted_count", 0))
        row["top_rids"] = self._rid_info(lk[:3], rid_ov)
        row["rid_count"] = len(lk)
        row["inferred"] = moswin_inference.infer_tg(t)
        row["mismatch"] = moswin_inference.mismatch(t, dict(lk))
        return row

    def rows(self, now=None):
        res, flags = self.resolve_all(), self._flags()
        act = {r["tgid"]: dict(r) for r in self.conn.execute("SELECT * FROM talkgroup_activity")}
        links, rid_ov = self._links(), self.rid_over.load()
        out = [self._row(r, flags.get(t, {}), act.get(t, {}), links.get(t, []), rid_ov)
               for t, r in res.items()]
        out.sort(key=lambda r: (-r["hits"], r["tgid"]))
        return out

    def top_rids(self, tgids=None, n=10):
        """{tgid: [rid info, ...n]} from ONE grouped tg_rid_links query."""
        want = None if tgids is None else {int(t) for t in tgids}
        rid_ov = self.rid_over.load()
        return {t: self._rid_info(lk[:n], rid_ov) for t, lk in self._links().items()
                if want is None or t in want}

    def detail(self, tgid):
        """One talkgroup, built directly (never via rows(): the RR import makes
        that O(all talkgroups))."""
        tgid = int(tgid)
        fl = self._flags(tgid).get(tgid, {})
        r = resolve(tgid, self.tg_over.load().get(tgid), fl, self.infer)
        a = self.conn.execute("SELECT * FROM talkgroup_activity WHERE tgid=?", (tgid,)).fetchone()
        lk = self._links(tgid).get(tgid, [])
        rid_ov = self.rid_over.load()
        row = self._row(r, fl, dict(a) if a else {}, lk, rid_ov)
        row["rids"] = self._rid_info(lk[:50], rid_ov)
        row["clips"] = [dict(c) for c in self.conn.execute(
            "SELECT id, start_ts, duration, radio, transcript FROM calls WHERE tgid=?"
            " ORDER BY start_ts DESC LIMIT 5", (tgid,))]
        return row

    def radios(self):
        rid_ov, res = self.rid_over.load(), self.resolve_all()
        tgs = {}
        for r in self.conn.execute("SELECT rid, tgid, count FROM tg_rid_links"
                                   " ORDER BY count DESC, last_seen DESC, rowid"):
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
        if view == "unknown" and (r["source"] == "user" or
                                  not (r["hits"] or r["encrypted_count"])):
            continue                     # unknown = HEARD talkgroups without your label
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
