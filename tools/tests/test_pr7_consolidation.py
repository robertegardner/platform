"""Tests for PR 7 single-stack monorepo consolidation."""

import importlib.util
from pathlib import Path
import subprocess
import sys
from unittest import mock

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


def _load_radio_app(monkeypatch):
    monkeypatch.setenv("ICECAST_PASS", "test-icecast-pass")
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1/32,192.168.40.49/32")
    monkeypatch.syspath_prepend(str(RADIO_APP_DIR))
    sys.modules.pop("app", None)
    spec = importlib.util.spec_from_file_location("app", RADIO_APP_DIR / "app.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["app"] = mod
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


def test_fm_mode_get_and_post(monkeypatch) -> None:
    mod = _load_radio_app(monkeypatch)
    client = mod.app.test_client()
    lan = {"REMOTE_ADDR": "192.168.6.50"}
    hdr = {"Origin": "http://localhost"}

    # GET single
    monkeypatch.setattr(mod, "is_active", lambda s: "active" if s == mod.SERVICE else "inactive")
    r = client.get("/api/fm-mode", environ_base=lan)
    assert r.status_code == 200
    assert r.get_json()["mode"] == "single"
    assert r.get_json()["stations"] == []

    # GET idle
    monkeypatch.setattr(mod, "is_active", lambda s: "inactive")
    r = client.get("/api/fm-mode", environ_base=lan)
    assert r.status_code == 200
    assert r.get_json()["mode"] == "idle"

    # GET multi with mocked stations
    monkeypatch.setattr(mod, "is_active", lambda s: "active" if s == mod.FM_MULTI_SERVICE else "inactive")
    fake_resp = mock.MagicMock(status_code=200)
    fake_resp.json.return_value = {"stations": [{"freq": 99.3, "mount": "/fm-993.mp3"}]}
    monkeypatch.setattr(mod.requests, "get", lambda *a, **kw: fake_resp)
    r = client.get("/api/fm-mode", environ_base=lan)
    assert r.status_code == 200
    body = r.get_json()
    assert body["mode"] == "multi"
    assert body["stations"] == [{"freq": 99.3, "mount": "/fm-993.mp3"}]

    # POST invalid mode -> 400
    r = client.post("/api/fm-mode", json={"mode": "bogus"}, headers=hdr, environ_base=lan)
    assert r.status_code == 400

    # POST missing CSRF JSON header -> 415
    r = client.post("/api/fm-mode", data="mode=multi", headers=hdr, environ_base=lan)
    assert r.status_code == 415

    # POST valid multi -> runs sudo /usr/local/sbin/fm-mode multi
    run_mock = mock.MagicMock(return_value=mock.MagicMock(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(mod.subprocess, "run", run_mock)
    r = client.post("/api/fm-mode", json={"mode": "multi"}, headers=hdr, environ_base=lan)
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    assert run_mock.call_args[0][0] == ["sudo", "/usr/local/sbin/fm-mode", "multi"]

    # POST valid single -> runs sudo /usr/local/sbin/fm-mode single
    r = client.post("/api/fm-mode", json={"mode": "single"}, headers=hdr, environ_base=lan)
    assert r.status_code == 200
    assert run_mock.call_args[0][0] == ["sudo", "/usr/local/sbin/fm-mode", "single"]


def test_stack_state_reports_fm_multi(monkeypatch) -> None:
    mod = _load_radio_app(monkeypatch)
    client = mod.app.test_client()
    lan = {"REMOTE_ADDR": "192.168.6.50"}

    monkeypatch.setattr(
        mod,
        "_icecast_mounts",
        lambda: {
            "/fm.mp3": {"listeners": 1, "title": "Main"},
            "/fm-993.mp3": {"listeners": 2, "title": "KZIM"},
            "/fm-1007.mp3": {"listeners": 0, "title": "KBDZ"},
        },
    )
    monkeypatch.setattr(mod, "current_tune", lambda: ("99.3", "fm", False, 0))
    monkeypatch.setattr(mod, "_active_source", lambda: "dx-r2")
    monkeypatch.setattr(mod, "_r2_mode", lambda: "noaa")
    monkeypatch.setattr(mod, "is_active", lambda s: "active" if s == mod.FM_MULTI_SERVICE else "inactive")

    r = client.get("/api/stack-state", environ_base=lan)
    assert r.status_code == 200
    data = r.get_json()
    assert data["fm_mode"] == "multi"
    assert data["devices"]["dx-r2"] == {"role": "fm-multi", "busy": True}
    mounts = {s["mount"]: s for s in data["streams"]}
    assert "/fm-993.mp3" in mounts and mounts["/fm-993.mp3"]["multi"] is True
    assert "/fm-1007.mp3" in mounts and mounts["/fm-1007.mp3"]["listeners"] == 0


def test_provision_radio_and_wx_page_and_deploy_scripts() -> None:
    radio_tpl = (PLATFORM_ROOT / "terraform" / "modules" / "radio-compute" / "provision-radio.sh.tpl").read_text(
        encoding="utf-8"
    )
    assert "/usr/local/sbin/fm-mode multi" in radio_tpl
    assert "/usr/local/sbin/fm-mode single" in radio_tpl
    assert "usermod -aG systemd-journal radio" in radio_tpl
    assert "radiod stays on radio-compute" in radio_tpl

    wx_tpl = (PLATFORM_ROOT / "terraform" / "modules" / "wx-page" / "provision-wx-page.sh.tpl").read_text(
        encoding="utf-8"
    )
    assert "location = /api/alert" in wx_tpl
    assert "proxy_pass http://${alert_upstream}/api/alert;" in wx_tpl
    assert "ALERT_API=http://${alert_upstream}" in wx_tpl

    for script in ("tools/deploy-radio.sh", "tools/deploy-scanner.sh"):
        res = subprocess.run(["bash", "-n", str(PLATFORM_ROOT / script)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed for {script}: {res.stderr}"
