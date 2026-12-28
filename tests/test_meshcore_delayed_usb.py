"""Exercise real MeshCore capture lifecycle with a synthetic USB bus."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from meshcore import EventType

from src import main
from src.api import server
from src.capture import meshcore_dtr, meshcore_serial, meshcore_usb_detect as detect
from src.capture import meshcore_usb_source as usb
from src.capture.capture_coordinator import CaptureCoordinator
from src.config import AppConfig
from src.hal.usb_classifier import PortClass

PORT = "/dev/ttyACM0"
SECOND = "/dev/ttyACM1"
PIN = "/dev/serial/by-id/companion"
pytestmark = pytest.mark.asyncio


def radio():
    device = Mock()
    device.self_info = {"public_key": "ab" * 32}
    device.connect = AsyncMock(return_value=SimpleNamespace(
        type=EventType.SELF_INFO, payload=device.self_info,
    ))
    device.commands.send_device_query = AsyncMock(return_value=SimpleNamespace(
        type=EventType.DEVICE_INFO, payload={},
    ))
    device.stop_auto_message_fetching = AsyncMock()
    device.start_auto_message_fetching = AsyncMock()
    device.disconnect = AsyncMock()
    return device


@pytest.fixture
def bus(monkeypatch):
    ports, gps, aliases = [], [], {PIN: PORT}
    opening, reset = Mock(), Mock()
    opening.side_effect = lambda *a, **kw: SimpleNamespace(disconnect=AsyncMock())
    sdk = Mock(return_value=radio())
    monkeypatch.setattr(meshcore_serial, "create_serial_connection", opening)
    monkeypatch.setattr("meshcore.MeshCore", sdk)
    monkeypatch.setattr(meshcore_dtr, "pulse_dtr_reset", reset)
    monkeypatch.setattr(detect, "os", SimpleNamespace(path=SimpleNamespace(
        realpath=lambda p: aliases.get(p, p), normcase=lambda p: p,
    )))
    monkeypatch.setattr(detect.UsbPortClassifier, "list_ports", lambda self: [
        SimpleNamespace(device=p, port_class=PortClass.GPS_KNOWN) for p in gps
    ])
    monkeypatch.setattr(detect.glob, "glob", lambda pattern: ports[:] if "ACM" in pattern else [])
    monkeypatch.setattr(usb, "_RECONNECT_BASE_DELAY_SECONDS", 0.001)
    monkeypatch.setattr(usb, "_RECONNECT_MAX_DELAY_SECONDS", 0.005)
    return SimpleNamespace(ports=ports, gps=gps, aliases=aliases, open=opening,
                           sdk=sdk, mc=sdk.return_value, reset=reset)


@pytest.mark.parametrize("entry", [main, server])
async def test_late_companion_uses_one_session_and_one_live_reader(bus, entry):
    capture = CaptureCoordinator()
    cfg = AppConfig()
    cfg.capture.sources = ["serial", "meshcore_usb"]
    cfg.capture.serial_port = SECOND
    cfg.capture.meshcore_usb.serial_compatibility = "library_default"
    cfg.capture.meshcore_usb.baud_rate = 57600
    entry._add_meshcore_usb_source(SimpleNamespace(capture_coordinator=capture), cfg)
    source, = capture._sources
    callback = AsyncMock()
    source.set_connected_callback(callback)
    bus.ports.append(SECOND)
    await capture.start()
    try:
        await asyncio.sleep(0)
        reader, = capture._tasks
        assert not reader.done() and source.is_running and not source.connected
        assert source.late_attach and source._health_task is None
        bus.open.assert_not_called()
        bus.ports.append(PORT)
        await asyncio.wait_for(source._reconnect_task, 2)
        await asyncio.sleep(0)
        await source.start()
        assert source.connected and source._resolved_port == PORT
        assert not source._health_task.done()
        bus.open.assert_called_once_with(PORT, 57600, compatibility="library_default")
        bus.mc.start_auto_message_fetching.assert_awaited_once()
        callback.assert_awaited_once()
        event = SimpleNamespace(type=EventType.ADVERTISEMENT, payload={"name": "test"})
        listeners = [c.args[1] for c in bus.mc.subscribe.call_args_list
                     if c.args[0] == EventType.ADVERTISEMENT]
        assert len(listeners) == 1
        await listeners[0](event)
        packet = await asyncio.wait_for(anext(capture.packets()), 2)
        assert packet.capture_source == "meshcore_usb"
        assert capture._queue.empty() and capture._tasks == [reader]
        bus.reset.assert_not_called()
    finally:
        await capture.stop()
    assert source._health_task is source._reconnect_task is None
    bus.mc.disconnect.assert_awaited_once()


async def test_transient_enumeration_error_then_ambiguous_late_arrivals(bus, monkeypatch):
    source = usb.MeshcoreUsbCaptureSource()
    original = detect.find_serial_candidates
    scan = Mock(side_effect=OSError("enumeration error"))
    monkeypatch.setattr(detect, "find_serial_candidates", scan)
    await source.start()
    try:
        bus.ports.extend([PORT, SECOND])
        scan.side_effect = original
        await asyncio.sleep(0.05)
        assert scan.call_count > 1 and not source.connected
        bus.open.assert_not_called()
        bus.ports.remove(SECOND)
        await asyncio.wait_for(source._reconnect_task, 2)
        assert source.connected
    finally:
        await source.stop()


async def test_booting_radio_retries_without_reset_and_skips_rejected_session(bus):
    first, second = radio(), radio()
    first.connect.return_value.payload.clear()
    second.commands.send_device_query.return_value = SimpleNamespace(type=EventType.ERROR)
    bus.sdk.side_effect = [first, second, bus.mc]
    bus.ports.append(PORT)
    source = usb.MeshcoreUsbCaptureSource()
    await source.start()
    try:
        await asyncio.wait_for(source._reconnect_task, 2)
        assert source.connected and source._meshcore is bus.mc
        for failed in (first, second):
            failed.start_auto_message_fetching.assert_not_awaited()
            failed.disconnect.assert_awaited_once()
        bus.reset.assert_not_called()
    finally:
        await source.stop()


async def test_unchanged_unidentified_tty_has_finite_probe_budget(bus):
    source = usb.MeshcoreUsbCaptureSource()
    bus.ports.append(PORT)
    bus.mc.connect.side_effect = OSError("not a companion")
    source._running = True
    for _ in range(usb._DISCOVERY_ATTEMPTS + 4):
        assert await source._resolve_port() is None
    assert bus.open.call_count == usb._DISCOVERY_ATTEMPTS
    bus.ports.clear()
    assert await source._resolve_port() is None
    bus.ports.append(PORT)
    bus.mc.connect.side_effect = None
    assert await source._resolve_port() == PORT
    bus.reset.assert_not_called()
    await source.stop()


async def test_stop_while_waiting_for_handshake_releases_everything(bus):
    pending = asyncio.Event()

    async def delayed():
        pending.set()
        await asyncio.Event().wait()

    source = usb.MeshcoreUsbCaptureSource()
    bus.mc.connect.side_effect = delayed
    await source.start()
    bus.ports.append(PORT)
    await asyncio.wait_for(pending.wait(), 2)
    transport = bus.sdk.call_args.args[0]
    await asyncio.wait_for(source.stop(), 2)
    assert not source.connected and not source.is_running
    assert source._health_task is source._reconnect_task is None
    bus.mc.disconnect.assert_awaited_once()
    transport.disconnect.assert_awaited_once()
    bus.mc.start_auto_message_fetching.assert_not_awaited()


async def test_explicit_opt_out_does_not_watch_or_open_ports(bus):
    source = usb.MeshcoreUsbCaptureSource(auto_detect=False)
    await source.start()
    bus.ports.append(PORT)
    assert source._reconnect_task is None and not source.is_running
    bus.open.assert_not_called()
    await source.stop()


@pytest.mark.parametrize("owner", ["gps", "reserved"])
async def test_pin_waits_for_its_own_safe_port_and_never_falls_back(bus, owner):
    source = usb.MeshcoreUsbCaptureSource(serial_port=PIN, exclude_ports=frozenset([SECOND]))
    bus.ports.extend([PORT, SECOND])
    if owner == "gps":
        bus.gps.append(PORT)
    else:
        bus.aliases[PIN] = SECOND
    await source.start()
    try:
        await asyncio.sleep(0.04)
        bus.open.assert_not_called()
        bus.reset.assert_not_called()
        bus.gps.clear()
        bus.aliases[PIN] = PORT
        await asyncio.wait_for(source._reconnect_task, 2)
        assert source.connected and bus.open.call_args.args[0] == PIN
        bus.reset.assert_not_called()
    finally:
        await source.stop()


async def test_usb_reassignment_while_reset_queued_and_during_boot_wait(bus, monkeypatch):
    source = usb.MeshcoreUsbCaptureSource(serial_port=PIN, exclude_ports=frozenset([SECOND]))
    source._running = True
    source._resolved_port = PIN
    bus.mc.connect.side_effect = OSError()
    queued = asyncio.Event()

    async def run_worker(fn, *args):
        bus.aliases[PIN] = SECOND
        fn(*args)
        bus.aliases[PIN] = PORT
        bus.gps.append(PORT)
        queued.set()

    monkeypatch.setattr(asyncio, "to_thread", run_worker)
    source._companion_boot_time = 0
    source._reconnect_task = asyncio.create_task(source._reconnect())
    try:
        await asyncio.wait_for(queued.wait(), 2)
        await asyncio.sleep(0.03)
        assert bus.open.call_count == 1
        bus.reset.assert_not_called()
    finally:
        await source.stop()
