"""Directed NodeInfo with dummy keys, protobufs and a mocked native radio."""

import asyncio
import base64
from unittest.mock import AsyncMock, Mock

import pytest
from meshtastic.protobuf import mesh_pb2

from src.config import RadioConfig, TransmitConfig
from src.decode.crypto_service import CryptoService
from src.decode.meshtastic_decoder import MeshtasticDecoder
from src.models.packet import Packet, PacketType, Protocol
from src.transmit.tx_service import TxService
from src.transmit.nodeinfo_exchange import NodeInfoExchanges
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin, trigger_packet


@pytest.fixture
def svc():
    crypto = CryptoService()
    crypto.add_channel_key("broken", "abc")
    crypto.add_channel_key("private", base64.b64encode(bytes(range(16))).decode())
    service = TxService(
        wrapper=Mock(),
        radio_config=RadioConfig(frequency_mhz=906.875),
        crypto=crypto,
        transmit_config=TransmitConfig(enabled=True, node_id=0x12345678),
        primary_channel_name="LongFast",
        persist_derived_node_id=False,
    )
    service._get_airtime = AsyncMock(return_value=100)
    service._send_native = AsyncMock(return_value=0)
    return service


def decode_send(svc):
    hal = svc._send_native.call_args.args[0]
    frame = bytes(hal.payload[: hal.size])
    packet = MeshtasticDecoder(svc._crypto).decode(frame)
    packet.capture_source = "concentrator"
    return frame, packet


def read_user(svc, frame, channel=0):
    """Inspect the full User on the wire, including optional protobuf presence."""
    inner = mesh_pb2.Data.FromString(
        svc._crypto.decrypt_meshtastic(
            frame[16:],
            int.from_bytes(frame[8:12], "little"),
            svc.source_node_id,
            key=svc._resolve_channel(channel)[1],
        )
    )
    assert inner.portnum == 4
    return inner, mesh_pb2.User.FromString(inner.payload)


def assert_unmonitored(user, expected):
    assert user.HasField("is_unmessagable") == (expected is not None)
    if expected is not None:
        assert user.is_unmessagable is expected


def main_origin(svc):
    radio = svc._radio_config
    return ReceiveOrigin(
        "main", "main", "test", ReceiveEpoch(),
        (round(radio.frequency_mhz * 1000000), radio.bandwidth_khz,
         radio.spreading_factor, radio.sync_word),
    )


@pytest.mark.asyncio
async def test_gateway_broadcast_default_and_explicit_override(svc):
    from src.transmit.nodeinfo_broadcaster import NodeInfoBroadcaster

    broadcaster = NodeInfoBroadcaster(svc, "Test gateway", "TEST")
    assert (await broadcaster.broadcast_now()).success
    _, packet = decode_send(svc)
    assert int(packet.decoded_payload["hw_model"]) == mesh_pb2.HardwareModel.PORTDUINO

    assert (await svc.send_nodeinfo("Test gateway", "TEST")).success
    _, packet = decode_send(svc)
    assert int(packet.decoded_payload["hw_model"]) == mesh_pb2.HardwareModel.PORTDUINO

    assert (await svc.send_nodeinfo("Test gateway", "TEST", hw_model=255)).success
    _, packet = decode_send(svc)
    assert int(packet.decoded_payload["hw_model"]) == mesh_pb2.HardwareModel.PRIVATE_HW


@pytest.mark.asyncio
async def test_broadcast_reads_live_unmonitored_setting_and_preserves_identity(svc):
    from src.transmit.nodeinfo_broadcaster import NodeInfoBroadcaster

    broadcaster = NodeInfoBroadcaster(svc, "Test gateway", "TEST")
    svc._crypto.set_keypair(private_key=bytes(32), public_key=bytes(range(32)))
    expected = mesh_pb2.User(
        id="!12345678",
        long_name="Test gateway",
        short_name="TEST",
        hw_model=mesh_pb2.HardwareModel.PORTDUINO,
        public_key=svc._crypto.public_key,
    )
    assert svc._config.nodeinfo.unmonitored is None
    for value, send in (
        (None, broadcaster.broadcast_now),
        (True, broadcaster._broadcast_once),
        (False, broadcaster.broadcast_now),
    ):
        svc._config.nodeinfo.unmonitored = value
        assert (await send()).success
        frame, _ = decode_send(svc)
        inner, user = read_user(svc, frame)
        assert_unmonitored(user, value)
        if value is not None:
            expected.is_unmessagable = value
        assert inner.payload == expected.SerializeToString()


@pytest.mark.asyncio
async def test_native_unmonitored_setting_does_not_change_daemon_owner(svc):
    svc._config.nodeinfo.unmonitored = True
    svc._meshtasticd_tx = Mock(connected=True, send_nodeinfo=AsyncMock())
    await svc.send_nodeinfo("Test gateway", "TEST")
    svc._meshtasticd_tx.send_nodeinfo.assert_awaited_once_with(
        "Test gateway", "TEST", hw_model=mesh_pb2.HardwareModel.PORTDUINO,
    )
    svc._send_native.assert_not_awaited()


def response(svc, request_id, channel=0, **kwargs):
    packet = Packet(
        packet_id="00112233",
        source_id="abcdef01",
        destination_id="12345678",
        protocol=Protocol.MESHTASTIC,
        packet_type=PacketType.NODEINFO,
        decrypted=True,
        capture_source="concentrator",
        receive_origin=main_origin(svc),
        matched_channel_index=channel,
        channel_hash=svc._resolve_channel(channel)[0],
        decoded_payload={
            "request_id": int(request_id, 16),
            "long_name": "Dummy peer",
            "id": "!abcdef01",
        },
    )
    for k, v in kwargs.items():
        setattr(packet, k, v)
    return packet


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [0, 2])
@pytest.mark.parametrize("unmonitored", [None, True, False])
async def test_wire_request_and_correlated_response(svc, channel, unmonitored):
    svc._config.nodeinfo.unmonitored = unmonitored
    result = await svc.request_nodeinfo("!abcdef01", channel=channel, hop_limit=4)
    assert result.success and result.status == "pending"
    frame, packet = decode_send(svc)
    assert packet.destination_id == "abcdef01"
    assert packet.hop_limit == 4
    assert packet.decoded_payload["want_response"]
    assert packet.decoded_payload["id"] == "!12345678"
    assert not packet.decoded_payload.get("request_id")
    assert packet.packet_id == result.packet_id
    inner, user = read_user(svc, frame, channel)
    assert inner.want_response and user.id == "!12345678"
    assert_unmonitored(user, unmonitored)
    assert user.hw_model == mesh_pb2.HardwareModel.PORTDUINO
    if channel:
        assert not MeshtasticDecoder(CryptoService()).decode(frame).decrypted
    reply = response(svc, result.packet_id, channel)
    assert svc.nodeinfo_exchanges.observe(reply, svc.source_node_id, svc._crypto)
    assert (
        svc.nodeinfo_exchanges.status(result.packet_id)["status"] == "response_received"
    )
    assert not svc.nodeinfo_exchanges.observe(reply, svc.source_node_id, svc._crypto)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"channel": 1},
        {"channel": 8},
        {"channel": -1},
        {"channel": True},
        {"hop_limit": 9},
        {"destination": "broadcast"},
        {"destination": "12345678"},
        {"destination": "nope"},
    ],
)
async def test_bad_destination_or_key_never_sends(svc, args):
    assert not (
        await svc.request_nodeinfo(**{"destination": "abcdef01", **args})
    ).success
    svc._send_native.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disabled", "companion", "missing_key", "no_radio"])
async def test_capability_fails_closed(svc, mode):
    if mode == "disabled":
        svc._config.enabled = False
    elif mode == "companion":
        svc._meshtasticd_tx = Mock(connected=True)
    elif mode == "missing_key":
        svc._crypto = CryptoService(default_key_b64="")
    else:
        svc._wrapper = None
    assert not (await svc.request_nodeinfo("abcdef01")).success
    svc._send_native.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"source_id": "abcdef02"},
        {"channel_hash": 99},
        {"matched_channel_index": 2},
        {"via_mqtt": True},
        {"capture_source": "serial"},
        {"decrypted": False},
        {"packet_type": PacketType.ROUTING},
        {"destination_id": "ffffffff"},
        {"decoded_payload": {"request_id": 1, "long_name": "Unrelated"}},
        {"decoded_payload": {"long_name": "Broadcast"}},
    ],
)
async def test_unrelated_packets_do_not_complete_exchange(svc, changes):
    result = await svc.request_nodeinfo("abcdef01")
    packet = response(svc, result.packet_id, **changes)
    svc.nodeinfo_exchanges.observe(packet, svc.source_node_id, svc._crypto)
    assert svc.nodeinfo_exchanges.status(result.packet_id)["status"] == "pending"


@pytest.mark.asyncio
async def test_timeout_and_newer_metadata_are_preserved(svc):
    now = [10.0]
    svc.nodeinfo_exchanges = NodeInfoExchanges(clock=lambda: now[0])
    result = await svc.request_nodeinfo("abcdef01")
    now[0] += 1
    update = response(
        svc,
        result.packet_id,
        packet_id="11111111",
        decoded_payload={"long_name": "New name"},
    )
    assert svc.nodeinfo_exchanges.observe(update, svc.source_node_id, svc._crypto)
    assert not svc.nodeinfo_exchanges.observe(
        response(svc, result.packet_id), svc.source_node_id, svc._crypto
    )
    assert (
        svc.nodeinfo_exchanges.status(result.packet_id)["status"] == "response_received"
    )
    now[0] += 61
    result = await svc.request_nodeinfo("abcdef01")
    now[0] += 91
    assert not svc.nodeinfo_exchanges.observe(
        response(svc, result.packet_id), svc.source_node_id, svc._crypto
    )
    assert svc.nodeinfo_exchanges.status(result.packet_id)["status"] == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["airtime", "send", "exception"])
async def test_tx_failure_is_not_pending(svc, mode):
    if mode == "airtime":
        svc._duty = Mock()
        svc._duty.check_budget.return_value = False
    elif mode == "send":
        svc._send_native.return_value = -1
    else:
        svc._send_native.side_effect = RuntimeError("dummy failure")
    result = await svc.request_nodeinfo("abcdef01")
    assert not result.success
    assert (
        svc.nodeinfo_exchanges.status(result.packet_id)["status"]
        == "transmission_failed"
    )


@pytest.mark.asyncio
async def test_fast_reply_before_send_returns(svc):
    async def send(*args):
        request_id = next(iter(svc.nodeinfo_exchanges.requests))
        svc.nodeinfo_exchanges.observe(
            response(svc, request_id), svc.source_node_id, svc._crypto
        )
        return 0

    svc._send_native.side_effect = send
    result = await svc.request_nodeinfo("abcdef01")
    assert result.status == "response_received"


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [0, 2])
@pytest.mark.parametrize("unmonitored", [None, True, False])
async def test_reply_uses_matched_key_not_hash_lookup(svc, channel, unmonitored):
    svc._config.nodeinfo.unmonitored = unmonitored
    packet = response(
        svc,
        "00000001",
        channel=channel,
        decoded_payload={"want_response": True, "long_name": "Dummy peer"},
        channel_hash=8,
    )
    await svc.reply_nodeinfo(packet)
    frame, reply = decode_send(svc)
    assert reply.destination_id == "abcdef01"
    assert reply.decoded_payload["request_id"] == int(packet.packet_id, 16)
    assert reply.decoded_payload["want_response"] is False
    assert int(reply.decoded_payload["hw_model"]) == mesh_pb2.HardwareModel.PORTDUINO
    assert reply.channel_hash == 8
    _, user = read_user(svc, frame, channel)
    assert_unmonitored(user, unmonitored)
    if channel:
        assert not MeshtasticDecoder(CryptoService()).decode(frame).decrypted
    svc._send_native.reset_mock()
    await svc.reply_nodeinfo(packet)
    svc._send_native.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"decoded_payload": {"request_id": 5, "want_response": True}},
        {"decoded_payload": {"long_name": "Announcement"}},
        {"matched_channel_index": None},
        {"matched_channel_index": 1},
        {"capture_source": "serial"},
        {"via_mqtt": True},
        {"destination_id": "ffffffff"},
        {"source_id": "12345678"},
    ],
)
async def test_invalid_reply_triggers_are_ignored(svc, changes):
    packet = response(svc, "00000001", decoded_payload={"want_response": True})
    for k, v in changes.items():
        setattr(packet, k, v)
    await svc.reply_nodeinfo(packet)
    svc._send_native.assert_not_awaited()


def test_tracker_bounds_and_rate_limits():
    now = [0.0]
    tracker = NodeInfoExchanges(clock=lambda: now[0], capacity=2)
    tracker.begin("1", "a", 8, b"key")
    with pytest.raises(ValueError):
        tracker.begin("2", "b", 8, b"key")
    now[0] = 6
    with pytest.raises(ValueError):
        tracker.begin("2", "a", 8, b"key")
    tracker.begin("2", "b", 8, b"key")
    now[0] = 12
    with pytest.raises(ValueError):
        tracker.begin("3", "c", 8, b"key")
    now[0] = 700
    assert tracker.status("1") is None
    tracker.begin("3", "c", 8, b"key")


def test_api_requires_admin():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.api.routes.messages import router

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.post("/api/messages/nodeinfo/abcdef01").status_code in (401, 403)
        assert client.get("/api/messages/nodeinfo/status/00000001").status_code in (
            401,
            403,
        )


@pytest.mark.asyncio
async def test_duplicate_request_not_replied_after_cooldown(svc):
    now = [10.0]
    svc.nodeinfo_exchanges = NodeInfoExchanges(clock=lambda: now[0])
    packet = response(svc, "00000001", decoded_payload={"want_response": True})
    await svc.reply_nodeinfo(packet)
    now[0] += 61
    await svc.reply_nodeinfo(packet)
    assert svc._send_native.await_count == 1


@pytest.mark.asyncio
async def test_coordinator_rejects_stale_metadata_before_key_cache(svc):
    from src.coordinator import PipelineCoordinator

    coord = object.__new__(PipelineCoordinator)
    coord.nodeinfo_exchange_service = svc
    coord._crypto = svc._crypto
    coord._node_repo = Mock(upsert=AsyncMock())
    packet = response(svc, "00000001")
    await coord._update_node(packet)
    coord._node_repo.upsert.assert_not_awaited()
    assert packet.to_dict()["nodeinfo_metadata_accepted"] is False


def test_authenticated_api_lifecycle_and_viewer_denial(svc, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.api.routes import messages
    from src.api.auth import dependencies
    from src.api.auth.jwt_session import JwtSessionService

    jwt = JwtSessionService("dummy-secret-for-tests-only-at-least-32-bytes", 30, 1)
    monkeypatch.setattr(dependencies, "_jwt_service", jwt)
    monkeypatch.setattr(messages, "_tx_service", svc)
    app = FastAPI()
    app.include_router(messages.router)
    with TestClient(app) as client:
        viewer = {"Authorization": "Bearer " + jwt.issue("reader", "viewer")}
        assert (
            client.post("/api/messages/nodeinfo/abcdef01", headers=viewer).status_code
            == 403
        )
        assert (
            client.get(
                "/api/messages/nodeinfo/status/00000001", headers=viewer
            ).status_code
            == 403
        )
        admin = {"Authorization": "Bearer " + jwt.issue("owner", "admin")}
        result = client.post(
            "/api/messages/nodeinfo/abcdef01?channel=2", headers=admin
        ).json()
        assert result["success"] and result["status"] == "pending"
        state = client.get(
            "/api/messages/nodeinfo/status/" + result["request_id"], headers=admin
        )
        assert state.json()["status"] == "pending"
        assert "key_digest" not in state.json()
        assert (
            client.get(
                "/api/messages/nodeinfo/status/deadbeef", headers=admin
            ).status_code
            == 404
        )


@pytest.mark.asyncio
async def test_short_destination_is_not_silently_accepted(svc):
    assert not (await svc.request_nodeinfo("abc")).success
    svc._send_native.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [0, 2])
async def test_inbound_request_through_handler_and_protobuf_decode(svc, channel):
    from src.transmit.meshtastic_inbound_handler import MeshtasticInboundHandler

    frame = svc._get_builder().build_nodeinfo_exchange(
        0xABCDEF01,
        svc.source_node_id,
        123,
        long_name="Dummy peer",
        short_name="TEST",
        channel_key=svc._resolve_channel(channel)[1],
        channel_hash=svc._resolve_channel(channel)[0],
    )
    packet = MeshtasticDecoder(svc._crypto).decode(frame)
    packet.capture_source = "concentrator"
    packet.receive_origin = main_origin(svc)
    await MeshtasticInboundHandler(svc, svc.source_node_id).handle(packet)
    _, reply = decode_send(svc)
    assert reply.decoded_payload["request_id"] == 123
    assert not reply.decoded_payload["want_response"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", [{"request_id": 1}, {"long_name": "Other", "id": "!00000001"}]
)
async def test_malformed_or_mismatched_identity_cannot_update(svc, payload):
    packet = response(svc, "00000001", decoded_payload=payload)
    assert not svc.nodeinfo_exchanges.observe(packet, svc.source_node_id, svc._crypto)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["direct", "handler"])
@pytest.mark.parametrize("kind", ["receive_only", "unknown", "missing", "stale", "retuned"])
async def test_nodeinfo_reply_rejects_untrusted_receive_origin(svc, entry, kind):
    from src.transmit.meshtastic_inbound_handler import MeshtasticInboundHandler

    packet = response(svc, "00000001", channel=2,
                      decoded_payload={"want_response": True})
    if kind in ("receive_only", "unknown"):
        packet.receive_origin = ReceiveOrigin("extra", kind, "test", ReceiveEpoch())
    elif kind == "missing":
        packet.receive_origin = None
    elif kind == "stale":
        packet.receive_origin.epoch.active = False
    else:
        svc._radio_config.frequency_mhz += 0.25
    if entry == "direct":
        await svc.reply_nodeinfo(packet)
    else:
        await MeshtasticInboundHandler(svc, svc.source_node_id).handle(packet)
    svc._send_native.assert_not_awaited()
    assert trigger_packet.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["queue", "worker"])
async def test_nodeinfo_provenance_rechecked_at_native_send(svc, monkeypatch, boundary):
    now = [100.0]
    svc.nodeinfo_exchanges = NodeInfoExchanges(clock=lambda: now[0])
    packet = response(svc, "00000001", channel=2,
                      decoded_payload={"want_response": True})
    svc._wrapper.send.return_value = 0
    svc._duty = Mock()
    svc._duty.check_budget.return_value = True
    native = TxService._send_native.__get__(svc, TxService)
    entered = asyncio.Event()

    async def send(*args, **kwargs):
        entered.set()
        return await native(*args, **kwargs)

    svc._send_native = send
    if boundary == "queue":
        await svc._native_tx_lock.acquire()
    else:
        async def worker(fn):
            packet.receive_origin.epoch.active = False
            return fn()
        monkeypatch.setattr(asyncio, "to_thread", worker)
    task = asyncio.create_task(svc.reply_nodeinfo(packet))
    await asyncio.wait_for(entered.wait(), timeout=2)
    if boundary == "queue":
        packet.receive_origin.epoch.active = False
        svc._native_tx_lock.release()
    await asyncio.wait_for(task, timeout=2)
    svc._wrapper.send.assert_not_called()
    svc._duty.record_tx.assert_not_called()
    assert trigger_packet.get() is None
    # Respect the shared cooldown before checking the next manual request.
    now[0] += 6
    # A stale automatic reply must not contaminate a later user-initiated request.
    result = await svc.request_nodeinfo("abcdef02", channel=2)
    assert result.success
    svc._wrapper.send.assert_called_once()
    svc._duty.record_tx.assert_called_once()
