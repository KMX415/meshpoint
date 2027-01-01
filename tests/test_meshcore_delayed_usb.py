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


OURS, OTHER = "ab" * 32, "cd" * 32


@pytest.fixture
def swap(bus, monkeypatch):
    """Radios by port: a public key, or None for one that does not answer."""
    radios, handles = {}, []
    monkeypatch.setattr(detect.glob, "glob", lambda pattern: sorted(radios) if "ACM" in pattern else [])
    bus.open.side_effect = lambda port, *a, **kw: SimpleNamespace(port=port, disconnect=AsyncMock())

    def connect(connection, **kwargs):
        device = radio()
        device.port, key = connection.port, radios.get(connection.port)
        device.connect.return_value = None if key is None else SimpleNamespace(
            type=EventType.SELF_INFO, payload={"public_key": key},
        )
        handles.append(device)
        return device

    bus.sdk.side_effect = connect
    return SimpleNamespace(
        radios=radios, handles=handles, reset=bus.reset, sdk=bus.sdk, connect=connect,
        opened=lambda: [device.port for device in handles],
        fetching=lambda: [d.port for d in handles if d.start_auto_message_fetching.await_count],
    )


async def attached(swap, **options):
    """A source that was connected to OURS on PORT and is about to reconnect."""
    swap.radios[PORT] = OURS
    source = usb.MeshcoreUsbCaptureSource(**options)
    await source.start()
    assert source.connected
    source._health_task.cancel()
    source._companion_boot_time = 0
    source.set_connected_callback(AsyncMock())
    swap.handles.clear()
    swap.radios.clear()
    return source


async def reconnect(source):
    """Reconnect, or give up after enough retries to reach every step."""
    try:
        await asyncio.wait_for(source._reconnect(), 0.3)
    except asyncio.TimeoutError:
        pass
    await asyncio.sleep(0)


@pytest.mark.parametrize("failure", ["device query", "fetching"])
@pytest.mark.parametrize("replacement", [OTHER, ""])
async def test_first_companion_is_remembered_when_its_connection_fails(swap, failure, replacement):
    def first(connection, **kwargs):
        device = swap.connect(connection, **kwargs)
        if failure == "device query":
            device.commands.send_device_query.side_effect = OSError("unplugged")
        else:
            device.start_auto_message_fetching.side_effect = OSError("unplugged")
        swap.radios.clear()
        swap.radios[SECOND] = replacement
        swap.sdk.side_effect = swap.connect
        return device

    swap.sdk.side_effect = first
    swap.radios[PORT] = OURS
    source = usb.MeshcoreUsbCaptureSource()
    callback = AsyncMock()
    source.set_connected_callback(callback)
    source._companion_boot_time = 0
    await source.start()
    try:
        await asyncio.sleep(0.05)
        assert not source.connected and SECOND in swap.opened()
        assert SECOND not in swap.fetching()
        callback.assert_not_awaited()
        swap.radios.clear()
        swap.radios["/dev/ttyACM2"] = OURS
        await asyncio.wait_for(source._reconnect_task, 2)
        assert source.connected and source._resolved_port == "/dev/ttyACM2"
    finally:
        await source.stop()


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("failure", [
    {"return_value": SimpleNamespace(type=EventType.ERROR)},
    {"side_effect": asyncio.TimeoutError},
    {"side_effect": OSError("unplugged")},
], ids=["error", "timeout", "disconnect"])
async def test_first_connection_waits_for_device_info(swap, failure, late):
    def unverified(connection, **kwargs):
        device = swap.connect(connection, **kwargs)
        device.commands.send_device_query.configure_mock(**failure)
        return device

    swap.sdk.side_effect = unverified
    source = usb.MeshcoreUsbCaptureSource()
    callback = AsyncMock()
    source.set_connected_callback(callback)
    source._companion_boot_time = 0
    if not late:
        swap.radios[PORT] = OURS
    await source.start()
    swap.radios[PORT] = OURS
    try:
        await asyncio.sleep(0.1)
        assert not source.connected and len(swap.handles) > 2
        assert swap.fetching() == []
        callback.assert_not_awaited()
        swap.reset.assert_not_called()
        # It is still the companion to wait for, wherever it comes back.
        swap.sdk.side_effect = swap.connect
        swap.radios.clear()
        swap.radios.update({PORT: OTHER, SECOND: OURS})
        await asyncio.wait_for(source._reconnect_task, 2)
        await asyncio.sleep(0)
        assert source.connected and swap.fetching() == [SECOND]
        callback.assert_awaited_once()
    finally:
        await source.stop()


async def test_restarted_source_accepts_a_radio_with_a_new_identity(swap):
    source = await attached(swap)
    await source.stop()
    swap.radios[PORT] = OTHER
    await source.start()
    assert source.connected and source._serial_identity == OTHER
    await source.stop()


@pytest.mark.parametrize("old_port", ["gone", "silent", "other", "reserved"])
async def test_reconnect_follows_the_companion_to_its_new_port(swap, bus, old_port):
    bus.aliases[PIN] = "/dev/ttyUSB9"
    source = await attached(swap, exclude_ports=frozenset([PIN]))
    if old_port == "reserved":
        bus.aliases[PIN] = PORT
    if old_port != "gone":
        swap.radios[PORT] = OTHER if old_port == "other" else None
    swap.radios[SECOND] = OURS
    await reconnect(source)
    assert source.connected and source._resolved_port == SECOND
    assert swap.fetching() == [SECOND]
    source._on_connected_callback.assert_awaited_once()
    assert old_port != "reserved" or PORT not in swap.opened()
    swap.reset.assert_not_called()
    await source.stop()


async def test_late_companion_is_found_again_next_to_another_radio(swap):
    source = await attached(swap)
    source.late_attach = True
    swap.radios.update({PORT: OTHER, SECOND: OURS})
    await reconnect(source)
    assert source.connected and source._resolved_port == SECOND
    await source.stop()


@pytest.mark.parametrize("replacement", [OTHER, ""])
async def test_pinned_port_is_not_left_and_rejects_another_companion(swap, replacement):
    source = await attached(swap, serial_port=PORT)
    swap.radios.update({PORT: replacement, SECOND: OURS})
    await reconnect(source)
    assert not source.connected and set(swap.opened()) == {PORT}
    assert swap.fetching() == []
    source._on_connected_callback.assert_not_awaited()
    swap.reset.assert_not_called()
    await source.stop()


async def test_companion_that_answers_only_the_search_is_not_reset(swap):
    source = await attached(swap)
    swap.radios[PORT] = None

    def answer_the_search(connection, **kwargs):
        # The first direct attempt times out, then the other radio answers once.
        swap.radios[PORT] = OTHER if len(swap.handles) == 1 else None
        return swap.connect(connection, **kwargs)

    swap.sdk.side_effect = answer_the_search
    await reconnect(source)
    assert not source.connected and len(swap.handles) > 2
    swap.reset.assert_not_called()
    await source.stop()


async def test_silent_companion_is_reset_next_to_another_radio(swap):
    source = await attached(swap)
    swap.radios.update({PORT: None, SECOND: OTHER})
    swap.reset.side_effect = lambda *a: swap.radios.update({PORT: OURS})
    await reconnect(source)
    assert source.connected and source._resolved_port == PORT
    swap.reset.assert_called_once()
    assert swap.fetching() == [PORT]
    await source.stop()


async def test_moved_companion_that_goes_silent_is_reset_on_its_new_port(swap):
    source = await attached(swap)
    swap.radios.update({PORT: OTHER, SECOND: OURS})

    def go_silent(connection, **kwargs):
        device = swap.connect(connection, **kwargs)
        if connection.port == SECOND:
            device.commands.send_device_query.side_effect = OSError("silent")
            swap.radios[SECOND] = None
        return device

    swap.sdk.side_effect = go_silent
    await reconnect(source)
    assert not source.connected
    assert {call.args[0] for call in swap.reset.call_args_list} == {SECOND}
    await source.stop()
