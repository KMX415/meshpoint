"""Exercise the dashboard's real attachment callback with an in-memory companion."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from meshcore import EventType

from src.api import server
from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
from src.config import AppConfig

pytestmark = pytest.mark.asyncio
KEY = bytes(range(16))
EMPTY = ("", bytes(16))
IDENTITY = "ac" * 32


class Companion:
    def __init__(self):
        self.slots = {n: (f"Saved{n}", KEY) for n in range(8)}
        self.commands = self
        self.get_channel = AsyncMock(side_effect=self._read)
        self.set_channel = AsyncMock(side_effect=self._write)
        self.set_name = AsyncMock(return_value=SimpleNamespace(type=EventType.OK))
        self.start_auto_message_fetching = AsyncMock()
        self.stop_auto_message_fetching = AsyncMock()

    def _read(self, slot):
        name, secret = self.slots[slot]
        return SimpleNamespace(
            type=EventType.OK,
            payload=dict(channel_idx=slot, channel_name=name, channel_secret=secret),
        )

    def _write(self, slot, name, secret):
        self.slots[slot] = (name, secret)
        return SimpleNamespace(type=EventType.OK)


def attach(source, radio, identity=IDENTITY):
    source._meshcore = radio
    source._serial_identity = identity
    source._connected = True


async def startup(keys, radio=None, *, late=False):
    config = AppConfig()
    config.transmit.enabled = True
    config.meshcore.channel_keys = keys
    config.meshcore.companion_name = "Configured"
    source = MeshcoreUsbCaptureSource()
    if late:
        source.late_attach = True
    if radio:
        attach(source, radio)
    coord = SimpleNamespace(capture_coordinator=SimpleNamespace(_sources=[source]), node_repo=None)
    tx = server._build_tx_service(config, coord)._meshcore_tx
    pending = [t for t in asyncio.all_tasks() if t.get_name() == "meshcore-initial-channel-sync"]
    await asyncio.gather(*pending)
    return source, tx


@pytest.mark.parametrize("initially_present", [True, False])
async def test_empty_config_preserves_all_slots_on_initial_attach_and_reconnect(initially_present):
    radio = Companion()
    source, tx = await startup({}, radio if initially_present else None)
    if not initially_present:
        attach(source, radio)
        await source._on_connected_callback()
    radio.set_name.assert_not_awaited()
    radio.get_channel.assert_not_awaited()
    radio.set_channel.assert_not_awaited()
    assert all(not tx.channel_available(n) for n in range(1, 8))

    reconnect = Companion()
    attach(source, reconnect)
    await source._on_connected_callback()
    reconnect.get_channel.assert_not_awaited()
    reconnect.set_channel.assert_not_awaited()
    reconnect.set_name.assert_awaited_once_with("Configured")


async def test_automatic_sync_fills_only_known_empty_slots_and_verifies_each():
    radio = Companion()
    radio.slots[2] = EMPTY
    radio.slots[4] = ("Other", bytes(16))
    before = radio.slots.copy()
    keys = {"Saved1": KEY.hex(), "New": KEY.hex(), "Bad": "invalid", "Conflict": KEY.hex()}
    source, tx = await startup(keys, radio)
    radio.set_channel.assert_awaited_once_with(2, "New", KEY)
    assert radio.slots == {**before, 2: ("New", KEY)}
    assert [n for n in range(8) if tx.channel_available(n)] == [0, 1, 2]

    # Stale, missing and invalid slots must not grant TX after reconnect.
    reconnect = Companion()
    reconnect.slots[1] = ("Saved1", bytes(16))
    del reconnect.slots[2]
    reconnect.get_channel.side_effect = lambda n: reconnect._read(n) if n < 2 else None
    attach(source, reconnect)
    await source._on_connected_callback()
    reconnect.set_channel.assert_not_awaited()
    assert [n for n in range(8) if tx.channel_available(n)] == [0]


async def test_late_attach_verifies_matches_without_provisioning_or_renaming():
    source, tx = await startup({"Saved1": KEY.hex(), "New": KEY.hex()})
    radio = Companion()
    radio.slots[2] = EMPTY
    attach(source, radio)
    await source._on_connected_callback()
    radio.set_channel.assert_not_awaited()
    radio.set_name.assert_not_awaited()
    assert [n for n in range(8) if tx.channel_available(n)] == [0, 1]
    assert not (await tx.send_channel_message(2, "dummy")).success

    # A deliberate settings save still replaces and removes channels.
    await tx.sync_channels({"New": KEY.hex()}, verify=True)
    assert radio.slots[0] == ("Saved0", KEY)
    assert radio.slots[1] == ("New", KEY)
    assert all(radio.slots[n] == EMPTY for n in range(2, 8))


async def test_late_attach_before_dashboard_binding_remains_read_only():
    radio = Companion()
    radio.slots[2] = EMPTY
    _, tx = await startup({"Saved1": KEY.hex(), "New": KEY.hex()}, radio, late=True)
    radio.set_channel.assert_not_awaited()
    radio.set_name.assert_not_awaited()
    assert [n for n in range(8) if tx.channel_available(n)] == [0, 1]


@pytest.mark.parametrize("identity", [None, "bc" * 32])
async def test_different_or_missing_identity_does_not_receive_configured_settings(identity):
    source, tx = await startup({"Saved1": KEY.hex(), "New": KEY.hex()}, Companion())
    replacement = Companion()
    replacement.slots[2] = EMPTY
    attach(source, replacement, identity)
    await source._on_connected_callback()
    replacement.set_channel.assert_not_awaited()
    replacement.set_name.assert_not_awaited()
    replacement.get_channel.assert_not_awaited()
    assert not tx.channel_available(1)
    assert not tx.channel_available(2)


@pytest.mark.parametrize("when", ["before_task", "queued", "paused"])
async def test_queued_sync_does_not_follow_changed_handle(when):
    source, tx = await startup({"New": KEY.hex()}, Companion())
    previous = Companion()
    previous.slots[1] = EMPTY
    attach(source, previous)
    replacement = Companion()
    replacement.slots[1] = EMPTY
    if when == "queued":
        async with tx._cmd_lock:
            job = asyncio.create_task(source._on_connected_callback())
            await asyncio.sleep(0)
            attach(source, replacement)
        await job
    elif when == "paused":
        previous.stop_auto_message_fetching.side_effect = lambda: attach(source, replacement)
        await source._on_connected_callback()
    else:
        job = source._on_connected_callback()
        attach(source, replacement)
        await job
    for radio in (previous, replacement):
        radio.set_channel.assert_not_awaited()
        radio.set_name.assert_not_awaited()
    assert not tx.channel_available(1)
