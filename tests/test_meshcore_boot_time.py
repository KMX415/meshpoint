import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from fastapi import HTTPException
from pydantic import ValidationError

from src.api.routes import system_config_routes as routes
from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
from src.config import load_config


@pytest.mark.parametrize("value", [1.99, 60.01, True, "bad", float("nan"), float("inf"), -float("inf")])
def test_invalid_delay_rejected_by_api_and_ignored_in_yaml(value, tmp_path, caplog):
    with pytest.raises(ValidationError):
        routes.MeshcoreUsbUpdate(companion_boot_time=value)
    path = tmp_path / "local.yaml"
    path.write_text(yaml.safe_dump({"capture": {"meshcore_usb": {
        "companion_boot_time": value, "auto_detect": False,
    }}}))
    usb = load_config(str(path)).capture.meshcore_usb
    assert usb.companion_boot_time == 2.0
    assert not usb.auto_detect
    assert "companion_boot_time" in caplog.text


@pytest.mark.parametrize("delay", [2, 10.25, 60])
@pytest.mark.asyncio
async def test_delay_survives_restart_without_replacing_transport(delay, tmp_path, monkeypatch):
    from src import main
    from src.api import server

    path = tmp_path / "local.yaml"
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    usb = dict(connection_type="tcp", tcp_host="example.invalid", tcp_port=5678,
               auto_detect=False, serial_port="dummy", baud_rate=57600)
    path.write_text(yaml.safe_dump({"capture": {"meshcore_usb": usb, "sources": ["serial"]}}))
    monkeypatch.setattr(routes, "_config", load_config())
    result = await routes.update_meshcore_usb(
        routes.MeshcoreUsbUpdate(companion_boot_time=delay),
        MagicMock(), MagicMock(),
    )
    assert result == {"saved": True, "restart_required": True}
    assert yaml.safe_load(path.read_text())["capture"]["meshcore_usb"] == {
        **usb, "companion_boot_time": delay,
    }
    cfg = load_config()
    assert cfg.capture.sources == ["serial"]
    for entry in (main, server):
        coordinator = MagicMock()
        entry._add_meshcore_usb_source(coordinator, cfg)
        source = coordinator.capture_coordinator.add_source.call_args.args[0]
        assert await source._resolve_port() == "tcp://example.invalid:5678"
        assert source._companion_boot_time == delay


@pytest.mark.asyncio
async def test_failed_save_keeps_live_settings(tmp_path, monkeypatch):
    cfg = load_config(str(tmp_path / "absent.yaml"))
    cfg.capture.sources = ["serial"]
    monkeypatch.setattr(routes, "_config", cfg)
    with patch.object(routes, "save_section_to_yaml", side_effect=PermissionError), pytest.raises(HTTPException) as err:
        await routes.update_meshcore_usb(
            routes.MeshcoreUsbUpdate(companion_boot_time=10, enable_source=True),
            MagicMock(), MagicMock(),
        )
    assert err.value.status_code == 403
    assert cfg.capture.meshcore_usb.companion_boot_time == 2
    assert cfg.capture.sources == ["serial"]


@pytest.mark.asyncio
@pytest.mark.parametrize("options,reset", [
    ({}, ["reset", 2.0]),
    ({"companion_boot_time": 10}, ["reset", 10]),
    ({"connection_type": "tcp", "companion_boot_time": 10}, []),
])
async def test_only_serial_reset_adds_boot_wait(options, reset):
    source = MeshcoreUsbCaptureSource(**options)
    source._running = True
    source._resolved_port = "dummy"
    events = []

    async def connect(port):
        source._connected = "connect" in events
        events.append("connect")

    source._connect = connect
    with patch("asyncio.sleep", side_effect=events.append), patch(
        "asyncio.to_thread", side_effect=lambda *_: events.append("reset"),
    ):
        await source._reconnect()
    assert events == [5, "connect", 10, *reset, "connect"]


@pytest.mark.asyncio
async def test_stop_cancels_boot_wait():
    source = MeshcoreUsbCaptureSource(companion_boot_time=60)
    source._running = True
    source._resolved_port = "dummy"
    source._connect = AsyncMock()
    waiting = asyncio.Event()

    async def sleep(seconds):
        if seconds == 60:
            waiting.set()
            await asyncio.Event().wait()

    with patch("asyncio.sleep", sleep), patch("asyncio.to_thread", new_callable=AsyncMock):
        source._reconnect_task = asyncio.create_task(source._reconnect())
        try:
            await asyncio.wait_for(waiting.wait(), 2)
        finally:
            await source.stop()
    source._connect.assert_awaited_once()
    assert not source._reconnect_in_progress
