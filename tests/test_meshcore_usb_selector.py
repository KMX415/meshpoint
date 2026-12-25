"""MeshCore serial pin selection using synthetic USB aliases and temporary settings."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.auth import dependencies as auth
from src.api.routes import system_config_routes as routes
from src.config import SerialDeviceConfig, load_config
from src.hal import usb_classifier as usb

URL = "/api/config/capture/meshcore-usb"
PORTS = "/api/config/serial-ports"
DEVICE = "/dev/ttyACM0"
BY_ID = "/dev/serial/by-id/example"
SOCKET = "/dev/serial/by-path/example"


@pytest.fixture
def api(monkeypatch, tmp_path):
    path = tmp_path / "example.yaml"
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    path.write_text(yaml.safe_dump({"capture": {
        "sources": ["serial"], "serial_port": "/dev/ttyACM7",
        "meshcore_usb": {"auto_detect": True, "serial_compatibility": "library_default",
                         "baud_rate": 57600, "companion_boot_time": 14,
                         "tcp_host": "example.invalid", "tcp_port": 5010},
    }}))
    cfg = load_config()
    monkeypatch.setattr(routes, "_config", cfg)
    port = usb.StablePortInfo(
        device=DEVICE, by_id=BY_ID, by_path=SOCKET, stable_path=SOCKET,
        vid=None, pid=None, description="Example USB",
    )
    scan = MagicMock(return_value=[port])
    monkeypatch.setattr(usb, "list_serial_ports_with_stable_paths", scan)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_admin] = lambda: SimpleNamespace(subject="admin")
    app.dependency_overrides[routes.get_audit_writer] = lambda: MagicMock()
    with TestClient(app) as client:
        yield client, cfg, path, scan


@pytest.mark.parametrize("owner", ["serial", "legacy", "relay", "gps", "duplicate"])
def test_conflicting_pin_cannot_change_other_settings(api, owner):
    client, cfg, path, scan = api
    if owner == "serial":
        cfg.capture.serial = [SerialDeviceConfig(serial_port="/dev/ttyACM8"),
                              SerialDeviceConfig(serial_port=SOCKET)]
    elif owner == "legacy":
        cfg.capture.serial_port = DEVICE
    elif owner == "relay":
        cfg.relay.enabled, cfg.relay.serial_port = True, SOCKET
        cfg.transmit.enabled = False
    elif owner == "gps":
        scan.return_value[0] = replace(scan.return_value[0], port_class=usb.PortClass.GPS_KNOWN)
    else:
        scan.return_value[0] = replace(scan.return_value[0], by_id_ambiguous=True)
        assert client.get(PORTS).json()["ports"][0]["by_id_ambiguous"] is True
    before = path.read_bytes()
    result = client.put(URL, json={"serial_port": BY_ID, "enable_source": True, "baud_rate": 9600})
    assert result.status_code == 409
    assert path.read_bytes() == before
    assert cfg.capture.sources == ["serial"]
    assert cfg.capture.meshcore_usb.serial_port is None
    assert cfg.capture.meshcore_usb.baud_rate == 57600


@pytest.mark.parametrize("pin", [BY_ID, SOCKET, "/dev/serial/by-id/offline", "/custom/usb"])
def test_pin_saved_verbatim_across_reload_with_no_automatic_changes(api, pin):
    client, cfg, path, scan = api
    cfg.capture.serial_port = DEVICE
    cfg.capture.serial = [SerialDeviceConfig(serial_port="/dev/ttyACM7")]
    cfg.relay.enabled, cfg.relay.serial_port = True, DEVICE
    cfg.transmit.enabled = True  # Native relay does not claim the legacy port.
    if pin == SOCKET:
        scan.return_value[0] = replace(scan.return_value[0], by_id_ambiguous=True)
    if pin not in (BY_ID, SOCKET):
        scan.return_value = []
    original = yaml.safe_load(path.read_text())
    before = client.get(PORTS)
    assert before.status_code == 200
    assert yaml.safe_load(path.read_text()) == original
    response = client.put(URL, json={"serial_port": pin})
    assert response.json() == {"saved": True, "restart_required": True}
    original["capture"]["meshcore_usb"]["serial_port"] = pin
    assert yaml.safe_load(path.read_text()) == original
    assert load_config().capture.meshcore_usb.serial_port == pin


@pytest.mark.asyncio
async def test_pin_wins_until_explicitly_cleared_across_both_startup_paths(api, monkeypatch):
    from src import main
    from src.api import server
    from src.capture import meshcore_usb_detect

    client, _, _, _ = api
    detect = AsyncMock(return_value="/dev/ttyACM9")
    monkeypatch.setattr(meshcore_usb_detect, "detect_meshcore_port", detect)
    for path in (BY_ID, SOCKET, ""):
        assert client.put(URL, json={
            "serial_port": path, "auto_detect": True, "enable_source": True,
        }).is_success
        cfg = load_config()
        assert cfg.capture.sources == ["serial", "meshcore_usb"]
        assert cfg.capture.meshcore_usb.serial_port == (path or None)
        for entry in (main, server):
            coordinator = MagicMock()
            entry._add_meshcore_usb_source(coordinator, cfg)
            source = coordinator.capture_coordinator.add_source.call_args.args[0]
            assert await source._resolve_port() == (path or "/dev/ttyACM9")
        if path:
            detect.assert_not_called()
    assert detect.await_count == 2


@pytest.mark.parametrize("activation", [{"auto_detect": True}, {"enable_source": True}])
def test_enabling_a_dormant_pin_rechecks_ownership(api, activation):
    client, cfg, _, _ = api
    cfg.capture.meshcore_usb.auto_detect = False
    cfg.capture.meshcore_usb.serial_port = SOCKET
    cfg.capture.serial_port = DEVICE
    assert client.put(URL, json=activation).status_code == 409


def test_unchanged_null_clear_and_tcp_skip_discovery(api):
    client, cfg, _, scan = api
    cfg.capture.meshcore_usb.serial_port = BY_ID
    for value in (BY_ID, None):
        assert client.put(URL, json={"serial_port": value, "baud_rate": 9600}).is_success
        assert cfg.capture.meshcore_usb.serial_port == BY_ID
    assert client.put(URL, json={"serial_port": ""}).is_success
    assert cfg.capture.meshcore_usb.serial_port is None
    cfg.capture.meshcore_usb.connection_type = "tcp"
    cfg.capture.serial_port = DEVICE
    assert client.put(URL, json={"serial_port": SOCKET}).is_success
    scan.assert_not_called()


def test_scan_error_leaves_settings_untouched_and_allows_retry(api):
    client, cfg, path, scan = api
    original = path.read_bytes()
    scan.side_effect = OSError("simulated disconnect")
    assert client.get(PORTS).status_code == 503
    assert client.put(URL, json={"serial_port": BY_ID}).status_code == 503
    assert path.read_bytes() == original
    assert cfg.capture.meshcore_usb.serial_port is None
    scan.side_effect = None
    assert client.put(URL, json={"serial_port": BY_ID}).is_success


def test_manual_alias_of_active_port_is_rejected_even_without_enumeration(api, tmp_path):
    client, cfg, _, scan = api
    scan.return_value = []
    cfg.capture.serial_port = str(tmp_path / "device")
    alias = str(tmp_path / "other" / ".." / "device")
    assert client.put(URL, json={"serial_port": alias}).status_code == 409
    cfg.capture.sources = []
    assert client.put(URL, json={"serial_port": alias}).is_success


def test_viewers_cannot_scan_or_pin(api, monkeypatch):
    client, _, _, scan = api
    del client.app.dependency_overrides[routes.require_admin]
    monkeypatch.setattr(auth, "require_auth", AsyncMock(return_value=SimpleNamespace(role="viewer")))
    assert client.get(PORTS).status_code == 403
    assert client.put(URL, json={"serial_port": BY_ID}).status_code == 403
    scan.assert_not_called()
