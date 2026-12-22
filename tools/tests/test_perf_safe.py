"""Tests for PR 8 performance, latency, reliability, SQLite, and SD-wear fixes."""

import importlib.util
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

PLATFORM_ROOT = Path(__file__).resolve().parents[2]
SCANNER_DIR = PLATFORM_ROOT / "terraform" / "modules" / "scanner-compute"


def _read(rel: str) -> str:
    return (PLATFORM_ROOT / rel).read_text(encoding="utf-8")


def test_icecast_per_mount_burst_sizes() -> None:
    tpl = _read("terraform/modules/distribution/provision-icecast.sh.tpl")
    assert "<burst-size>65536</burst-size>" in tpl
    assert "<burst-size>262144</burst-size>" not in tpl.split('else\n', 1)[1]
    for mount in ("/wx.mp3", "/ems.mp3", "/ems-filtered.mp3", "/scanner-atc.mp3"):
        assert f"<mount-name>{mount}</mount-name>" in tpl
    assert tpl.count("<burst-size>8192</burst-size>") >= 4


def test_sqlite_indexes_sync_normal_and_tg_store_cache() -> None:
    if str(SCANNER_DIR) not in sys.path:
        sys.path.insert(0, str(SCANNER_DIR))
    import p25_db
    import tg_overrides
    import tg_store

    with tempfile.TemporaryDirectory() as d:
        db_path = Path(d) / "archive.db"
        conn = p25_db.connect(str(db_path), init=True)
        try:
            sync = conn.execute("PRAGMA synchronous").fetchone()[0]
            assert sync == 1  # NORMAL
            idxs = {r[1] for r in conn.execute("PRAGMA index_list('calls')").fetchall()}
            assert "calls_tgid_start" in idxs

            tg_store.init(conn)
            lk_idxs = {r[1] for r in conn.execute("PRAGMA index_list('tg_rid_links')").fetchall()}
            assert "tg_rid_links_rid" in lk_idxs

            ov = tg_overrides.OverrideFile(str(Path(d) / "tg_overrides.csv"), tg_overrides.TG_FIELDS)
            rov = tg_overrides.OverrideFile(str(Path(d) / "rid_overrides.csv"), tg_overrides.RID_FIELDS)
            st = tg_store.TgStore(conn, ov, rov, infer=False, tags_path=str(Path(d) / "tags.tsv"))

            calls = 0
            orig_load = ov.load

            def counting_load():
                nonlocal calls
                calls += 1
                return orig_load()

            ov.load = counting_load
            res1 = st.resolve_all()
            res2 = st.resolve_all()
            assert calls == 1  # second call served from cache
            assert res1 == res2

            # Mutating returned dict must not corrupt cache.
            res2[999999] = {"label": "corrupt"}
            res3 = st.resolve_all()
            assert 999999 not in res3
            assert calls == 1

            # save_override invalidates cache immediately.
            st.save_override(4229, {"alpha_tag": "Jackson PD"}, 1000.0)
            res4 = st.resolve_all()
            assert calls >= 2
            assert res4[4229]["alpha_tag"] == "Jackson PD"

            # External DB connection change invalidates via db/wal stat stamp.
            other = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                other.execute("INSERT OR REPLACE INTO talkgroups(tgid, rr_alpha_tag) VALUES(5000, 'Ext TG')")
            finally:
                other.close()
            calls_before = calls
            res5 = st.resolve_all()
            assert calls > calls_before
            assert 5000 in res5
        finally:
            conn.close()


def test_lxc_memory_and_pi_source_buffers() -> None:
    scanner = _read("terraform/modules/scanner-compute/main.tf")
    assert "memory_mb = 4096" in scanner and "cores     = 2" in scanner
    assert "memory_mb = 4096" in _read("terraform/modules/goes-archive/main.tf")
    src = _read("terraform/modules/pi-source/provision-source.sh.tpl")
    assert "net.core.rmem_max=104857600" in src and "Storage=volatile" not in src
