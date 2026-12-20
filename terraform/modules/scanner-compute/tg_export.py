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
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(val):
    """Neutralize spreadsheet formula injection in string CSV cells."""
    if not isinstance(val, str) or not val:
        return val
    if val[0] in _FORMULA_PREFIXES or val.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + val
    return val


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
        w.writerow([_csv_safe(v) for v in out])
    return buf.getvalue()


def export_rids(radios):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(RID_HEADER)
    for r in sorted(radios, key=lambda x: x["rid"]):
        w.writerow([_csv_safe(v) for v in (
            r["rid"], r.get("label") or "", r.get("inferred_agency") or "",
            r.get("notes") or "", _ts(r.get("first_heard")), _ts(r.get("last_heard")),
        )])
    return buf.getvalue()
