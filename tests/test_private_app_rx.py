"""Synthetic PRIVATE_APP frames through the actual decoder and coordinator."""

import base64
import logging
import struct
import sys
from unittest.mock import AsyncMock, Mock

import pytest
from meshtastic.protobuf import mesh_pb2, portnums_pb2

from src.config import AppConfig
from src.coordinator import PipelineCoordinator
from src.models.packet import PacketType, Protocol, RawCapture
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin

LOCAL = 0x12345678
PEER = 0x12340001
KEY = bytes(range(16))
PSK = base64.b64encode(KEY).decode()
BODY = b"private-test-canary"
RADIO = (906875000, 250, 11, 0x2B)
PORT = portnums_pb2.PRIVATE_APP


@pytest.fixture
def pipeline():
    config = AppConfig()
    config.storage.database_path = ":memory:"
    config.transmit.node_id = LOCAL
    config.transmit.enabled = False
    config.radio.frequency_mhz = RADIO[0] / 1e6
    coord = PipelineCoordinator(config)
    coord._crypto.add_channel_key("broken", "abc")  # reserve slot 1
    coord._crypto.add_channel_key("private", PSK)
    coord._store_packet = AsyncMock()
    coord._notify_callbacks = Mock()
    coord._relay.process_packet = AsyncMock()
    coord._publish_mqtt = Mock()
    coord._record_stats = Mock()
    coord.private_app_rx = Mock()
    return coord


def capture(coord, *, dest=LOCAL, source=PEER, port=PORT, via_mqtt=False,
            name="private", key=KEY):
    hint = coord._crypto.compute_channel_hash(name, key)
    header = struct.pack("<III4B", dest, source, 699, 0x6B | (via_mqtt << 4), hint, 0, 0)
    data = mesh_pb2.Data(portnum=port, payload=BODY, bitfield=1)
    wire = header + coord._crypto.encrypt_meshtastic(data.SerializeToString(), 699, source, key)
    return RawCapture(
        wire, None, "concentrator", protocol_hint=Protocol.MESHTASTIC, if_chain=8,
        receive_origin=ReceiveOrigin("main", "main", "test", ReceiveEpoch(), RADIO),
    )


def assert_private(coord, *, relayed=False):
    coord._store_packet.assert_not_called()
    coord._notify_callbacks.assert_not_called()
    coord._publish_mqtt.assert_not_called()
    coord._record_stats.assert_not_called()
    if not relayed:
        coord._relay.process_packet.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [0, 2])
async def test_exact_local_delivery_without_shared_side_effects(pipeline, slot):
    name, key = pipeline._crypto.meshtastic_rx_slots()[slot]
    raw = capture(pipeline, name=name, key=key)
    await pipeline._process_capture(raw)
    pipeline.private_app_rx.assert_called_once()
    packet = pipeline.private_app_rx.call_args.args[0]
    assert packet.receive_origin is raw.receive_origin
    assert packet.raw_app_payload == BODY
    assert packet.private_app_slot_verified and packet.matched_channel_index == slot
    assert packet.packet_type == PacketType.UNKNOWN
    assert packet.channel_unverified and packet.ok_to_mqtt is None
    assert packet.to_dict()["decoded_payload"] == {"portnum": 256}
    assert "private_app_slot_verified" not in packet.to_dict()
    assert_private(pipeline)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_no_fallback_or_exception_text_on_receiver_failure(pipeline, caplog, failed):
    caplog.set_level(logging.DEBUG)
    pipeline.private_app_rx = Mock(side_effect=ValueError(BODY)) if failed else None
    await pipeline._process_capture(capture(pipeline))
    if failed:
        pipeline.private_app_rx.assert_called_once()
    assert BODY.decode() not in caplog.text and BODY.hex() not in caplog.text
    assert f"{PEER:08x}" not in caplog.text
    assert_private(pipeline)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "self", "zero", "broadcast_source", "missing_identity", "mqtt", "passive", "stale",
    "wrong_radio", "unknown_origin", "serial", "predecoded", "api", "unmatched_name",
    "zero_hash", "hash_collision", "alias",
])
async def test_reject_ineligible_receives_before_shared_observers(pipeline, case):
    source = {"self": LOCAL, "zero": 0, "broadcast_source": 0xFFFFFFFF}.get(case, PEER)
    name = {"unmatched_name": "remote", "zero_hash": "aa"}.get(case, "private")
    if case == "zero_hash":
        pipeline._crypto.add_channel_key(name, PSK)
    elif case == "hash_collision":
        pipeline._crypto.add_channel_key("etavirp", base64.b64encode(KEY[::-1]).decode())
    elif case == "alias":
        pipeline._crypto.add_channel_key("alias", PSK)
    raw = capture(pipeline, source=source, name=name, via_mqtt=case == "mqtt")
    if case == "missing_identity":
        pipeline.set_gateway_node_id(0)
    elif case == "passive":
        raw.receive_origin = ReceiveOrigin("other", "receive_only", "test", ReceiveEpoch(), RADIO)
    elif case == "stale":
        raw.receive_origin.epoch.active = False
    elif case == "wrong_radio":
        pipeline._config.radio.frequency_mhz += 1
    elif case == "unknown_origin":
        raw.receive_origin = None
    elif case == "serial":
        raw.capture_source = "serial"
    elif case == "predecoded":
        raw.pre_decoded = {"portnum": PORT, "payload": BODY, "bitfield": 1}
    elif case == "api":
        raw.meshtastic_api_packet = {
            "from": PEER, "to": LOCAL, "id": 699,
            "decoded": {"portnum": "PRIVATE_APP", "text": BODY.decode(), "bitfield": 1},
        }
    await pipeline._process_capture(raw)
    pipeline.private_app_rx.assert_not_called()
    assert_private(pipeline)


@pytest.mark.asyncio
@pytest.mark.parametrize("dest", [0xFFFFFFFF, 0x12345679])
async def test_nonlocal_private_packet_only_reaches_existing_relay_policy(pipeline, dest):
    raw = capture(pipeline, dest=dest)
    await pipeline._process_capture(raw)
    pipeline.private_app_rx.assert_not_called()
    assert_private(pipeline, relayed=True)
    pipeline._relay.process_packet.assert_awaited_once()
    packet = pipeline._relay.process_packet.call_args.args[0]
    assert packet.raw_radio_packet == raw.payload
    assert packet.raw_app_payload is None and packet.decoded_payload == {"portnum": PORT}


@pytest.mark.asyncio
@pytest.mark.parametrize("port", [1, 257])
async def test_other_ports_keep_existing_pipeline(pipeline, port):
    await pipeline._process_capture(capture(pipeline, port=port))
    pipeline.private_app_rx.assert_not_called()
    pipeline._store_packet.assert_awaited_once()
    packet = pipeline._store_packet.call_args.args[0]
    assert not packet.private_app_slot_verified
    if port == 1:
        assert packet.decoded_payload["text"] == BODY.decode() and packet.ok_to_mqtt
    else:
        assert packet.decoded_payload == {"portnum": port, "raw_hex": BODY.hex()}
        assert packet.channel_unverified and packet.ok_to_mqtt is None
    pipeline._notify_callbacks.assert_called_once_with(packet)
    pipeline._relay.process_packet.assert_awaited_once_with(packet)
    pipeline._publish_mqtt.assert_called_once_with(packet)
    pipeline._record_stats.assert_called_once_with(packet)


def test_malformed_and_unclassifiable_data_never_fall_back_to_plaintext_hex(pipeline, monkeypatch):
    decoder = pipeline._router.meshtastic_decoder
    data = mesh_pb2.Data(portnum=PORT, payload=BODY).SerializeToString()
    assert data.startswith(b"\x08\x80\x02")
    assert decoder._decode_payload(data[:-1])[0] is None
    monkeypatch.setitem(sys.modules, "meshtastic.protobuf", None)
    assert decoder._decode_payload(data)[0] is None
    assert decoder._decode_payload(data, strict=True)[0] is None
