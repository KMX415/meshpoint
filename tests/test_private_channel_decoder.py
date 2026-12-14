"""Offline PSK selection regressions. No broker, radio or real channel data."""
import base64
import struct
from unittest.mock import AsyncMock, Mock

import pytest
from meshtastic.protobuf import mesh_pb2 as mesh, telemetry_pb2

from src.config import MqttConfig
from src.decode.crypto_service import CryptoService
from src.decode.meshtastic_decoder import MeshtasticDecoder
from src.models.packet import PacketType
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin
from src.relay.mqtt_publisher import MqttPublisher
from src.transmit.meshtastic_inbound_handler import MeshtasticInboundHandler, should_handle_inbound

KEY = bytes(range(16))
PSK = base64.b64encode(KEY).decode()
SOURCE = 0x12345678
LOCAL = 0xABCDEF01
Data = mesh.Data


@pytest.fixture
def crypto():
    service = CryptoService()
    service.add_channel_key("broken", "abc")
    service.add_channel_key("private", PSK)
    return service


def frame(crypto, data, pid=699, name="private", dest=0xFFFFFFFF):
    hint = crypto.compute_channel_hash(name, KEY)
    header = struct.pack("<III4B", dest, SOURCE, pid, 0x6B, hint, 0, 0)
    return header + crypto.encrypt_meshtastic(data.SerializeToString(), pid, SOURCE, KEY)


def publisher():
    config = MqttConfig(enabled=True, publish_json=True, publish_channels=["private"])
    pub = MqttPublisher(config, "test", {"private": PSK})
    pub._connected = True
    pub._client = Mock()
    pub._client.publish.return_value.rc = 0
    return pub


@pytest.mark.parametrize("data,expected", [
    (Data(portnum=1, payload=b"x"), PacketType.TEXT),
    (Data(portnum=70, want_response=True), PacketType.TRACEROUTE),
    (Data(portnum=70, request_id=42, payload=mesh.RouteDiscovery(
        route=[12345], snr_towards=[4, 5]).SerializeToString()), PacketType.TRACEROUTE),
    (Data(portnum=5, request_id=42), PacketType.ROUTING),
    (Data(portnum=5, request_id=42, payload=mesh.Routing(error_reason=1).SerializeToString()), PacketType.ROUTING),
    (Data(portnum=4, payload=mesh.User(short_name="Test").SerializeToString()), PacketType.NODEINFO),
    (Data(portnum=3, payload=mesh.Position(latitude_i=100, longitude_i=200).SerializeToString()), PacketType.POSITION),
    (Data(portnum=67, payload=telemetry_pb2.Telemetry(
        device_metrics=telemetry_pb2.DeviceMetrics(battery_level=50)).SerializeToString()), PacketType.TELEMETRY),
    (Data(portnum=71, payload=mesh.NeighborInfo(node_id=1234).SerializeToString()), PacketType.NEIGHBORINFO),
])
def test_private_frames_keep_slot_and_type(crypto, data, expected):
    decoder = MeshtasticDecoder(crypto)
    for pid in (1, 3, 9, 699, 1580, 2894):
        packet = decoder.decode(frame(crypto, data, pid))
        assert packet.packet_type == expected
        assert packet.matched_channel_index == 2
        assert not packet.channel_unverified


def test_false_consent_with_missing_or_present_key(crypto):
    # With the public PSK this ciphertext parses as Data(bitfield odd, portnum 0).
    wire = frame(crypto, Data(portnum=1, payload=b"abc", bitfield=0))
    public = CryptoService()
    wrong = Data.FromString(public.decrypt_meshtastic(wire[16:], 699, SOURCE))
    assert wrong.portnum == 0 and wrong.bitfield & 1
    pub = publisher()
    for keys in (public, crypto):
        packet = MeshtasticDecoder(keys).decode(wire)
        assert packet.decrypted == (keys is crypto)
        assert packet.ok_to_mqtt is not True
        assert not pub.publish(packet)
    pub._client.publish.assert_not_called()
    assert packet.decoded_payload["text"] == "abc"
    opted_in = frame(crypto, Data(portnum=1, payload=b"abc", bitfield=1))
    assert pub.publish(MeshtasticDecoder(crypto).decode(opted_in))
    assert pub._client.publish.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [
    Data(portnum=1, payload=b"test", bitfield=1),
    Data(portnum=70, want_response=True),
    Data(portnum=67, want_response=True),
    Data(portnum=4, want_response=True, payload=mesh.User(short_name="Test").SerializeToString()),
])
async def test_unmapped_name_preserves_readable_packet_without_actions(crypto, data):
    wire = frame(crypto, data, name="remote", dest=LOCAL)
    packet = MeshtasticDecoder(crypto).decode(wire)
    assert packet.decrypted and packet.matched_channel_index == 2
    assert packet.channel_hash == wire[13] and packet.channel_unverified
    assert packet.ok_to_mqtt is None
    assert not should_handle_inbound(packet, f"{LOCAL:08x}")
    tx = AsyncMock()
    await MeshtasticInboundHandler(tx, LOCAL).handle(packet)
    assert not tx.mock_calls


def test_duplicate_key_alias_and_colliding_hash(crypto):
    crypto.add_channel_key("alias", PSK)
    data = Data(portnum=1, payload=b"ok", bitfield=1)
    decoder = MeshtasticDecoder(crypto)
    alias = decoder.decode(frame(crypto, data, name="alias"))
    assert alias.matched_channel_index == 3 and alias.ok_to_mqtt is True
    # XOR is unchanged by permuting the channel name and key.
    crypto.add_channel_key("etavirp", base64.b64encode(KEY[::-1]).decode())
    packet = decoder.decode(frame(crypto, data))
    assert packet.decrypted and packet.matched_channel_index == 2
    assert packet.channel_unverified and packet.ok_to_mqtt is None
    assert not publisher().publish(packet)


@pytest.mark.asyncio
async def test_two_plausible_keys_never_select_first(crypto):
    data = Data(portnum=70, want_response=True, bitfield=1)
    crypto.decrypt_meshtastic = Mock(side_effect=[
        data.SerializeToString(), Data(portnum=1, payload=b"other").SerializeToString()
    ])
    packet = MeshtasticDecoder(crypto).decode(frame(crypto, data, dest=LOCAL))
    assert not packet.decrypted and packet.packet_type == PacketType.ENCRYPTED
    assert packet.matched_channel_index is None and packet.ok_to_mqtt is None
    tx = AsyncMock()
    await MeshtasticInboundHandler(tx, LOCAL).handle(packet)
    assert not tx.mock_calls


@pytest.mark.parametrize("data", [
    Data(portnum=70, payload=b"\xff", bitfield=1),
    Data(portnum=1, payload=b"\xff", bitfield=1),
    Data(portnum=67, dest=42, bitfield=1),
    Data(bitfield=1),
])
def test_malformed_or_portless_data_does_not_authorize_actions(crypto, data):
    packet = MeshtasticDecoder(crypto).decode(frame(crypto, data))
    assert not packet.decrypted and packet.ok_to_mqtt is None
    assert not publisher().publish(packet)


@pytest.mark.asyncio
async def test_private_request_reaches_handler_only_with_correct_key(crypto):
    wire = frame(crypto, Data(portnum=70, want_response=True), pid=1580, dest=LOCAL)
    tx = AsyncMock()
    handler = MeshtasticInboundHandler(tx, LOCAL)
    public = MeshtasticDecoder(CryptoService()).decode(wire)
    assert not public.decrypted and public.ok_to_mqtt is None
    await handler.handle(public)
    assert not tx.mock_calls
    private = MeshtasticDecoder(crypto).decode(wire)
    tx.send_traceroute_reply.return_value = Mock(success=True)
    await handler.handle(private)
    tx.send_traceroute_reply.assert_awaited_once_with(private)


@pytest.mark.asyncio
@pytest.mark.parametrize("role,active,name,allowed", [
    ("main", True, "private", True),
    ("main", True, "remote", False),
    ("main", False, "private", False),
    ("receive_only", True, "private", False),
    ("receive_only", True, "remote", False),
    (None, True, "private", False),
])
async def test_private_traceroute_requires_channel_and_capture_eligibility(
    crypto, role, active, name, allowed
):
    wire = frame(crypto, Data(portnum=70, want_response=True), name=name, dest=LOCAL)
    packet = MeshtasticDecoder(crypto).decode(wire)
    assert packet.decrypted and packet.channel_unverified == (name == "remote")
    packet.capture_source = "concentrator"
    if role is not None:
        packet.receive_origin = ReceiveOrigin("rx", role, "test", ReceiveEpoch(active=active))
    assert should_handle_inbound(packet, f"{LOCAL:08x}") is allowed
    tx = AsyncMock()
    tx.send_traceroute_reply.return_value = Mock(success=True)
    await MeshtasticInboundHandler(tx, LOCAL).handle(packet)
    if allowed:
        tx.send_traceroute_reply.assert_awaited_once_with(packet)
    else:
        assert not tx.mock_calls


def test_zero_hash_cannot_be_mistaken_for_primary_channel(crypto):
    crypto.add_channel_key("aa", PSK)
    wire = frame(crypto, Data(portnum=1, payload=b"ok", bitfield=1), name="aa")
    assert wire[13] == 0
    packet = MeshtasticDecoder(crypto).decode(wire)
    assert packet.decrypted and packet.channel_unverified
    assert packet.ok_to_mqtt is None
    pub = MqttPublisher(MqttConfig(enabled=True, publish_json=True), "test", own_node_id=SOURCE)
    assert not pub._passes_safety_gates(packet)


def test_unknown_application_keeps_raw_payload_without_consent(crypto):
    wire = frame(crypto, Data(portnum=256, payload=b"future", bitfield=1))
    packet = MeshtasticDecoder(crypto).decode(wire)
    assert packet.decrypted and packet.packet_type == PacketType.UNKNOWN
    assert packet.raw_app_payload == b"future"
    assert packet.channel_unverified and packet.ok_to_mqtt is None
