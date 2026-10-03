"""Talkgroup / radio-ID routes for p25-archive (behind scanner-api's proxy and
off-LAN write guard). platform-managed — terraform re-apply rewrites it."""
import json
import os
import re
import sys
import threading
import time
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import p25_db  # noqa: E402
import rr_import  # noqa: E402
import tg_export  # noqa: E402
import tg_git  # noqa: E402
import tg_overrides  # noqa: E402
import tg_store  # noqa: E402

MAX_BODY = 1 << 20

# One RR sync / one git commit at a time (module-level: shared by every request
# thread of the one p25-archive process).
_RR_LOCK = threading.Lock()
_rr_in_flight = False
_COMMIT_LOCK = threading.Lock()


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
                   "sid": tg_store.get_meta(conn, "rr_sid"),
                   "in_progress": rr_in_progress()},
            "git": {"branch": cfg.git.get("branch"),
                    "key_present": bool(key and os.path.exists(key)),
                    "last": _meta_json(conn, "git_last")},
            "overrides": cfg.tg_over.path}


def rr_in_progress():
    with _RR_LOCK:
        return _rr_in_flight


def _rr_claim():
    global _rr_in_flight
    with _RR_LOCK:
        if _rr_in_flight:
            return False
        _rr_in_flight = True
        return True


def _rr_release():
    global _rr_in_flight
    with _RR_LOCK:
        _rr_in_flight = False


def _rr_sync_worker(cfg, client, now):
    """Background manual RR sync on its own DB connection. Same meta semantics
    as the weekly tg_tick sync; any Exception -> rr_last_error."""
    conn = None
    try:
        conn = p25_db.connect(cfg.db_path, init=False)
        try:
            rows = rr_import.fetch_moswin(client, conn, cfg.rr_zip, cfg.rr_sid)
            c = cfg.store(conn).rr_apply(rows, now)
            tg_store.set_meta(conn, "rr_last_sync", json.dumps(dict(c, ts=now, via="api")))
            tg_store.set_meta(conn, "rr_last_sync_ts", now)
            tg_store.set_meta(conn, "rr_last_error", "null")
            log(f"RR sync (manual) added={c['added']} updated={c['updated']}"
                f" unchanged={c['unchanged']}")
        except Exception as e:  # noqa: BLE001 - RRError, URLError, ValueError...
            log(f"RR sync (manual) failed: {e}")
            tg_store.set_meta(conn, "rr_last_error", json.dumps({"ts": now, "error": str(e)}))
    except Exception as e:  # noqa: BLE001 - DB open / meta write failed
        log(f"RR sync (manual) failed: {e}")
    finally:
        if conn is not None:
            conn.close()
        _rr_release()


def _export_rows(store, set_):
    rows = store.rows()
    if set_ == "diff":
        user = [r for r in rows if r["source"] == "user"]
        top = store.top_rids([r["tgid"] for r in user], 10)    # one grouped query
        for r in user:
            r["top_rids"] = top.get(r["tgid"], [])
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
    """-> (raw, None) or (None, (code, message))."""
    try:
        n = int(h.headers.get("Content-Length") or 0)
    except ValueError:
        return None, (400, "bad Content-Length")
    if n < 0:
        return None, (400, "bad Content-Length")
    if n > MAX_BODY:
        h.close_connection = True   # don't buffer the declared size
        return None, (413, "body too large (1 MB max)")
    return (h.rfile.read(n) if n else b""), None


def _internal(h, route, e):
    log(f"{route} failed: {e}")
    if not getattr(h, "_started", False):
        return h._json(500, {"error": "internal error"}) or True
    h.close_connection = True
    return True


def _id(name, s):
    """Route id -> int, ValueError (-> 400) outside the P25 range."""
    v = int(s)
    if not tg_overrides.key_ok(name, v):
        raise ValueError(f"{name} must be 1-{tg_overrides.KEY_MAX[name]}")
    return v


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
    raw, err = _read(h)
    if err:
        return h._json(err[0], {"error": err[1]}) or True
    # CSRF hardening: a cross-site <form> can only send urlencoded/multipart/
    # text/plain without a CORS preflight, so demand the real content types.
    ctype = (h.headers.get("Content-Type") or "").strip().lower()
    want = "text/csv" if r == "talkgroups/import" else "application/json"
    if not ctype.startswith(want):
        return h._json(415, {"error": f"Content-Type must be {want}"}) or True
    now = time.time()
    conn = None
    try:
        conn = p25_db.connect(cfg.db_path, init=False)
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
                try:
                    client = rr_import.client_from_env(cfg.rr_env)
                except Exception as e:  # noqa: BLE001 - unreadable rr.env
                    tg_store.set_meta(conn, "rr_last_error", json.dumps({"ts": now, "error": str(e)}))
                    log(f"RR sync (manual) failed: {e}")
                    return h._json(502, {"error": str(e)}) or True
                if client is None:
                    return h._json(409, {"error": "RR API: no app key — use CSV import"}) or True
                if not _rr_claim():
                    return h._json(409, {"error": "sync in progress"}) or True
                try:
                    threading.Thread(target=_rr_sync_worker, args=(cfg, client, now),
                                     daemon=True, name="rr-sync").start()
                except Exception:
                    _rr_release()
                    raise
                return h._json(202, {"started": True}) or True
            if r == "talkgroups/mark-submitted":
                ids = tg_export.select_tgids(store.rows(), d.get("set", "dirty"))
                return h._json(200, {"marked": store.mark_submitted(ids, now)}) or True
            if r == "talkgroups/commit":
                if not _COMMIT_LOCK.acquire(blocking=False):
                    return h._json(409, {"error": "commit in progress"}) or True
                try:
                    ok, msg = tg_git.commit_push(
                        cfg.git["repo"], cfg.git["url"], cfg.git["key"], cfg.git["branch"],
                        [(cfg.tg_over.path, "terraform/registry/talkgroup_overrides.csv"),
                         (cfg.rid_over.path, "terraform/registry/rid_overrides.csv")]
                        if os.path.exists(cfg.rid_over.path) else
                        [(cfg.tg_over.path, "terraform/registry/talkgroup_overrides.csv")],
                        "registry: update MOSWIN talkgroup overrides (p25-archive)")
                finally:
                    _COMMIT_LOCK.release()
                tg_store.set_meta(conn, "git_last", json.dumps({"ts": now, "ok": ok, "message": msg}))
                return h._json(200, {"ok": ok, "message": msg}) or True
            m = re.fullmatch(r"talkgroups/(\d+)/accept", r)
            if m:
                return h._json(200, store.accept(_id("tgid", m[1]), d.get("from"), now)) or True
            m = re.fullmatch(r"talkgroups/(\d+)", r)
            if m:
                return h._json(200, store.save_override(_id("tgid", m[1]), d, now)) or True
            m = re.fullmatch(r"radios/(\d+)", r)
            if m:
                return h._json(200, store.set_rid(_id("rid", m[1]), d)) or True
            return h._json(404, {"error": "not found"}) or True
        except ValueError as e:
            return h._json(400, {"error": str(e)}) or True
    except Exception as e:  # noqa: BLE001
        return _internal(h, "POST " + r, e)
    finally:
        if conn is not None:
            conn.close()


def handle_delete(h, cfg, path):
    m = re.fullmatch(r"/api/archive/talkgroups/(\d+)/override", path)
    if not m:
        return False
    conn = None
    try:
        conn = p25_db.connect(cfg.db_path, init=False)
        store = cfg.store(conn)
        try:
            store.delete_override(_id("tgid", m[1]))
        except ValueError as e:
            return h._json(400, {"error": str(e)}) or True
        return h._json(200, store.resolve(int(m[1]))) or True
    except Exception as e:  # noqa: BLE001
        return _internal(h, "DELETE override", e)
    finally:
        if conn is not None:
            conn.close()
