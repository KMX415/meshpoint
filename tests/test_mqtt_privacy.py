"""MQTT egress policy: broadcasts only, and privacy across every packet format."""
import base64
from copy import deepcopy
from dataclasses import replace
import json
import socket
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from meshtastic.protobuf.mesh_pb2 import Data, Position
from meshtastic.protobuf.mqtt_pb2 import ServiceEnvelope

from src.capture.meshtastic_packet_adapter import packet_dict_to_raw_capture
from src.capture.serial_source import SerialCaptureSource
from src.config import MqttConfig
from src.decode.crypto_service import MESHTASTIC_DEFAULT_PSK, CryptoService
from src.decode.packet_router import PacketRouter
from src.models.packet import Packet, PacketType, Protocol
from src.relay import mqtt_publisher as module
from src.relay.mqtt_privacy import prepare_packet
from src.relay.mqtt_publisher import HomeAssistantDiscovery, MqttPublisher
from src.transmit.meshtastic_builder import MeshtasticPacketBuilder


@pytest.fixture(autouse=True)
def forbid_connections(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("MQTT privacy tests must not connect to a network")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    if module.paho_mqtt is None:
        monkeypatch.setattr(module, "paho_mqtt", SimpleNamespace(MQTT_ERR_SUCCESS=0))


def packet(**changes):
    return replace(Packet(packet_id="12345678", source_id="11223344",
                          destination_id="ffffffff", protocol=Protocol.MESHTASTIC,
                          packet_type=PacketType.TEXT, decrypted=True, ok_to_mqtt=True,
                          decoded_payload={"text": "synthetic broadcast"}), **changes)


def publisher(**settings):
    config = MqttConfig(enabled=True, broker="invalid.invalid", publish_json=True,
                        homeassistant_discovery=True)
    for key, value in settings.items():
        setattr(config, key, value)
    pub = MqttPublisher(config, "offline-fixture")
    client = Mock()
    client.publish.return_value = SimpleNamespace(rc=0)
    pub._client, pub._connected = client, True
    pub._ha_discovery = HomeAssistantDiscovery(client, pub.gateway_id)
    return pub, client, config


@pytest.mark.parametrize("protocol,destination", [
    (Protocol.MESHTASTIC, "55667788"), (Protocol.MESHTASTIC, "ffff"),
    (Protocol.MESHTASTIC, "broadcast"), (Protocol.MESHTASTIC, None),
    (Protocol.MESHTASTIC, ""), (Protocol.MESHTASTIC, "unknown"),
    (Protocol.MESHTASTIC, " ffffffff"), (Protocol.MESHTASTIC, 0xffffffff),
    (Protocol.MESHCORE, "self"), (Protocol.MESHCORE, "unknown"),
    (Protocol.MESHCORE, "1234"), (Protocol.MESHCORE, "ffffffff"),
    (Protocol.UNKNOWN, "ffffffff"),
])
def test_only_explicit_protocol_broadcasts_can_reach_any_sink(protocol, destination):
    pub, client, _ = publisher(publish_channels=["LongFast", "MeshCore", "private"])
    assert not pub.publish(packet(protocol=protocol, destination_id=destination))
    client.publish.assert_not_called()


@pytest.mark.parametrize("protocol,destination", [
    (Protocol.MESHTASTIC, "ffffffff"), (Protocol.MESHTASTIC, "FFFFFFFF"),
    (Protocol.MESHCORE, "ffff"), (Protocol.MESHCORE, "broadcast"),
])
def test_allowlisted_broadcasts_keep_working(protocol, destination):
    pub, client, _ = publisher()
    assert pub.publish(packet(protocol=protocol, destination_id=destination))
    assert client.publish.called


def test_channel_and_enabled_gates_remain_required():
    pub, client, config = publisher()
    unknown = next(n for n in range(1, 256) if pub._channel_resolver.resolve(n, Protocol.MESHTASTIC).startswith("ch"))
    assert not pub.publish(packet(channel_hash=unknown))
    config.enabled = False
    assert not pub.publish(packet())
    client.publish.assert_not_called()


def test_allowlisting_legacy_dm_channel_does_not_grant_dm_permission():
    pub, client, _ = publisher()
    channel = next(n for n in range(1, 256) if pub._channel_resolver.resolve(n, Protocol.MESHTASTIC) == "LongFast")
    assert pub.publish(packet(channel_hash=channel))
    client.reset_mock()
    assert not pub.publish(packet(channel_hash=channel, destination_id="55667788"))
    client.publish.assert_not_called()


def test_undecrypted_broadcast_stays_blocked():
    pub, client, _ = publisher()
    assert not pub.publish(packet(decrypted=False, encrypted_payload=b"synthetic ciphertext"))
    assert not pub.publish(packet(packet_type=PacketType.ENCRYPTED))
    client.publish.assert_not_called()


def test_privacy_blocks_are_observable_without_message_details(caplog, monkeypatch):
    monkeypatch.setattr(module.time, "monotonic", lambda: 100)
    pub, _, _ = publisher()
    with caplog.at_level("INFO", logger=module.__name__):
        for _ in range(2):
            pub.publish(packet(destination_id="55667788", decoded_payload={"text": "private canary"}))
        assert len(caplog.records) == 1
        monkeypatch.setattr(module.time, "monotonic", lambda: 161)
        pub.publish(packet(destination_id="55667788"))
    assert len(caplog.records) == 2
    assert pub.get_runtime_status()["blocked_destination_count"] == 3
    assert "55667788" not in caplog.text and "private canary" not in caplog.text


def test_real_pki_decode_keeps_dm_local():
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from src.decode.crypto_service import CryptoService
    from src.decode.meshtastic_decoder import MeshtasticDecoder
    from src.decode.pki_crypto import encrypt_pki_payload

    sender, receiver = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    source, destination, packet_id = 0x11223344, 0x55667788, 0x12345678
    crypto = CryptoService(default_key_b64="")
    crypto.set_keypair(receiver.private_bytes_raw(), receiver.public_key().public_bytes_raw())
    crypto.register_public_key(source, sender.public_key().public_bytes_raw())
    inner = Data(portnum=1, payload=b"synthetic private message").SerializeToString()
    ciphertext = encrypt_pki_payload(inner, private_key=sender.private_bytes_raw(),
                                    remote_public_key=receiver.public_key().public_bytes_raw(),
                                    from_node_id=source, packet_id=packet_id)
    decoder = MeshtasticDecoder(crypto)
    decoder.configure_identity(destination)
    decoded = decoder.decode(struct.pack("<IIIBBBB", destination, source, packet_id, 0x63, 0, 0, 0) + ciphertext)
    assert decoded.decrypted and decoded.packet_type == PacketType.TEXT
    assert decoded.channel_hash == 0 and decoded.encrypted_payload is None
    pub, client, _ = publisher()
    assert not pub.publish(decoded)
    client.publish.assert_not_called()
    assert decoded.decoded_payload["text"] == "synthetic private message"


def test_meshcore_contact_adapter_cannot_publish_dm():
    from src.decode.meshcore_event_adapter import _build_contact_message
    dm = _build_contact_message({"text": "synthetic DM", "pubkey_prefix": "aabbccdd"}, None)
    pub, client, _ = publisher()
    assert not pub.publish(dm)
    client.publish.assert_not_called()


@pytest.mark.parametrize("precision", ["exact", "approximate", "none"])
@pytest.mark.parametrize("protocol", [Protocol.MESHTASTIC, Protocol.MESHCORE])
def test_location_policy_covers_all_outputs_and_retained_state(precision, protocol):
    data = {"latitude": 12.3456789, "longitude": 23.4567891, "altitude": 123, "precision_bits": 32}
    original = packet(protocol=protocol, destination_id="ffffffff" if protocol == Protocol.MESHTASTIC else "broadcast",
                      packet_type=PacketType.POSITION, decoded_payload=data,
                      raw_app_payload=b"original data", raw_radio_packet=b"original frame")
    before = deepcopy(original)
    pub, client, _ = publisher(location_precision=precision)
    pub.publish(original)
    assert original == before
    assert original.decoded_payload is data
    calls = {c.args[0]: (c.args[1], c.kwargs) for c in client.publish.call_args_list}
    state, options = next(v for k, v in calls.items() if k.endswith("/position"))
    assert options["retain"] is True
    if precision == "none":
        assert state == b""
        assert not any("/2/e/" in k for k in calls)
    else:
        expected = 12.3456789 if precision == "exact" else 12.35
        assert json.loads(state)["latitude"] == expected
        if protocol == Protocol.MESHTASTIC:
            blob = next(v[0] for k, v in calls.items() if "/2/e/" in k)
            decoded = Position.FromString(ServiceEnvelope.FromString(blob).packet.decoded.payload)
            assert decoded.latitude_i == round(expected * 1e7)
    for topic, (body, _) in calls.items():
        if "/2/json/" in topic or "/2/c/" in topic:
            payload = json.loads(body).get("payload", {})
            if precision == "none":
                assert not {"latitude", "longitude", "altitude", "precision_bits"} & payload.keys()
            else:
                assert payload["latitude"] == expected


def meshcore_advert(*, coords=(12.345678, -23.456789), matches=1, truncated=False,
                    key="ab" * 32):
    """Pair the companion's key-only event with its synthetic RX log."""
    from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
    from src.decode.meshcore_event_adapter import adapt_event

    source = MeshcoreUsbCaptureSource()
    frame = b"\x11\x00" + bytes.fromhex(key) + bytes(4 + 64)
    log = {"adv_key": key, "rssi": -70, "snr": 8}
    if coords is None:
        frame += b"\x01"
    else:
        lat, lon = coords
        frame += b"\x11" + struct.pack("<ii", round(lat * 1e6), round(lon * 1e6))
        if truncated:
            # A short read can look like a valid zero longitude in the SDK.
            frame, lon = frame[:-4], 0
        log.update(adv_lat=lat, adv_lon=lon)
    log["payload"] = frame.hex()
    for _ in range(matches):
        assert source._wrap_event(SimpleNamespace(type="rx_log_data", payload=log)) is None
    raw = source._wrap_event(SimpleNamespace(type="advertisement", payload={"public_key": key}))
    return adapt_event(raw.payload, raw.signal)


@pytest.mark.parametrize("precision,expected", [
    ("exact", (12.345678, -23.456789)), ("approximate", (12.35, -23.46)), ("none", None),
])
def test_meshcore_advert_privacy_and_retained_tracker(precision, expected):
    original = meshcore_advert()
    before = deepcopy(original)
    pub, client, _ = publisher(location_precision=precision, publish_json=False)
    assert pub.publish(original)
    assert original == before
    assert original.packet_type == PacketType.NODEINFO
    assert "meshcore_advert_position" not in original.to_dict()
    calls = {c.args[0]: (c.args[1], c.kwargs) for c in client.publish.call_args_list}
    stream = json.loads(next(v[0] for k, v in calls.items() if "/2/c/" in k))
    assert stream["type"] == "nodeinfo"
    payload = stream["payload"]
    advert = payload["advertisement"]
    assert advert["public_key"] == "ab" * 32
    if precision != "exact":
        assert "12.345678" not in json.dumps(stream)
        assert "-23.456789" not in json.dumps(stream)
    topic = f"meshpoint/{original.source_id}/position"
    discovery = f"homeassistant/device_tracker/meshpoint_{original.source_id}/config"
    state, options = calls[topic]
    assert options == {"qos": 1, "retain": True}
    if expected is None:
        assert state == b"" and discovery not in calls
        assert not {"latitude", "longitude"} & payload.keys()
        assert not {"adv_lat", "adv_lon"} & advert.keys()
    else:
        assert (payload["latitude"], payload["longitude"]) == expected
        assert (advert["adv_lat"], advert["adv_lon"]) == expected
        assert json.loads(calls[discovery][0])["json_attributes_topic"] == topic
        assert json.loads(calls[discovery][0])["device"]["manufacturer"] == "MeshCore"
        assert calls[discovery][1] == options
        assert json.loads(state) == {"latitude": expected[0], "longitude": expected[1]}


@pytest.mark.parametrize("precision", ["exact", "approximate", "none"])
@pytest.mark.parametrize("kind", ["new_contact", "advertisement"])
def test_meshcore_unmatched_events_never_drive_tracker_or_leak_raw_payload(kind, precision):
    from src.decode.meshcore_event_adapter import adapt_event

    data = {"public_key": "ab" * 32, "adv_lat": 12.345678, "adv_lon": -23.456789,
            "adv_name": "Fixture", "payload": "opaque-canary", "raw_hex": "raw-canary",
            "extra": [{"adv_lat": 12.345678, "adv_lon": -23.456789}]}
    if kind == "new_contact":
        data["rf_metadata_source"] = "raw_advertisement"
    original = adapt_event(json.dumps({"event_type": kind, "payload": data}).encode())
    pub, client, _ = publisher(location_precision=precision)
    assert pub.publish(original)
    call, = client.publish.call_args_list
    assert "/2/c/" in call.args[0]
    body = json.loads(call.args[1])
    assert body["payload"]["long_name"] == "Fixture"
    assert "canary" not in json.dumps(body)
    if precision != "exact":
        assert "12.345678" not in json.dumps(body)
        assert "-23.456789" not in json.dumps(body)
    assert original.decoded_payload["advertisement"] == data


@pytest.mark.parametrize("precision", ["none", "approximate", "invalid"])
def test_meshcore_standalone_formatter_also_filters_advert_coordinates(precision):
    from src.relay.mqtt_formatter import MeshCoreMqttFormatter

    formatter = MeshCoreMqttFormatter("msh", "US", "!12345678", precision)
    message = formatter.format(meshcore_advert())
    assert b"12.345678" not in message.payload and b"-23.456789" not in message.payload
    payload = json.loads(message.payload)["payload"]
    if precision == "approximate":
        assert payload["latitude"] == payload["advertisement"]["adv_lat"] == 12.35
    else:
        assert "latitude" not in payload and "adv_lat" not in payload["advertisement"]


@pytest.mark.parametrize("precision", ["exact", "none"])
def test_meshcore_unidentified_advert_cannot_create_or_clear_ha_topic(precision):
    from src.decode.meshcore_event_adapter import adapt_event

    event = {"event_type": "advertisement", "advert_position": True, "payload": {
        "public_key": "unknown", "rf_metadata_source": "raw_advertisement",
        "adv_lat": 12.3, "adv_lon": 45.6,
    }}
    pub, client, _ = publisher(location_precision=precision)
    assert pub.publish(adapt_event(json.dumps(event).encode()))
    call, = client.publish.call_args_list
    assert "/2/c/" in call.args[0]


def test_meshcore_tracker_updates_and_withdraws_only_on_eligible_fixes():
    pub, client, config = publisher(location_precision="exact")
    for coords in [(0, 10), (-20, 0)]:
        assert pub.publish(meshcore_advert(coords=coords))
    calls = client.publish.call_args_list
    assert sum(c.args[0].startswith("homeassistant/") for c in calls) == 1
    states = [json.loads(c.args[1]) for c in calls if c.args[0].endswith("/position")]
    assert states == [{"latitude": 0, "longitude": 10}, {"latitude": -20, "longitude": 0}]
    config.location_precision = "none"
    for event in (meshcore_advert(matches=0), meshcore_advert(matches=2),
                  meshcore_advert(coords=None), meshcore_advert(truncated=True)):
        client.reset_mock()
        assert pub.publish(event)
        assert all("/2/c/" in c.args[0] for c in client.publish.call_args_list)
    client.reset_mock()
    client.publish.side_effect = [SimpleNamespace(rc=4), SimpleNamespace(rc=0)]
    assert not pub.publish(meshcore_advert())
    client.publish.assert_called_with("meshpoint/abababababab/position", b"", qos=1, retain=True)


def test_meshcore_expired_log_cannot_supply_a_tracker_or_stream_position(monkeypatch):
    from src.capture import meshcore_usb_source

    clock = iter((100, 103))
    monkeypatch.setattr(meshcore_usb_source, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    original = meshcore_advert()
    pub, client, _ = publisher(location_precision="exact")
    assert pub.publish(original)
    stream, = client.publish.call_args_list
    payload = json.loads(stream.args[1])["payload"]
    assert "latitude" not in payload and "adv_lat" not in payload["advertisement"]


@pytest.mark.parametrize("coords", [(0, 0), (91, 10), (10, 181)])
def test_meshcore_explicit_unset_or_invalid_fix_clears_retained_state(coords):
    pub, client, _ = publisher(location_precision="exact")
    assert pub.publish(meshcore_advert(coords=coords))
    stream, clear = client.publish.call_args_list
    payload = json.loads(stream.args[1])["payload"]
    assert "latitude" not in payload and "adv_lat" not in payload["advertisement"]
    assert clear.args == ("meshpoint/abababababab/position", b"")
    assert clear.kwargs == {"qos": 1, "retain": True}


def test_meshcore_tracker_respects_channel_and_discovery_on_reconnect():
    advert = meshcore_advert()
    blocked, blocked_client, _ = publisher(publish_channels=["LongFast"])
    assert not blocked.publish(advert)
    blocked_client.publish.assert_not_called()
    pub, client, config = publisher()
    for enabled in (True, False, True):
        config.homeassistant_discovery = enabled
        if not enabled:
            client.reset_mock()
            assert pub.publish(advert)
            assert all("/2/c/" in c.args[0] for c in client.publish.call_args_list)
        pub._on_connect(client, None, None, 0)
        client.reset_mock()
        assert pub.publish(advert)
        topics = [call.args[0] for call in client.publish.call_args_list]
        assert any(t.startswith("homeassistant/") for t in topics) is enabled
        assert any(t.endswith("/position") for t in topics) is enabled


def test_hidden_position_clears_retained_state_without_json_mirror():
    pub, client, _ = publisher(location_precision="none", publish_json=False)
    pub.publish(packet(packet_type=PacketType.POSITION, decoded_payload={"latitude": 1.2, "longitude": 3.4}))
    client.publish.assert_called_once_with("meshpoint/11223344/position", b"", qos=1, retain=True)


@pytest.mark.parametrize("data", [{"longitude": 1.12345}, {"latitude": None, "longitude": 1.12345},
                                  {"latitude": float("nan"), "longitude": 1},
                                  {"latitude": True, "longitude": 1},
                                  {"latitude": 91, "longitude": 1},
                                  {"latitude": "1.2", "longitude": 3}])
@pytest.mark.parametrize("precision", ["exact", "approximate", "none"])
def test_partial_or_invalid_coordinates_fail_closed(data, precision):
    sanitized = prepare_packet(packet(decoded_payload=data), precision)
    assert "latitude" not in sanitized.decoded_payload
    assert "longitude" not in sanitized.decoded_payload


def test_nested_location_and_raw_packet_copies_are_sanitized():
    data = {"temperature": 21, "positions": [{"latitude": 1.234567, "longitude": 2.345678,
             "latitude_i": 12345670, "longitude_i": 23456780, "altitude": 200}]}
    original = packet(decoded_payload=data, raw_app_payload=b"raw", raw_radio_packet=b"frame")
    hidden = prepare_packet(original, "none")
    assert hidden.decoded_payload == {"temperature": 21, "positions": [{}]}
    approximate = prepare_packet(original, "approximate")
    assert approximate.decoded_payload["positions"] == [{"latitude": 1.23, "longitude": 2.35}]
    assert hidden.raw_app_payload is None and hidden.raw_radio_packet is None
    assert original.raw_app_payload == b"raw" and data["positions"][0]["altitude"] == 200


def test_precision_changes_are_used_by_every_output_without_formatter_recreation():
    pub, client, config = publisher(location_precision="exact")
    position = packet(packet_type=PacketType.POSITION, decoded_payload={"latitude": 12.3456789, "longitude": 23.4567891})
    for precision in ("approximate", "none", "exact"):
        config.location_precision = precision
        client.reset_mock()
        pub.publish(position)
        body = next(c.args[1] for c in client.publish.call_args_list if "/2/json/" in c.args[0])
        payload = json.loads(body).get("payload", {})
        assert payload.get("latitude") == {"approximate": 12.35, "none": None, "exact": 12.3456789}[precision]


def receive_position(path, bitfield):
    crypto = CryptoService()
    router = PacketRouter(crypto)
    source = 0x11223344
    destination = 0xFFFFFFFF
    payload = Position(latitude_i=123456789, longitude_i=234567890).SerializeToString()
    if path == "rf":
        data = Data(portnum=3, payload=payload)
        if bitfield is not None:
            data.bitfield = bitfield
        header = struct.pack("<III4B", destination, source, 123, 99, 8, 0, 0)
        encrypted = crypto.encrypt_meshtastic(data.SerializeToString(), 123, source, MESHTASTIC_DEFAULT_PSK)
        return router.decode(header + encrypted, protocol_hint=Protocol.MESHTASTIC)

    decoded = {"portnum": 3, "payload": payload}
    if bitfield is not None:
        decoded["bitfield"] = bitfield
    incoming = {"from": source, "to": destination, "id": 123, "channel": 0, "decoded": decoded}
    if path == "api":
        capture = packet_dict_to_raw_capture(incoming, "meshtasticd")
        return router.decode_meshtastic_api(capture.meshtastic_api_packet, signal=capture.signal)

    serial = SerialCaptureSource()
    serial._radio_info["channel_table"][0] = "LongFast"
    decoded["payload"] = base64.b64encode(payload).decode("ascii")
    capture = serial._packet_to_raw_capture(incoming)
    return router.decode(capture.payload, signal=capture.signal, protocol_hint=capture.protocol_hint,
                         pre_decoded=capture.pre_decoded)


@pytest.mark.parametrize("path", ["rf", "usb", "api"])
@pytest.mark.parametrize("broker", ["invalid.invalid", "192.168.1.10"])
@pytest.mark.parametrize("bitfield,consent", [(None, None), (0, False), (2, False), (1, True), (3, True)])
def test_receiver_consent_controls_every_mqtt_output(path, broker, bitfield, consent):
    received = receive_position(path, bitfield)
    assert received.ok_to_mqtt is consent
    pub, client, _ = publisher(broker=broker, location_precision="exact")
    assert pub.publish(received) is (consent is True)
    if not consent:
        client.publish.assert_not_called()
        assert pub.get_runtime_status()["blocked_opt_out_count"] == 1
        return

    calls = {call.args[0]: call.args[1] for call in client.publish.call_args_list}
    blob = next(body for topic, body in calls.items() if "/2/e/" in topic)
    assert ServiceEnvelope.FromString(blob).packet.decoded.bitfield == 1
    assert any("/2/json/" in topic for topic in calls)
    assert any(topic.startswith("homeassistant/") for topic in calls)


@pytest.mark.parametrize("path", ["api", "usb"])
@pytest.mark.parametrize("invalid", [-1, 1.5, True, "1", 0x100000001, {}, float("inf")])
def test_invalid_receiver_bitfield_cannot_grant_consent(path, invalid):
    received = receive_position(path, invalid)
    assert received.ok_to_mqtt is None
    pub, client, _ = publisher()
    assert not pub.publish(received)
    client.publish.assert_not_called()


# Adapted from valolen's AXON test_all_native_builders_emit_standard_bitfield
# https://github.com/valolen/meshpoint/blob/71ecee0569851a49223376052922c50ce881db7d/tests/test_ok_to_mqtt.py
@pytest.mark.parametrize("consent", [False, True])
@pytest.mark.parametrize("method,kwargs,port,want_response,request_id", [
    ("build_text_message", {"text": "hello", "dest": 0xFFFFFFFF}, 1, False, 0),
    ("build_nodeinfo", {"long_name": "Test", "short_name": "T"}, 4, False, 0),
    ("build_position", {"latitude": 40, "longitude": -74}, 3, False, 0),
    ("build_telemetry", {}, 67, False, 0),
    ("build_text_message", {"text": "hello", "dest": 0x87654321}, 1, False, 0),
    ("build_telemetry_reply", {"dest": 0x87654321, "request_id": 5}, 67, False, 5),
    ("build_routing_ack", {"dest": 0x87654321, "request_id": 5}, 5, False, 5),
    ("build_traceroute_request", {"dest": 0x87654321}, 70, True, 0),
    ("build_traceroute_reply", {"dest": 0x87654321, "route_nodes": [], "request_id": 5}, 70, False, 5),
    ("build_nodeinfo_exchange", {"dest": 0x87654321, "long_name": "Test", "short_name": "T"}, 4, True, 0),
])
def test_axon_consent_never_overrides_broadcast_gate(method, kwargs, port, want_response, request_id, consent):
    crypto = CryptoService()
    builder = MeshtasticPacketBuilder(crypto)
    src, pid = 0x12345678, 42
    frame = getattr(builder, method)(source_id=src, packet_id=pid, channel_key=MESHTASTIC_DEFAULT_PSK,
                                     channel_hash=8, **kwargs)
    assert frame is not None
    data = Data.FromString(crypto.decrypt_meshtastic(frame[16:], pid, src, key=MESHTASTIC_DEFAULT_PSK))
    assert (data.portnum, data.want_response, data.request_id) == (port, want_response, request_id)

    # Model AXON's outgoing Data bits on the wire without changing local TX defaults.
    data.bitfield = int(consent) | (int(want_response) << 1)
    wire = frame[:16] + crypto.encrypt_meshtastic(data.SerializeToString(), pid, src, MESHTASTIC_DEFAULT_PSK)
    received = PacketRouter(crypto).decode(wire, protocol_hint=Protocol.MESHTASTIC)
    assert received.decrypted and received.ok_to_mqtt is consent

    pub, client, _ = publisher(broker="192.168.1.10")
    broadcast = kwargs.get("dest", 0xFFFFFFFF) == 0xFFFFFFFF
    assert pub.publish(received) is (broadcast and consent)
    if not broadcast or not consent:
        client.publish.assert_not_called()
        counter = "blocked_opt_out_count" if broadcast else "blocked_destination_count"
        assert pub.get_runtime_status()[counter] == 1
        return

    blob, = [c.args[1] for c in client.publish.call_args_list if "/2/e/" in c.args[0]]
    outgoing = ServiceEnvelope.FromString(blob).packet.decoded
    assert outgoing.portnum == port
    assert outgoing.HasField("bitfield") and outgoing.bitfield == 1
