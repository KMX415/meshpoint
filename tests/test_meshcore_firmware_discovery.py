"""The flash stream and background discovery share a single simulated USB port."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import HTTPException

from src.api.routes import meshcore_firmware_routes as routes
from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
from src.config import AppConfig
from src.hal import usb_classifier

PORT = "/dev/ttyACM0"


@pytest.fixture
def lab(monkeypatch):
    config = AppConfig()
    source = MeshcoreUsbCaptureSource()
    source._running = True
    monkeypatch.setattr(source, "_discover_once", AsyncMock(return_value=None))
    monkeypatch.setattr(routes, "_meshcore_sources", [source])
    monkeypatch.setattr(routes, "_config", config)
    port = SimpleNamespace(device=PORT, by_id=None, by_path=None, stable_path=PORT, vid=1)
    monkeypatch.setattr(usb_classifier, "list_serial_ports_with_stable_paths", lambda: [port])
    gps = []
    monkeypatch.setattr(usb_classifier.UsbPortClassifier, "known_gps_devices", lambda self: gps)
    package = dict(tag="test", flavor="usb", flash_method="esptool", merged_bin="fake.bin")
    monkeypatch.setattr(routes._catalog, "ensure_board_firmware_cached_sync", lambda *_: package)
    monkeypatch.setattr(routes._esptool, "missing_install_hint", lambda: None)
    monkeypatch.setattr(routes._esptool, "resolve_argv", lambda: ["mock-flash"])
    flash = Mock(side_effect=AssertionError("unexpected flash"))
    monkeypatch.setattr(routes._streamer, "stream_subprocess", flash)
    monkeypatch.setattr(routes._nrf, "run", flash)

    async def request():
        return await routes.flash_meshcore_stream(
            routes.FlashRequest(port=PORT, board="test"),
            SimpleNamespace(subject="admin"), MagicMock(),
        )

    return SimpleNamespace(source=source, config=config, gps=gps, package=package,
                           request=request, flash=flash)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["esptool", "nrf_dfu"])
@pytest.mark.parametrize("last_port", [None, "/dev/ttyACM1"])
async def test_discovery_waits_for_flash_then_resumes(lab, method, last_port):
    lab.source._resolved_port = last_port
    lab.package.update(flash_method=method, dfu_zip="fake.zip")

    async def stream(*args, **kwargs):
        assert lab.source.discovery_lock.locked()
        yield routes._ndjson({"type": "result", "result": {"success": True}})

    lab.flash.side_effect = stream
    response = await lab.request()
    body = response.body_iterator
    async for chunk in body:
        if json.loads(chunk)["type"] == "result":
            break
    attempt = asyncio.create_task(lab.source._resolve_port())
    await asyncio.sleep(0)
    lab.source._discover_once.assert_not_awaited()
    assert [item async for item in body] == []
    await asyncio.wait_for(attempt, 1)
    lab.source._discover_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_flash_stream_releases_pending_discovery(lab):
    entered = asyncio.Event()

    async def stream(cmd):
        entered.set()
        await asyncio.Event().wait()
        yield b""

    lab.flash.side_effect = stream
    response = await lab.request()

    async def consume():
        async for _ in response.body_iterator:
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(entered.wait(), 1)
    assert lab.source.discovery_lock.locked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lab.source.discovery_lock.locked()


@pytest.mark.asyncio
async def test_matching_source_can_restart_without_waiting_for_itself(lab, monkeypatch):
    lab.source._resolved_port = PORT
    monkeypatch.setattr(lab.source, "stop", AsyncMock())
    monkeypatch.setattr(lab.source, "start", AsyncMock(side_effect=lab.source._resolve_port))

    async def stream(cmd):
        yield routes._ndjson({"type": "result", "result": {"success": False}})

    lab.flash.side_effect = stream
    response = await lab.request()
    async for _ in response.body_iterator:
        assert not lab.source.discovery_lock.locked()
    lab.source.stop.assert_awaited_once()
    lab.source.start.assert_awaited_once()
    lab.source._discover_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_reject_reserved_before_download_and_gps_after_download(lab):
    lab.config.capture.sources = ["serial"]
    lab.config.capture.serial_port = PORT
    with pytest.raises(HTTPException) as caught:
        await lab.request()
    assert caught.value.status_code == 409
    lab.config.capture.sources = []
    response = await lab.request()
    lab.gps.append(PORT)
    chunks = [json.loads(chunk) async for chunk in response.body_iterator]
    assert chunks[-1]["result"]["success"] is False
    lab.flash.assert_not_called()
    assert not lab.source.discovery_lock.locked()


@pytest.mark.asyncio
async def test_discovery_won_the_port_during_download(lab):
    response = await lab.request()
    lab.source._resolved_port = PORT
    chunks = [json.loads(chunk) async for chunk in response.body_iterator]
    assert chunks[-1]["result"]["success"] is False
    lab.flash.assert_not_called()
