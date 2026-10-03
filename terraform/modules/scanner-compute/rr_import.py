"""RadioReference talkgroup import: CSV (RR export / trunk-recorder) + SOAP.
platform-managed — terraform re-apply rewrites it.

The SOAP client needs an RR Premium account AND an RR-issued app key, read
from RR_ENV (/etc/scanner-compute/rr.env: RR_USER, RR_PASS, RR_APP_KEY). No
key -> disabled; CSV import still works. Respect RR terms: one sync per
RR_SYNC_DAYS, results cached in archive.db, no polling.
"""
import csv
import http.client
import io
import os
import re
import sys
import urllib.error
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
    cols = None
    for rec in reader:
        if not rec or not any(c.strip() for c in rec):
            continue
        if cols is None:
            mapped = [_HEADER_MAP.get(c.strip().lower()) for c in rec]
            first = rec[0].strip()
            if "tgid" in mapped and not (first.isascii() and first.isdecimal()):
                cols = mapped
                continue
            cols = COLUMNS
        d = {k: rec[i].strip() for i, k in enumerate(cols) if k and i < len(rec)}
        tgid_str = d.get("tgid", "")
        if not tgid_str.isascii() or not tgid_str.isdecimal():
            skipped.append({"line": reader.line_num, "error": "Decimal is not a number"})
            continue
        tgid = int(tgid_str)
        if tgid < 1 or tgid > 65535:
            skipped.append({"line": reader.line_num, "error": "Decimal out of range 1-65535"})
            continue
        if not d.get("alpha_tag"):
            skipped.append({"line": reader.line_num, "error": "Alpha Tag empty"})
            continue
        rows.append({"tgid": tgid, "alpha_tag": d["alpha_tag"][:32],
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
                if line.startswith("export "):
                    line = line[7:].strip()
                k, v = line.split("=", 1)
                v = v.strip()
                # Strip only ONE matching pair of quotes
                if (v.startswith('"') and v.endswith('"') and len(v) >= 2) or \
                   (v.startswith("'") and v.endswith("'") and len(v) >= 2):
                    v = v[1:-1]
                out[k.strip()] = v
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
                data = resp.read(20 * 1024 * 1024 + 1)
                if len(data) > 20 * 1024 * 1024:
                    raise RRError(f"{method}: response too large")
                root = ET.fromstring(data)
        except urllib.error.HTTPError as e:
            # RR returns faults with HTTP 500; parse the body for Fault
            try:
                fault_data = e.read(20 * 1024 * 1024 + 1)
                if len(fault_data) > 20 * 1024 * 1024:
                    raise RRError(f"{method}: HTTP {e.code} (response too large)")
                fault_root = ET.fromstring(fault_data)
                fault = _find(fault_root, "Fault")
                if fault:
                    raise RRError(f"{method}: {_text(fault[0], 'faultstring') or 'SOAP fault'}")
            except ET.ParseError:
                pass
            raise RRError(f"{method}: HTTP {e.code}") from e
        except http.client.HTTPException as e:
            raise RRError(f"{method}: {e}") from e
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
            if sid.isascii() and sid.isdecimal() and MOSWIN_RE.search(name):
                return int(sid)
        raise RRError("MOSWIN not in this county's trunked-system list;"
                      " set RR_SID in /etc/scanner-compute/p25-archive.env")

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
            if not dec.isascii() or not dec.isdecimal():
                continue
            tgid = int(dec)
            if tgid < 1 or tgid > 65535:
                continue
            tag_ids = [e.text.strip() for e in _find(item, "tagId") if e.text]
            rows.append({"tgid": tgid, "alpha_tag": _text(item, "tgAlpha")[:32],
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
