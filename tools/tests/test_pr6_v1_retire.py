"""Tests for PR 6 V1 retirement in platform (p25.rg2.io, csdr, dead wxsat)."""

import json
from pathlib import Path

PLATFORM_ROOT = Path(__file__).resolve().parents[2]


def test_p25_host_retired_from_auth_registry() -> None:
    auth = json.loads((PLATFORM_ROOT / "terraform" / "registry" / "auth.json").read_text(encoding="utf-8"))
    assert "p25.rg2.io" not in auth["hosts"]


def test_radio_compute_drops_csdr_and_wxsat_provisioning() -> None:
    tpl = (PLATFORM_ROOT / "terraform" / "modules" / "radio-compute" / "provision-radio.sh.tpl").read_text(
        encoding="utf-8"
    )
    assert "csdr (build-if-absent)" not in tpl
    assert "jketterl/csdr" not in tpl
    assert "csdr=$(command -v csdr" not in tpl
    assert "wxsat_enabled" not in tpl

    main_tf = (PLATFORM_ROOT / "terraform" / "modules" / "radio-compute" / "main.tf").read_text(
        encoding="utf-8"
    )
    assert 'resource "null_resource" "wxsat_retire"' in main_tf
    assert "wxsat_scheduler_py" not in main_tf


def test_dead_wxsat_files_removed_and_retire_guards_kept() -> None:
    pi_wxsat = PLATFORM_ROOT / "terraform" / "modules" / "pi-wxsat"
    for name in (
        "provision-wxsat.sh.tpl",
        "orbcomm_predict.py",
        "wxsat_capture_pi.sh",
        "wxsat_downtime.py",
        "wxsat_orbcomm.py",
        "wxsat_scheduler_pi.py",
    ):
        assert not (pi_wxsat / name).exists(), f"should be removed: pi-wxsat/{name}"
    assert (pi_wxsat / "wxsat_retire.sh").exists()
    assert (pi_wxsat / "tests" / "test_wxsat_retire.sh").exists()
    pi_main = (pi_wxsat / "main.tf").read_text(encoding="utf-8")
    assert 'resource "null_resource" "retire"' in pi_main
    assert 'resource "null_resource" "provision"' not in pi_main

    rc = PLATFORM_ROOT / "terraform" / "modules" / "radio-compute"
    for name in (
        "wxsat_capture_rack.sh",
        "wxsat_live.py",
        "wxsat_live_relay.py",
        "wxsat_notify.py",
        "wxsat_predict.py",
        "wxsat_record_rtltcp.py",
        "wxsat_scheduler.py",
        "wxsat_sync.py",
    ):
        assert not (rc / name).exists(), f"should be removed: radio-compute/{name}"
