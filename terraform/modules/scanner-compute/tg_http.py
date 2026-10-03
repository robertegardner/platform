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
