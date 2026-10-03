"""rr_import: CSV formats + SOAP envelope/parse against fixtures (no network)."""
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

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

    def test_unicode_digits_skipped(self):
        rows, sk = rr.parse_csv(RR_HDR + "²,1,X,D,,,\n4203,106b,Y,D,,,\n")
        self.assertEqual([r["tgid"] for r in rows], [4203])
        self.assertEqual(len(sk), 1)
        self.assertIn("not a number", sk[0]["error"])

    def test_tgid_out_of_range(self):
        rows, sk = rr.parse_csv(RR_HDR + "0,1,Zero,D,,,\n4203,106b,Good,D,,,\n70000,1,Big,D,,,\n")
        self.assertEqual([r["tgid"] for r in rows], [4203])
        errors = [s["error"] for s in sk]
        self.assertIn("Decimal out of range 1-65535", errors)

    def test_multiline_description_line_numbers(self):
        csv_text = RR_HDR + '4203,106b,Cape,"D","Line\nOne",Tag,Cat\n4229,1085,PD,D,Desc,Tag,Cat\n'
        rows, sk = rr.parse_csv(csv_text)
        self.assertEqual([r["tgid"] for r in rows], [4203, 4229])
        self.assertEqual(sk, [])

    def test_headerless_csv_unicode_digit_first_cell(self):
        """Headerless CSV with ² in first cell: skip line 1, import line 2"""
        rows, sk = rr.parse_csv('²,1,X,D,,,\n4203,1,Y,D,,,\n')
        self.assertEqual([r["tgid"] for r in rows], [4203])
        self.assertEqual([s["line"] for s in sk], [1])

    def test_headerless_csv_alpha_first_cell(self):
        """Headerless CSV with abc in first cell: skip line 1, import line 2"""
        rows, sk = rr.parse_csv('abc,1,X,D,,,\n4203,1,Y,D,,,\n')
        self.assertEqual([r["tgid"] for r in rows], [4203])
        self.assertEqual([s["line"] for s in sk], [1])

    def test_multiline_then_bad_row_line_numbers(self):
        """Bad row after multiline quoted field: line_num is physical line where record ends"""
        csv_text = RR_HDR + '4203,106b,Cape,"D","Line\nOne",Tag,Cat\nabc,1,Bad,D,,,\n4229,1085,Good,D,,,\n'
        rows, sk = rr.parse_csv(csv_text)
        self.assertEqual([r["tgid"] for r in rows], [4203, 4229])
        self.assertEqual([s["line"] for s in sk], [4])  # Bad row is on line 4 (after multiline record)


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

    def test_creds_quote_handling(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write('export RR_USER=alice\n')
            f.write('RR_PASS=p"x"\n')
            f.write('RR_APP_KEY="ab"\n')
        try:
            creds = rr.load_creds(f.name)
            self.assertEqual(creds["RR_USER"], "alice")
            self.assertEqual(creds["RR_PASS"], 'p"x"')
            self.assertEqual(creds["RR_APP_KEY"], "ab")
        finally:
            os.unlink(f.name)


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

    def test_find_sid_missing_names_env_file(self):
        empty = env("<ns1:getCountyInfoResponse><return><trsList></trsList></return>"
                    "</ns1:getCountyInfoResponse>")
        with patch.dict(FIXTURES, {"getCountyInfo": empty}):
            with self.assertRaisesRegex(
                    rr.RRError, "set RR_SID in /etc/scanner-compute/p25-archive.env"):
                self.client.find_moswin_sid("63701")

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

    def test_http_500_fault(self):
        fault = env("<SOAP-ENV:Fault><faultcode>x</faultcode><faultstring>Invalid appKey"
                    "</faultstring></SOAP-ENV:Fault>")
        def opener_500(req, timeout=None):
            raise urllib.error.HTTPError("http://test", 500, "Server Error", {}, io.BytesIO(fault))
        c = rr.RRClient("u", "p", "k", opener=opener_500)
        with self.assertRaisesRegex(rr.RRError, "Invalid appKey"):
            c.call("getTag", [])


if __name__ == "__main__":
    unittest.main()
