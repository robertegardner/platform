"""Static and behavioral checks for PR 5 security hardening (S-10, S-14, S-16)."""

from http.server import HTTPServer
import importlib.util
from pathlib import Path
import re
import threading
import urllib.request

import pytest

PLATFORM_ROOT = Path(__file__).resolve().parents[2]
MODULES = PLATFORM_ROOT / "terraform" / "modules"


def _read(rel_path: str) -> str:
    return (PLATFORM_ROOT / rel_path).read_text(encoding="utf-8")


def _extract_unit(text: str, unit_name: str) -> str:
    m = re.search(
        rf"cat\s*>\s*/etc/systemd/system/{re.escape(unit_name)}\s*<<'EOF'\n(.*?)\nEOF",
        text,
        re.S,
    )
    assert m, f"unit {unit_name} heredoc not found"
    return m.group(1)


@pytest.mark.parametrize(
    "tpl",
    [
        "terraform/modules/pi-acquisition/provision-pi.sh.tpl",
        "terraform/modules/pi-source/provision-source.sh.tpl",
        "terraform/modules/indoor-acquisition/provision-indoor.sh.tpl",
    ],
)
def test_sdr_source_nftables_guard(tpl: str) -> None:
    text = _read(tpl)
    assert "/etc/sdr-firewall.nft" in text
    assert "table inet sdr_guard" in text
    assert "policy accept;" in text
    assert "192.168.6.0/24" in text
    assert "100.64.0.0/10" in text
    assert "1234-1235" in text
    assert "55001-55010" in text
    assert "flush ruleset" not in text
    unit = _extract_unit(text, "sdr-firewall.service")
    assert "/etc/sdr-firewall.nft" in unit
    assert "delete table inet sdr_guard" in unit
    assert "systemctl enable sdr-firewall.service" in text


def test_adsb_feeder_docker_user_guard() -> None:
    text = _read("terraform/modules/adsb-feeder/provision-adsb-feeder.sh.tpl")
    assert "systemctl disable nftables" in text
    assert "nft flush ruleset" in text  # comment only; ensure not executed
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("#"):
            assert "flush ruleset" not in stripped
    assert "/usr/local/sbin/adsb-ingest-guard.sh" in text
    assert "iptables -F DOCKER-USER" in text
    assert "tcp:30004" in text
    assert "tcp:30978" in text
    assert "udp:5550" in text
    assert "udp:5555" in text
    assert "udp:10110" in text
    assert "--ctorigdstport 8101" in text
    assert "192.168.6.0/24" in text
    assert "100.64.0.0/10" in text
    assert "$${spec%%:*}" in text
    assert "$${spec##*:}" in text
    assert "iptables -A DOCKER-USER -j RETURN" in text
    unit = _extract_unit(text, "adsb-ingest-guard.service")
    assert "After=docker.service" in unit
    assert "/usr/local/sbin/adsb-ingest-guard.sh" in unit


def test_lxc_module_parameterized() -> None:
    vars_tf = _read("terraform/modules/lxc/variables.tf")
    main_tf = _read("terraform/modules/lxc/main.tf")
    adsb_tf = _read("terraform/modules/adsb-feeder/main.tf")
    indoor_tf = _read("terraform/modules/indoor-acquisition/main.tf")

    assert re.search(r'variable\s+"nesting"\s*\{[^}]*default\s*=\s*true', vars_tf, re.S)
    assert re.search(r'variable\s+"firewall"\s*\{[^}]*default\s*=\s*false', vars_tf, re.S)
    assert "nesting = var.nesting" in main_tf
    assert "firewall = var.firewall" in main_tf
    assert re.search(r"nesting\s*=\s*true", adsb_tf)
    assert "unprivileged = false" in indoor_tf
    assert "lxc.idmap" in indoor_tf


@pytest.mark.parametrize(
    ("tpl", "unit_name", "user", "rw_paths"),
    [
        (
            "terraform/modules/dashboard/provision-dashboard.sh.tpl",
            "dashboard.service",
            "dashboard",
            None,
        ),
        (
            "terraform/modules/goes-archive/provision-goes-archive.sh.tpl",
            "goes-gallery.service",
            "goes",
            "/var/lib/goes-archive/derived",
        ),
        (
            "terraform/modules/rf-inventory/provision-rf-inventory.sh.tpl",
            "rf-inventory.service",
            "rfinv",
            "/opt/rf-inventory/repo /var/lib/rf-inventory",
        ),
    ],
)
def test_web_service_sandboxing(tpl: str, unit_name: str, user: str, rw_paths: str | None) -> None:
    text = _read(tpl)
    unit = _extract_unit(text, unit_name)
    assert f"User={user}" in unit
    assert f"Group={user}" in unit
    assert "NoNewPrivileges=true" in unit
    assert "PrivateTmp=true" in unit
    assert "ProtectSystem=strict" in unit
    assert "ProtectHome=true" in unit
    assert "ProtectKernelTunables=true" in unit
    assert "ProtectControlGroups=true" in unit
    assert "RestrictSUIDSGID=true" in unit
    if rw_paths:
        assert f"ReadWritePaths={rw_paths}" in unit
    if user == "rfinv":
        assert 'chown rfinv:rfinv "$${KEY}"' in text
        assert 'chmod 0600 "$${KEY}"' in text


def test_op25_loopback_bind() -> None:
    text = _read("terraform/modules/scanner-compute/provision-scanner.sh.tpl")
    assert "http:127.0.0.1:8080" in text
    assert "http:0.0.0.0:8080" not in text
    assert "OP25_TERMINAL_URL=http://127.0.0.1:8080" in text


def test_dashboard_no_wildcard_cors() -> None:
    dash_path = MODULES / "dashboard" / "dashboard.py"
    source = dash_path.read_text(encoding="utf-8")
    assert 'send_header("Access-Control-Allow-Origin", "*")' not in source

    spec = importlib.util.spec_from_file_location("dashboard_pr5_test", dash_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    srv = HTTPServer(("127.0.0.1", 0), mod.Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Access-Control-Allow-Origin") != "*"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_radio_compute_gunicorn_no_nnp() -> None:
    text = _read("terraform/modules/radio-compute/provision-radio.sh.tpl")
    assert "python3-gunicorn" in text
    unit = _extract_unit(text, "sdr-tuner.service")
    assert "User=radio" in unit
    assert "WorkingDirectory=/opt/sdr-tuner" in unit
    assert "-m gunicorn --workers 1 --threads 4 --bind 0.0.0.0:8080 --timeout 60" in unit
    assert "PrivateTmp=true" in unit
    assert "NoNewPrivileges=true" not in unit
    assert "RestrictSUIDSGID=true" not in unit
