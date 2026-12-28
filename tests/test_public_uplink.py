"""Offline regression tests for the release uploader and its configuration edges."""

import asyncio
import base64
import json
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.analytics.stats_reporter import StatsReporter
from src.api.routes import system_config_routes as routes
from src.api.upstream_client import UpstreamClient
from src.config import AppConfig, UpstreamConfig
from src.decode.crypto_service import CryptoService
from src.models.device_identity import DeviceIdentity
from tests.test_public_native import PRIVATE, PRIVATE_B64, native, wire
from tests.test_public_advert import FLOOD, SENT, signed


def running():
    cfg = AppConfig()
    cfg.device.device_id = "existing"
    cfg.radio.frequency_mhz = 906.875
    cfg.capture.sources = ["meshcore_usb", "concentrator"]
    cfg.upstream = UpstreamConfig(
        enabled=True, url="wss://custom.invalid", auth_token="synthetic-only"
    )
    identity = DeviceIdentity(device_id=cfg.device.device_id, latitude=12, longitude=34)
    crypto = CryptoService()
    crypto.add_channel_key("private", PRIVATE_B64)
    client = UpstreamClient(
        cfg.upstream, identity, StatsReporter(), settings=cfg, crypto=crypto
    )
    client._connection = SimpleNamespace(send=AsyncMock())
    client._running = client._connected = True
    return cfg, client, crypto


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["disable", "key", "destination", "identity", "channel", "retired", "radio"],
)
async def test_pending_public_packet_checked_after_lock(change):
    cfg, client, crypto = running()
    packet = native(crypto, wire())
    packet.signal.rssi, packet.signal.snr = -91, 4.25
    client.send_packet(packet)
    assert client.buffer_size == 1
    async with client._send_lock:
        flushing = asyncio.create_task(client._flush_buffer())
        await asyncio.sleep(0)
        if change == "disable":
            cfg.upstream.enabled = False
        elif change == "key":
            cfg.upstream.auth_token = "new-token"
        elif change == "destination":
            cfg.upstream.url = "wss://other.invalid"
        elif change == "identity":
            cfg.device.device_id = "replacement"
        elif change == "channel":
            crypto.add_channel_key("alias", "AQ==")
        elif change == "radio":
            cfg.radio.spreading_factor = 12
        else:
            packet.receive_origin.epoch.active = False
    await flushing
    client._connection.send.assert_not_awaited()
    assert client.buffer_size == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rssi,snr,expected",
    [
        (-105.5, -2.75, {"rssi": -105.5, "snr": -2.75}),
        (-141, -40, {"rssi": -141, "snr": -40}),
        (0, 40, {"rssi": 0, "snr": 40}),
        (-92, None, {"rssi": -92}),
        (None, 0, {"snr": 0}),
        (-100, float("nan"), {"rssi": -100}),
        (None, None, {}),
        (True, False, {}),
        ("-91", {}, {}),
        (-142, 41, {}),
        (1, -41, {}),
        (float("-inf"), float("inf"), {}),
    ],
)
async def test_native_reading_stays_with_its_frame(rssi, snr, expected):
    _, client, crypto = running()
    first = native(crypto, wire())
    first.signal.rssi, first.signal.snr = rssi, snr
    client.send_packet(first)
    # Later enrichment or a second packet from the same node must not
    # supply or replace any reading from the first observation.
    first.signal.rssi, first.signal.snr = -123, 8
    second_raw = wire(body=b"second")
    second = native(crypto, second_raw)
    second.signal.rssi, second.signal.snr = -78, 3
    client.send_packet(second)
    await client._flush_buffer()
    calls = client._connection.send.await_args_list
    assert len(calls) == 2
    for call, frame, signal in zip(calls, (wire(), second_raw), (expected, {"rssi": -78, "snr": 3})):
        evidence = dict(
            schema=1, protocol="meshtastic", radio_frame=base64.b64encode(frame).decode()
        )
        if signal:
            evidence.update(schema=4, signal=signal)
        assert json.loads(call.args[0])["public_evidence"] == evidence


@pytest.mark.asyncio
async def test_only_public_frames_use_upload_limit():
    cfg, client, crypto = running()
    private = native(crypto, wire(body=b"hidden", key=PRIVATE))
    private.signal.rssi, private.signal.snr = -83, 2
    for _ in range(200):
        client.send_packet(private)
    client._buffer.append({"data": {"text": "hidden"}})
    client.send_packet(native(crypto, wire()))
    await client._flush_buffer()
    client._connection.send.assert_awaited_once()
    data = json.loads(client._connection.send.await_args.args[0])
    assert set(data) == {"device_id", "type", "timestamp", "public_evidence"}
    assert data["public_evidence"] == dict(
        schema=1, protocol="meshtastic", radio_frame=base64.b64encode(wire()).decode()
    )
    assert client._rate_limiter.current_rate == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update",
    [
        dict(enable_source=False),
        dict(serial_port="/dev/ttyUSB1"),
        dict(auto_detect=False),
    ],
)
async def test_usb_config_change_retires_public_logs_only(update):
    cfg, client, crypto = running()
    source = MagicMock()
    session = SimpleNamespace(active=lambda: not source.set_public_log_callback.called)
    routes.init_routes(cfg, meshcore_sources=[source])
    try:
        with (
            patch("src.api.upstream_client.time", return_value=SENT),
            patch.object(routes, "save_section_to_yaml"),
            patch.object(routes, "_serial_ports", return_value=[]),
        ):
            client.offer_log(session, FLOOD)
            assert client.buffer_size == 1
            await routes.update_meshcore_usb(
                routes.MeshcoreUsbUpdate(**update), MagicMock(), MagicMock()
            )
            source.set_public_log_callback.assert_called_once_with(None)
            source.stop.assert_not_called()
            client.offer_log(session, FLOOD)
            client.send_packet(native(crypto, wire()))
            await client._flush_buffer()
            client._connection.send.assert_awaited_once()
            assert (
                json.loads(client._connection.send.await_args.args[0])[
                    "public_evidence"
                ]["protocol"]
                == "meshtastic"
            )
    finally:
        routes.reset_routes()


@pytest.mark.asyncio
async def test_ampersand_position_then_no_position_preserve_signed_logs():
    _, client, _ = running()
    signer = Ed25519PrivateKey.generate()
    session = SimpleNamespace(active=lambda: True)
    records = [
        signed(b"\x91" + struct.pack("<ii", 1, 2) + b"R&D", signer=signer),
        signed(b"\x81R&D", signer=signer, sent=SENT + 1),
    ]
    with patch("src.api.upstream_client.time") as clock:
        for offset, record in enumerate(records):
            clock.return_value = SENT + offset
            client.offer_log(session, record)
        await client._flush_buffer()
    assert [json.loads(c.args[0])["public_evidence"] for c in client._connection.send.await_args_list] == [
        {"schema": 3, "protocol": "meshcore", "receive_log": base64.b64encode(record).decode()}
        for record in records
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("age,delay,retire,allowed", [
    (45, 14.99, False, True),
    (0, 15, False, False),
    (59, 1, False, False),
    (0, 1, True, False),
])
async def test_ampersand_log_rechecked_before_send(age, delay, retire, allowed):
    _, client, _ = running()
    session = SimpleNamespace(active=lambda: True)
    with patch("src.api.upstream_client.time") as clock:
        clock.return_value = SENT + age
        client.offer_log(session, signed(b"\x81R&D"))
        assert client.buffer_size == 1
        clock.return_value += delay
        if retire:
            session.active = lambda: False
        await client._flush_buffer()
    assert client._connection.send.await_count == int(allowed)
    assert client.buffer_size == 0


@pytest.mark.asyncio
async def test_status_never_calls_local_roster_and_resets_after_success():
    _, client, _ = running()
    reporter = client._stats_reporter
    reporter.record_node({"node_id": "hidden", "latitude": 41.9999999})
    reporter.record_packet("meshcore", "position", -85, 3, 0, 0)

    async def sent(raw):
        assert set(json.loads(raw)) == {"device_id", "type", "timestamp"}
        assert reporter.total_packets == 1
        client._connected = False

    client._connection.send.side_effect = sent
    client.HEARTBEAT_INTERVAL_SECONDS = 0
    with patch.object(reporter, "build_node_roster", side_effect=AssertionError):
        await client._heartbeat_loop()
    assert reporter.total_packets == 0 and not reporter.build_node_roster()
    assert client._build_registration()["device"] == {"device_id": "existing"}
