"""Tests for the tuner's /api/fm-mode endpoint and fm-multi in /api/stack-state."""

import importlib.util
from pathlib import Path
import sys
from unittest import mock

PLATFORM_ROOT = Path(__file__).resolve().parents[2]
RADIO_APP_DIR = PLATFORM_ROOT / "terraform" / "modules" / "radio-compute" / "app"


def _load_radio_app(monkeypatch):
    monkeypatch.setenv("ICECAST_PASS", "test-icecast-pass")
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1/32,192.168.40.47/32")
    monkeypatch.syspath_prepend(str(RADIO_APP_DIR))
    sys.modules.pop("app", None)
    spec = importlib.util.spec_from_file_location("app", RADIO_APP_DIR / "app.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["app"] = mod
    spec.loader.exec_module(mod)
    return mod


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
            "/fm-99_3.mp3": {"listeners": 2, "title": "KZIM"},
            "/fm-100_7.mp3": {"listeners": 0, "title": "KBDZ"},
            "/fm-duck.mp3": {"listeners": 1, "title": "Main"},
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
    assert "/fm-99_3.mp3" in mounts and mounts["/fm-99_3.mp3"]["multi"] is True
    assert "/fm-100_7.mp3" in mounts and mounts["/fm-100_7.mp3"]["listeners"] == 0
    # the talk-ducked relay is not a station
    assert "/fm-duck.mp3" not in mounts


def test_sudoers_grants_exactly_the_two_modes() -> None:
    tpl = (PLATFORM_ROOT / "terraform" / "modules" / "radio-compute" / "provision-radio.sh.tpl").read_text(
        encoding="utf-8")
    assert "/usr/local/sbin/fm-mode multi, /usr/local/sbin/fm-mode single" in tpl
