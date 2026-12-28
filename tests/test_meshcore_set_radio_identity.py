"""Set Radio must keep the USB companion's identity across every reopen."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from meshcore import EventType

from src.capture import meshcore_dtr, meshcore_serial, meshcore_usb_source
from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
from src.transmit import meshcore_exclusive_radio as exclusive
from src.transmit.meshcore_tx_client import MeshCoreTxClient

ORIGINAL = "ab" * 32
OTHER = "ab" * 31 + "cd"
PRESET = (910.525, 62.5, 7, 5)
PORT = "/dev/serial/by-id/test-companion"
pytestmark = pytest.mark.asyncio


def radio(key=ORIGINAL, freq=PRESET[0]):
    info = dict(radio_freq=freq, radio_bw=62.5, radio_sf=7, radio_cr=5)
    if key is not None:
        info["public_key"] = key
    mc = Mock()
    mc.self_info = info.copy()
    mc.connect = AsyncMock(return_value=SimpleNamespace(type=EventType.SELF_INFO, payload=info))
    mc.commands.send_device_query = AsyncMock(return_value=None)
    mc.commands.set_radio = AsyncMock(return_value=SimpleNamespace(type=EventType.OK))
    mc.commands.reboot = AsyncMock()
    mc.start_auto_message_fetching = AsyncMock()
    mc.stop_auto_message_fetching = AsyncMock()
    mc.disconnect = AsyncMock()
    return mc


@pytest.fixture
def lab(monkeypatch):
    """Use the real source, command lock, TX client and reconnect loop."""
    handles = []
    transports = []
    pulse = Mock()
    monkeypatch.setattr(meshcore_dtr, "pulse_dtr_reset", pulse)
    monkeypatch.setattr(exclusive, "_REBOOT_SETTLE_SECONDS", 0)
    monkeypatch.setattr(meshcore_usb_source, "_RECONNECT_BASE_DELAY_SECONDS", 0)

    def transport(port, baud, *, compatibility):
        assert (port, baud, compatibility) == (PORT, 57600, "library_default")
        cx = SimpleNamespace(disconnect=AsyncMock())
        transports.append(cx)
        return cx

    def open_mc(cx, **_kwargs):
        assert cx in transports
        return handles.pop(0)

    monkeypatch.setattr(meshcore_serial, "create_serial_connection", transport)
    monkeypatch.setattr("meshcore.MeshCore", open_mc)
    source = MeshcoreUsbCaptureSource(
        serial_port=PORT, baud_rate=57600, serial_compatibility="library_default",
    )
    source._companion_boot_time = 0
    source._running = True
    source._resolved_port = PORT
    client = MeshCoreTxClient()
    client.set_source(source)
    sync = AsyncMock()
    source.set_connected_callback(sync)
    return SimpleNamespace(
        source=source, client=client, sync=sync, handles=handles,
        transports=transports, pulse=pulse,
    )


async def attach(lab, key=ORIGINAL):
    original = radio(key)
    lab.handles.append(original)
    await lab.source._connect(PORT)
    await asyncio.sleep(0)
    assert lab.source.connected
    lab.sync.assert_awaited_once()
    lab.sync.reset_mock()
    return original


async def recovered(lab):
    await asyncio.wait_for(lab.source._reconnect_task, 2)
    await asyncio.sleep(0)
    assert lab.source.connected and not lab.handles
    lab.sync.assert_awaited_once()
    lab.pulse.assert_not_called()
    await lab.source.stop()


@pytest.mark.parametrize("key", [None, "", "ab" * 6, "xx" * 32, "00" * 32])
async def test_unusable_initial_identity_never_detaches(lab, key):
    original = await attach(lab, key)
    result = await lab.client.set_radio_params(*PRESET)
    assert not result.success and "identity" in result.error.lower()
    original.disconnect.assert_not_awaited()
    assert len(lab.transports) == 1
    lab.pulse.assert_not_called()
    await lab.source.stop()


@pytest.mark.parametrize("key", [OTHER, None, "", "ab" * 6, "00" * 32])
async def test_wrong_or_missing_identity_on_write_and_reattach(lab, key):
    await attach(lab)
    wrong, still_wrong = radio(key), radio(key)
    # Stale SDK cache must not override either fresh handshake.
    wrong.self_info = still_wrong.self_info = radio().self_info
    lab.handles.extend([wrong, still_wrong, radio()])
    result = await lab.client.set_radio_params(*PRESET)
    assert not result.success and "identity" in result.error.lower()
    assert ORIGINAL not in result.error and OTHER not in result.error
    await recovered(lab)
    for mc in (wrong, still_wrong):
        mc.commands.set_radio.assert_not_awaited()
        mc.commands.reboot.assert_not_awaited()
        mc.commands.send_device_query.assert_not_awaited()
        mc.start_auto_message_fetching.assert_not_awaited()
        mc.disconnect.assert_awaited()


@pytest.mark.parametrize("changed", ["before_write", "after_reboot"])
async def test_recheck_usb_ownership_before_each_set_radio_open(lab, monkeypatch, changed):
    await attach(lab)
    allowed = changed != "before_write"

    def reassigned():
        nonlocal allowed
        allowed = False

    monkeypatch.setattr(lab.source, "port_available", lambda port: allowed)
    if allowed:
        writer = radio()
        writer.commands.reboot.side_effect = reassigned
        lab.handles.append(writer)
    result = await lab.client.set_radio_params(*PRESET)
    assert not result.success
    await lab.source.stop()
    assert len(lab.transports) == (1 if changed == "before_write" else 2)
    lab.pulse.assert_not_called()


@pytest.mark.parametrize("key", [OTHER, None])
async def test_matching_preset_on_replacement_is_not_success(lab, key):
    await attach(lab)
    writer, verifier = radio(), radio(key)
    verifier.self_info = radio().self_info
    lab.handles.extend([writer, verifier, radio()])
    result = await lab.client.set_radio_params(*PRESET)
    assert not result.success and "identity" in result.error.lower()
    writer.commands.set_radio.assert_awaited_once_with(*PRESET)
    writer.commands.reboot.assert_awaited_once()
    verifier.commands.set_radio.assert_not_awaited()
    verifier.commands.reboot.assert_not_awaited()
    await recovered(lab)


@pytest.mark.parametrize("freq,ok", [(910.525, True), (869.618, False)])
async def test_only_original_with_matching_fresh_settings_succeeds(lab, freq, ok):
    await attach(lab)
    writer, verifier, swapped = radio(), radio(freq=freq), radio(OTHER)
    verifier.self_info = radio().self_info
    lab.handles.extend([writer, verifier, swapped, radio()])
    result = await lab.client.set_radio_params(*PRESET)
    assert result.success is ok
    writer.commands.set_radio.assert_awaited_once_with(*PRESET)
    writer.commands.reboot.assert_awaited_once()
    writer.disconnect.assert_awaited_once()
    verifier.disconnect.assert_awaited_once()
    await recovered(lab)
    swapped.start_auto_message_fetching.assert_not_awaited()


@pytest.mark.parametrize("reply", [None, SimpleNamespace(type=EventType.ERROR, payload={})])
async def test_no_reboot_without_ack(lab, reply):
    await attach(lab)
    writer = radio()
    writer.commands.set_radio.return_value = reply
    lab.handles.extend([writer, radio()])
    result = await lab.client.set_radio_params(*PRESET)
    assert not result.success
    writer.commands.reboot.assert_not_awaited()
    await recovered(lab)


@pytest.mark.parametrize("exc", [asyncio.TimeoutError, OSError, asyncio.CancelledError])
async def test_failed_handshake_releases_transport_and_recovers(lab, exc):
    await attach(lab)
    writer = radio()
    writer.connect.side_effect = exc()
    lab.handles.extend([writer, radio(OTHER), radio()])
    if exc is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await lab.client.set_radio_params(*PRESET)
    else:
        result = await lab.client.set_radio_params(*PRESET)
        assert not result.success
        assert result.timed_out is (exc is asyncio.TimeoutError)
    writer.commands.set_radio.assert_not_awaited()
    writer.disconnect.assert_awaited()
    lab.transports[1].disconnect.assert_awaited()
    await recovered(lab)


async def test_queued_request_cannot_follow_a_replaced_source_handle(lab):
    await attach(lab)
    async with lab.client._cmd_lock:
        task = asyncio.create_task(lab.client.set_radio_params(*PRESET))
        await asyncio.sleep(0)
        replacement = radio(OTHER)
        lab.source._meshcore = replacement
    result = await task
    assert not result.success
    replacement.disconnect.assert_not_awaited()
    assert len(lab.transports) == 1
    await lab.source.stop()


@pytest.mark.parametrize("phase", ["handshake", "set", "settle"])
async def test_capture_stop_does_not_reboot_or_reopen(lab, phase, monkeypatch):
    await attach(lab)
    writer = radio()
    lab.handles.append(writer)

    async def stop_capture(*args):
        await lab.source.stop()
        return SimpleNamespace(type=EventType.OK)

    if phase == "handshake":
        async def stop_after_handshake():
            await lab.source.stop()
            return writer.connect.return_value

        writer.connect.side_effect = stop_after_handshake
    elif phase == "set":
        writer.commands.set_radio.side_effect = stop_capture
    else:
        monkeypatch.setattr(exclusive.asyncio, "sleep", stop_capture)

    result = await lab.client.set_radio_params(*PRESET)
    assert not result.success
    if phase == "handshake":
        writer.commands.set_radio.assert_not_awaited()
    if phase != "settle":
        writer.commands.reboot.assert_not_awaited()
    assert len(lab.transports) == 2
    writer.disconnect.assert_awaited_once()
    assert lab.source._reconnect_task is None
    lab.pulse.assert_not_called()


async def test_tcp_never_attempts_exclusive_usb_access(lab):
    original = await attach(lab)
    lab.source.connection_type = "tcp"
    result = await lab.client.set_radio_params(*PRESET)
    assert not result.success
    original.disconnect.assert_not_awaited()
    assert len(lab.transports) == 1
    lab.pulse.assert_not_called()
    await lab.source.stop()


async def test_cancelling_live_request_closes_partial_open_and_guards_recovery(lab):
    await attach(lab)
    writer, replacement = radio(), radio(OTHER)
    lab.handles.extend([writer, replacement, radio()])
    entered = asyncio.Event()

    async def pending_handshake():
        entered.set()
        await asyncio.Event().wait()

    writer.connect.side_effect = pending_handshake
    writer.disconnect.side_effect = OSError("partial open")
    task = asyncio.create_task(lab.client.set_radio_params(*PRESET))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lab.client._cmd_lock.locked()
    writer.commands.set_radio.assert_not_awaited()
    writer.stop.assert_called_once()
    lab.transports[1].disconnect.assert_awaited()
    await recovered(lab)
    replacement.commands.send_device_query.assert_not_awaited()
