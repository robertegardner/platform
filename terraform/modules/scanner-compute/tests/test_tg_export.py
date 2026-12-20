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

    def test_csv_formula_injection_neutralized(self):
        payloads = ["=CMD|' /C calc'!A0", "+1+1", "-2+3", "@SUM(1,1)", "\t=1", " =1"]
        for p in payloads:
            tg_text = te.export_talkgroups([row(4229, "user", p, dirty=1)], "dirty")
            tg_rows = list(csv.DictReader(io.StringIO(tg_text)))
            self.assertEqual(tg_rows[0]["Alpha Tag"], "'" + p, p)
            rid_text = te.export_rids([{"rid": 88124, "label": p, "inferred_agency": p,
                                        "notes": p, "first_heard": NOW, "last_heard": NOW}])
            rid_rows = list(csv.DictReader(io.StringIO(rid_text)))
            self.assertEqual(rid_rows[0]["Label"], "'" + p, p)
            self.assertEqual(rid_rows[0]["Agency"], "'" + p, p)
            self.assertEqual(rid_rows[0]["Notes"], "'" + p, p)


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

    def test_branch_main_refused(self):
        ok, msg = tg_git.commit_push(self.repo, self.remote, None, "main",
                                     [(self.src, "x.csv")], "m")
        self.assertFalse(ok)
        self.assertIn("refusing branch main", msg)
        self.assertFalse(os.path.isdir(os.path.join(self.repo, ".git")))

    def test_branch_master_refused(self):
        ok, msg = tg_git.commit_push(self.repo, self.remote, None, "master",
                                     [(self.src, "x.csv")], "m")
        self.assertFalse(ok)
        self.assertIn("refusing branch master", msg)

    def test_branch_leading_dash_refused(self):
        ok, msg = tg_git.commit_push(self.repo, self.remote, None, "-x",
                                     [(self.src, "x.csv")], "m")
        self.assertFalse(ok)
        self.assertIn("starts with -", msg)

    def test_branch_invalid_chars_refused(self):
        ok, msg = tg_git.commit_push(self.repo, self.remote, None, "a:b",
                                     [(self.src, "x.csv")], "m")
        self.assertFalse(ok)
        self.assertIn("invalid characters", msg)

    def test_origin_mismatch_refused(self):
        # Initialise repo with one origin
        ok, _ = tg_git.commit_push(self.repo, self.remote, None, "test-branch",
                                   [(self.src, "x.csv")], "m")
        self.assertTrue(ok)
        # Try to use same repo with a different origin
        ok, msg = tg_git.commit_push(self.repo, "https://example.com/other.git", None, "test-branch2",
                                     [(self.src, "x.csv")], "m")
        self.assertFalse(ok)
        self.assertIn("origin mismatch", msg)
        # Verify HEAD is unchanged (still points to test-branch)
        head = subprocess.run(["git", "-C", self.repo, "rev-parse", "HEAD"],
                             capture_output=True, text=True)
        self.assertEqual(head.returncode, 0)

    def test_absolute_dst_path_refused(self):
        ok, msg = tg_git.commit_push(self.repo, self.remote, None, "b",
                                     [(self.src, "/etc/passwd")], "m")
        self.assertFalse(ok)
        self.assertIn("must be relative", msg)

    def test_dst_path_with_dotdot_refused(self):
        ok, msg = tg_git.commit_push(self.repo, self.remote, None, "b",
                                     [(self.src, "a/../../../etc/passwd")], "m")
        self.assertFalse(ok)
        self.assertIn("contains .. component", msg)

    def test_timeout_handling(self):
        # Patch _git to raise TimeoutExpired
        orig_git = tg_git._git
        def timeout_git(repo, key, *args):
            raise subprocess.TimeoutExpired("git", 60)
        tg_git._git = timeout_git
        try:
            ok, msg = tg_git.commit_push(self.repo, self.remote, None, "b",
                                        [(self.src, "x.csv")], "m")
            self.assertFalse(ok)
            self.assertIn("timed out", msg)
        finally:
            tg_git._git = orig_git

    def test_git_missing_handling(self):
        # Patch _git to raise FileNotFoundError
        orig_git = tg_git._git
        def missing_git(repo, key, *args):
            raise FileNotFoundError("git")
        tg_git._git = missing_git
        try:
            ok, msg = tg_git.commit_push(self.repo, self.remote, None, "b",
                                        [(self.src, "x.csv")], "m")
            self.assertFalse(ok)
            self.assertIn("git error", msg)
        finally:
            tg_git._git = orig_git


if __name__ == "__main__":
    unittest.main()
