"""Native NodeInfo availability, persistence, and scheduling regressions."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import config_routes, nodeinfo_routes
from src.config import load_config
from src.transmit.nodeinfo_broadcaster import NodeInfoBroadcaster
from tests.auth_test_helpers import override_as_admin, override_as_viewer

URL = "/api/config/nodeinfo"


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    path = tmp_path / "local.yaml"
    path.write_text(
        "capture:\n  sources: [concentrator, serial, meshcore_usb]\n"
        "transmit:\n  enabled: false\n  short_name: TEST\n"
        "  nodeinfo:\n    interval_minutes: 30\n    startup_delay_seconds: 90\n"
    )
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    cfg = load_config()
    monkeypatch.setattr(config_routes, "_config", cfg)
    monkeypatch.setattr(config_routes, "_tx_service", None)
    monkeypatch.setattr(config_routes, "_meshcore_sources", [])
    monkeypatch.setattr(config_routes, "_bridge_status_provider", None)
    monkeypatch.setattr(nodeinfo_routes, "_config", cfg)
    monkeypatch.setattr(nodeinfo_routes, "_nodeinfo_broadcaster", None)
    return cfg, path


@pytest.fixture
def client(gateway):
    app = FastAPI()
    app.include_router(config_routes.router)
    app.include_router(nodeinfo_routes.router)
    override_as_admin(app)
    with TestClient(app) as client:
        yield client


def test_status_survives_interval_save_and_restart_without_enabling_tx(client, gateway):
    cfg, _ = gateway
    ni = cfg.transmit.nodeinfo
    assert ni.unmonitored is None
    status = client.get("/api/config").json()["nodeinfo"]
    assert status["unmonitored_supported"] and not status["unmonitored"]

    response = client.put(URL, json={"unmonitored": True})
    assert response.status_code == 200
    assert response.json()["restart_required"] is False
    assert ni.unmonitored is True
    assert client.get("/api/config").json()["nodeinfo"]["unmonitored"] is True
    assert client.put(URL, json={"interval_minutes": 0}).status_code == 200
    saved = load_config().transmit
    assert saved.nodeinfo.unmonitored is True
    assert saved.nodeinfo.interval_minutes == 0
    assert saved.nodeinfo.startup_delay_seconds == 90
    assert saved.short_name == "TEST" and not saved.enabled

    assert client.put(URL, json={"unmonitored": False}).status_code == 200
    assert ni.unmonitored is False
    assert load_config().transmit.nodeinfo.unmonitored is False
    assert client.post(URL + "/send").status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes", [0, 30])
async def test_status_save_never_wakes_paused_or_starting_broadcaster(gateway, monkeypatch, minutes):
    cfg, _ = gateway
    ni = cfg.transmit.nodeinfo
    ni.interval_minutes = minutes
    tx = Mock(send_nodeinfo=AsyncMock())
    broadcaster = NodeInfoBroadcaster(
        tx, "Test gateway", "TEST",
        startup_delay_seconds=ni.startup_delay_seconds, interval_seconds=minutes * 60,
    )
    monkeypatch.setattr(nodeinfo_routes, "_nodeinfo_broadcaster", broadcaster)
    reload_interval = Mock(wraps=broadcaster.set_interval)
    monkeypatch.setattr(broadcaster, "set_interval", reload_interval)
    await broadcaster.start()
    try:
        await asyncio.sleep(0)
        due = broadcaster.next_due_at
        assert (due is None) == (minutes == 0)
        for changes in ({"unmonitored": True}, {"unmonitored": False, "interval_minutes": minutes}):
            result = await nodeinfo_routes.update_nodeinfo(nodeinfo_routes.NodeInfoUpdate(**changes))
            assert result["updates"] == {"unmonitored": changes["unmonitored"]}
            assert not result["restart_required"] and not result["interval_hot_reloaded"]
            assert broadcaster.next_due_at == due
        reload_interval.assert_not_called()
        tx.send_nodeinfo.assert_not_awaited()

        # A deliberate interval edit must still reach the existing scheduler.
        await nodeinfo_routes.update_nodeinfo(nodeinfo_routes.NodeInfoUpdate(interval_minutes=60))
        reload_interval.assert_called_once_with(60)
    finally:
        await broadcaster.stop()


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_only_boolean_updates_are_accepted(client, gateway, value):
    cfg, path = gateway
    original = path.read_bytes()
    assert client.put(URL, json={"unmonitored": value}).status_code == 422
    assert path.read_bytes() == original
    assert cfg.transmit.nodeinfo.unmonitored is None
    path.write_text(yaml.safe_dump({"transmit": {"nodeinfo": {"unmonitored": value}}}))
    assert load_config().transmit.nodeinfo.unmonitored is None


@pytest.mark.parametrize("platform,sources", [
    ("node", ["meshtasticd"]), ("gateway", ["serial"]),
    ("gateway", ["concentrator", "meshtasticd"]), ("node", ["concentrator"]),
])
def test_unsupported_backends_do_not_offer_or_save_the_flag(client, gateway, platform, sources):
    cfg, path = gateway
    cfg.device.platform = platform
    cfg.capture.sources = sources
    original = path.read_bytes()
    assert not client.get("/api/config").json()["nodeinfo"]["unmonitored_supported"]
    assert client.put(URL, json={"unmonitored": True}).status_code == 409
    assert path.read_bytes() == original
    assert client.put(URL, json={"interval_minutes": 60}).status_code == 200
    assert load_config().transmit.nodeinfo.unmonitored is None


def test_invalid_or_failed_save_does_not_change_live_settings(client, gateway, monkeypatch):
    cfg, path = gateway
    original = path.read_bytes()
    changes = {"unmonitored": True, "interval_minutes": 5}
    assert client.put(URL, json={**changes, "startup_delay_seconds": -1}).status_code == 400
    save = Mock(side_effect=PermissionError("read-only"))
    monkeypatch.setattr(nodeinfo_routes, "save_section_to_yaml", save)
    assert client.put(URL, json=changes).status_code == 403
    save.assert_called_once()
    override_as_viewer(client.app)
    assert client.put(URL, json=changes).status_code == 403
    save.assert_called_once()
    assert path.read_bytes() == original
    assert cfg.transmit.nodeinfo.unmonitored is None
    assert cfg.transmit.nodeinfo.interval_minutes == 30
