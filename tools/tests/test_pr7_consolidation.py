"""Tests for PR 7 single-stack monorepo consolidation."""

import importlib.util
from pathlib import Path
import subprocess

PLATFORM_ROOT = Path(__file__).resolve().parents[2]
RADIO_APP_DIR = PLATFORM_ROOT / "terraform" / "modules" / "radio-compute" / "app"
SCANNER_APP_DIR = PLATFORM_ROOT / "terraform" / "modules" / "scanner-compute" / "app"


def _load_validate_registry():
    path = PLATFORM_ROOT / "tools" / "validate_registry.py"
    spec = importlib.util.spec_from_file_location("validate_registry_pr7", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_guard_sources_self_contained() -> None:
    vr = _load_validate_registry()
    for rel in vr.GUARD_SOURCES:
        assert not rel.startswith(".."), f"external sibling path remains: {rel}"
        assert (PLATFORM_ROOT / rel).is_file(), f"missing guard source: {rel}"


def test_consolidated_app_files_present() -> None:
    for p in (
        RADIO_APP_DIR / "app.py",
        RADIO_APP_DIR / "authz.py",
        RADIO_APP_DIR / "wbfm_stream.py",
        RADIO_APP_DIR / "stream_health.py",
        SCANNER_APP_DIR / "scanner_api.py",
        SCANNER_APP_DIR / "transcribe.py",
        PLATFORM_ROOT / "tools" / "whisper-svc" / "whisper_service.py",
        PLATFORM_ROOT / "docs" / "UNIFIED_GUI_DESIGN.md",
    ):
        assert p.is_file(), f"missing consolidated file: {p}"


def test_imported_apps_match_nothing_else(tmp_path) -> None:
    """The app trees are deployed as-is by tools/deploy-*.sh: no stray bytecode."""
    for d in (RADIO_APP_DIR, SCANNER_APP_DIR):
        tracked = subprocess.run(["git", "ls-files", str(d)], cwd=PLATFORM_ROOT,
                                 capture_output=True, text=True).stdout.split()
        assert tracked and not [f for f in tracked if "__pycache__" in f or f.endswith(".pyc")]


def test_provision_and_deploy_scripts() -> None:
    radio_tpl = (PLATFORM_ROOT / "terraform" / "modules" / "radio-compute" / "provision-radio.sh.tpl").read_text(
        encoding="utf-8"
    )
    assert "usermod -aG systemd-journal radio" in radio_tpl
    for tpl in ("radio-compute/provision-radio.sh.tpl", "scanner-compute/provision-scanner.sh.tpl",
                "radio-compute/main.tf"):
        text = (PLATFORM_ROOT / "terraform" / "modules" / tpl).read_text(encoding="utf-8")
        assert "repo's own deploy.sh" not in text and "repo's deploy.sh" not in text \
            and "repo's v2/deploy.sh" not in text, f"{tpl} still points at a retired deploy.sh"

    for script in ("tools/deploy-radio.sh", "tools/deploy-scanner.sh"):
        res = subprocess.run(["bash", "-n", str(PLATFORM_ROOT / script)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed for {script}: {res.stderr}"


def _fake_ssh(tmp_path):
    """An `ssh` that runs its last argument the way a remote login shell would."""
    fake = tmp_path / "bin" / "ssh"
    fake.parent.mkdir()
    fake.write_text('#!/bin/bash\nfor a; do last="$a"; done\nexec bash -c "$last"\n')
    fake.chmod(0o755)
    return {"PATH": f"{fake.parent}:/usr/bin:/bin", "HOME": str(tmp_path)}


def test_deploy_radio_remote_script_keeps_errexit(tmp_path) -> None:
    """Through the jump host or direct, the remote script must stop at the first
    failure - not carry on to restart sdr-tuner after a failed unpack."""
    src = (PLATFORM_ROOT / "tools" / "deploy-radio.sh").read_text(encoding="utf-8")
    marker = tmp_path / "restarted"
    # Fail at the unpack step; the stand-in for the restart must never run.
    src = src.replace('tar -xzf - -C "$tmp"', 'cat >/dev/null; false')
    src = src.replace("systemctl restart sdr-tuner.service", f"touch {marker}")
    assert "false" in src and str(marker) in src
    script = tmp_path / "deploy-radio.sh"
    script.write_text(src)
    (tmp_path / "terraform" / "modules" / "radio-compute" / "app").mkdir(parents=True)
    for jump in ("deploy@jump", ""):
        env = dict(_fake_ssh(tmp_path) if not (tmp_path / "bin").exists()
                   else {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "HOME": str(tmp_path)},
                   DEPLOY_JUMP=jump)
        res = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True,
                             cwd=tmp_path)
        assert res.returncode != 0, f"jump={jump!r}: failure was masked\n{res.stdout}{res.stderr}"
        assert not marker.exists(), f"jump={jump!r}: restart ran after a failed unpack"
        assert "BASH_VERSINFO" not in res.stdout, "remote shell dumped its variables"
