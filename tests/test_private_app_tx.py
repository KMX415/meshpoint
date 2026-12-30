"""PRIVATE_APP uses the real native send path with an in-memory HAL."""

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import struct
import threading
from unittest.mock import Mock

from meshtastic.protobuf.mesh_pb2 import Data
import pytest

from src.config import RadioConfig, TransmitConfig
from src.decode.crypto_service import CryptoService
from src.hal.sx1302_wrapper import SX1302Wrapper
from src.transmit.duty_cycle import DutyCycleTracker
from src.transmit.tx_service import TxService

LOCAL = 0x12345678
REMOTE = 0xABCDEF01
KEY = bytes(range(16))
PSK = base64.b64encode(KEY).decode()


@pytest.fixture
def tx():
    wrapper = SX1302Wrapper(lib_path="unused")
    wrapper._started = True
    wrapper._lib = Mock()
    wrapper._lib.lgw_send.return_value = 0
    wrapper._lib.lgw_time_on_air.return_value = 20
    wrapper.get_tx_status = Mock(side_effect=[2, 4, 2])
    crypto = CryptoService()
    crypto.add_channel_key("private", PSK)
    return TxService(
        wrapper=wrapper, crypto=crypto,
        transmit_config=TransmitConfig(enabled=True, node_id=LOCAL, hop_limit=2),
        radio_config=RadioConfig(frequency_mhz=906.875),
        duty_tracker=DutyCycleTracker(max_duty_percent=1),
        persist_derived_node_id=False,
    )


async def send(tx, payload=b"Qtest", dest=REMOTE, channel=1, hops=None, allowed=lambda: True):
    return await tx.send_private_app(payload, dest, channel, hops, permitted=allowed)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel,hops", [(0, None), (1, 0), (1, 2)])
async def test_binary_unicast_exact_slot_and_max_size(tx, channel, hops):
    payload = b"Q" + bytes(range(199))
    tx._crypto.set_keypair(bytes(32), bytes(32))
    result = await send(tx, payload, f"!{REMOTE:08x}", channel, hops)
    assert result.success and result.status == "completed" and result.airtime_ms == 20
    assert tx.private_app_budget_ms() == 35_980
    radio = tx._wrapper._lib.lgw_send.call_args.args[0]._obj
    frame = bytes(radio.payload[:radio.size])
    dest, source, pid, flags, hint, _, _ = struct.unpack("<III4B", frame[:16])
    assert (dest, source, pid) == (REMOTE, LOCAL, int(result.packet_id, 16))
    assert flags == (2 if hops is None else hops) * 33  # hop_start and hop_limit only
    name, key = tx._crypto.meshtastic_rx_slots()[channel]
    assert hint == tx._crypto.compute_channel_hash(name, key)
    data = Data.FromString(tx._crypto.decrypt_meshtastic(frame[16:], pid, source, key))
    assert data.portnum == 256 and data.payload == payload and not data.want_response


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"dest": "not-a-node"}, {"dest": "ffffffff"}, {"dest": 0}, {"dest": True},
    {"dest": LOCAL}, {"dest": -1}, {"dest": 2**32}, {"payload": b""},
    {"payload": "text"}, {"payload": bytes(201)}, {"channel": True},
    {"channel": -1}, {"channel": 2}, {"hops": -1}, {"hops": 3},
    {"hops": True}, {"allowed": lambda: False},
])
async def test_denied_before_hal(tx, kwargs):
    result = await send(tx, **kwargs)
    assert not result.success and result.status == "rejected"
    tx._wrapper.get_tx_status.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", ["invalid", "zero-key", "zero-hash", "alias", "collision"])
async def test_never_falls_back_to_public(tx, issue):
    if issue == "invalid":
        tx._crypto.add_channel_key("private", "abc")
    elif issue == "zero-key":
        tx._crypto.add_channel_key("private", "")
    elif issue == "zero-hash":
        tx._crypto.clear_channel_keys()
        tx._crypto.add_channel_key("aa", PSK)
    elif issue == "alias":
        tx._crypto.add_channel_key("alias", PSK)
    else:
        tx._crypto.add_channel_key("privatebb", base64.b64encode(bytes([7]) * 16).decode())
    assert (await send(tx)).status == "rejected"
    tx._wrapper._lib.lgw_send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["disabled", "stopped", "no-tracker", "node", "power", "region"])
async def test_unavailable_means_zero_budget_and_no_fallback(tx, reason):
    if reason == "disabled":
        tx._config.enabled = False
    elif reason == "stopped":
        tx._wrapper._started = False
    elif reason == "no-tracker":
        tx._duty = None
    elif reason == "node":
        tx._meshtasticd_tx = Mock(connected=True)
    elif reason == "power":
        tx._radio_config = RadioConfig(region="JP", frequency_mhz=923.375)
        tx._duty = DutyCycleTracker(region="JP")
        tx._config.tx_power_dbm = 14
    else:
        tx._radio_config.frequency_mhz = 868
    assert tx.private_app_budget_ms() == 0
    assert (await send(tx)).status == "rejected"
    tx._wrapper._lib.lgw_send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("airtime", [0, -1, None, RuntimeError("unavailable")])
async def test_invalid_airtime_never_uses_estimate(tx, airtime):
    tx._wrapper._lib.lgw_time_on_air.side_effect = [airtime]
    assert (await send(tx)).status == "rejected"
    tx._wrapper._lib.lgw_send.assert_not_called()
    assert tx.private_app_budget_ms() == 36_000


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["permission", "channel", "generation", "power", "disabled", "budget"])
async def test_recheck_after_busy_hal(tx, change):
    permit = True
    if change == "budget":
        tx._duty.record_tx(3_590)

    def busy(chain):
        nonlocal permit
        if tx._wrapper.get_tx_status.call_count > 1:
            return 2
        if change == "permission":
            permit = False
        elif change == "channel":
            tx._crypto.clear_channel_keys()
        elif change == "generation":
            tx._wrapper._generation += 1
        elif change == "power":
            tx._config.tx_power_dbm -= 1
        elif change == "disabled":
            tx._config.enabled = False
        else:
            tx._duty.max_duty_percent = 0.1
        return 4

    tx._wrapper.get_tx_status.side_effect = busy
    result = await send(tx, allowed=lambda: permit)
    assert not result.success and result.status == "rejected" and result.airtime_ms == 0
    if change == "budget":
        assert "duty" in result.error.lower()
        assert tx.private_app_budget_ms() == 10
    tx._wrapper._lib.lgw_send.assert_not_called()


@pytest.mark.asyncio
async def test_preflight_does_not_reserve_budget_and_serializes_competing_sends(tx):
    tx._duty.record_tx(35_970)
    assert tx.private_app_budget_ms() == tx.private_app_budget_ms() == 30
    tx._wrapper.get_tx_status.side_effect = [2, 4, 2, 2]
    first, second = await asyncio.gather(send(tx), send(tx))
    assert first.status == "completed"
    assert second.status == "rejected" and "duty" in second.error.lower()
    assert tx.private_app_budget_ms() == 10
    tx._wrapper._lib.lgw_send.assert_called_once()


@pytest.mark.asyncio
async def test_cancelled_while_queued_never_opens_hal(tx):
    async with tx._native_tx_lock:
        task = asyncio.create_task(send(tx))
        await asyncio.sleep(0)
        assert tx._native_send_tasks
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.gather(*tx._native_send_tasks)
    tx._wrapper.get_tx_status.assert_not_called()
    assert tx.private_app_budget_ms() == 36_000


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining,states,status", [
    (1911, [2], "rejected"),
    (1912, [2, 4, 2], "completed"),
    (1912, [2, 4, 0], "uncertain"),
])
async def test_longfast_final_charge_matches_encoded_frame(tx, remaining, states, status):
    tx._duty.record_tx(36_000 - remaining)
    tx._wrapper._lib.lgw_time_on_air.return_value = 2279
    tx._wrapper.get_tx_status.side_effect = states
    result = await send(tx, bytes(200))
    assert result.status == status
    assert tx._wrapper._lib.lgw_time_on_air.call_args.args[0]._obj.size == 222
    expected = 0 if status == "rejected" else 1912
    assert result.airtime_ms == expected
    assert tx.private_app_budget_ms() == remaining - expected
    assert tx._wrapper._lib.lgw_send.call_count == int(expected > 0)


@pytest.mark.asyncio
async def test_failed_completion_debits_airtime_once(tx):
    tx._wrapper.get_tx_status.side_effect = [2, 4, 0]
    result = await send(tx)
    assert not result.success and result.status == "uncertain"
    assert result.airtime_ms == 20 and tx.private_app_budget_ms() == 35_980


@pytest.mark.asyncio
@pytest.mark.parametrize("submitted", [False, True])
async def test_cancel_respects_submission_boundary(tx, submitted):
    entered, release = threading.Event(), threading.Event()

    def status(chain):
        n = tx._wrapper.get_tx_status.call_count
        if n == (2 if submitted else 1):
            entered.set()
            assert release.wait(2)
        return 4 if n == 2 else 2

    tx._wrapper.get_tx_status.side_effect = status
    task = asyncio.create_task(send(tx))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert tx._native_tx_lock.locked()
    finally:
        release.set()
        await asyncio.gather(*tx._native_send_tasks)
    assert tx._wrapper._lib.lgw_send.call_count == int(submitted)
    assert tx.private_app_budget_ms() == (35_980 if submitted else 36_000)


def test_worker_snapshots_share_existing_window(tx):
    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = pool.submit(lambda: [tx._duty.record_tx(1) for _ in range(300)])
        readings = list(pool.map(lambda _: tx.private_app_budget_ms(), range(300)))
        writes.result()
    assert all(35_700 <= reading <= 36_000 for reading in readings)
    assert tx.private_app_budget_ms() == 35_700
