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


def test_radio_compute_uses_zero_lookahead_dynaudnorm() -> None:
    tpl = _read("terraform/modules/radio-compute/provision-radio.sh.tpl")
    assert "loudnorm=I=-16" not in tpl
    assert tpl.count("dynaudnorm=f=150:g=15:p=0.9:m=10:s=12,alimiter=limit=0.84:attack=5:release=50") == 2


def test_pi_source_buffers_and_volatile_journald() -> None:
    tpl = _read("terraform/modules/pi-source/provision-source.sh.tpl")
    assert "/etc/sysctl.d/10-sdr-source.conf" in tpl
    assert "net.core.rmem_max=104857600" in tpl
    assert "net.core.wmem_max=104857600" in tpl
    assert "Storage=volatile" in tpl
    assert "RuntimeMaxUse=64M" in tpl


def test_pi_acquisition_watchdog_no_usbreset_and_volatile_journald() -> None:
    main_tf = _read("terraform/modules/pi-acquisition/main.tf")
    tpl = _read("terraform/modules/pi-acquisition/provision-pi.sh.tpl")
    assert "pi_source_watch.py" in main_tf
    assert "/usr/local/sbin/sdr-source-watch.py" in tpl
    assert "WATCH_USB_RESET=no" in tpl
    assert "sdr-source-watch.timer" in tpl
    assert "Storage=volatile" in tpl


def test_observability_tmpfs_textfile_dir() -> None:
    inst = _read("terraform/modules/observability/install-observability.sh")
    timers = _read("terraform/modules/observability/platform-timers.sh")
    assert "TEXTFILE_DIR=/run/prometheus/node-exporter" in inst
    assert "/etc/tmpfiles.d/prometheus-node-exporter.conf" in inst
    assert "ExecStartPre=/bin/mkdir -p" in inst
    assert "/run/prometheus/node-exporter" in timers


def test_pi_goes_tmpfs_and_volatile_journald() -> None:
    vars_tf = _read("terraform/modules/pi-goes/variables.tf")
    main_tf = _read("terraform/modules/pi-goes/main.tf")
    tpl = _read("terraform/modules/pi-goes/provision-goes.sh.tpl")
    assert 'variable "output_tmpfs_mb"' in vars_tf
    assert "default     = 2048" in vars_tf
    assert "output_tmpfs_mb    = var.output_tmpfs_mb" in main_tf
    assert "# platform-managed pi-goes tmpfs" in tpl
    assert "Storage=volatile" in tpl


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


def test_lxc_sizing_and_gr_osmosdr_helper() -> None:
    sc = _read("terraform/modules/scanner-compute/main.tf")
    ga = _read("terraform/modules/goes-archive/main.tf")
    assert "cores     = 4" in sc
    assert "memory_mb = 4096" in sc
    assert "memory_mb = 4096" in ga

    script = PLATFORM_ROOT / "tools" / "build-gr-osmosdr-tcp.sh"
    assert script.is_file()
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "remote:prot" in script.read_text(encoding="utf-8")
