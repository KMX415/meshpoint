"""Synthetic native radio traffic only. No HAL, services or application startup."""

import base64
import struct
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest
from meshtastic.protobuf import mesh_pb2 as mesh

from src.api.public_native import prepare, validated_frame
from src.capture.concentrator_source import ConcentratorCaptureSource
from src.config import RadioConfig
from src.decode.crypto_service import CryptoService, MESHTASTIC_DEFAULT_PSK
from src.decode.meshtastic_decoder import BROADCAST_ADDR, MeshtasticDecoder
from src.hal.sx1302_wrapper import BW_250KHZ, ConcentratorPacket
from src.models.packet import PacketType, Protocol
from src.models.signal import SignalMetrics
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin

RADIO = RadioConfig(frequency_mhz=906.875)
MAIN = (906875000, 250, 11, 0x2B)
SOURCE = 0x11223344
OTHER = SOURCE + 1
PRIVATE = bytes(range(16))
PRIVATE_B64 = base64.b64encode(PRIVATE).decode()
POS = mesh.Position(latitude_i=423500000, longitude_i=-710600000).SerializeToString()
USER = mesh.User(long_name="Example").SerializeToString()


def wire(
    port=1,
    body=b"public",
    *,
    dest=BROADCAST_ADDR,
    key=MESHTASTIC_DEFAULT_PSK,
    channel=8,
    flags=0x63,
    **fields,
):
    data = mesh.Data(portnum=port, payload=body, **fields).SerializeToString()
    header = struct.pack("<III4B", dest, SOURCE, 77, flags, channel, 0, 0)
    return header + CryptoService().encrypt_meshtastic(data, 77, SOURCE, key)


def native(crypto, raw):
    p = MeshtasticDecoder(crypto).decode(raw, SignalMetrics(906.875, 11, 250))
    p.capture_source = "concentrator"
    p.receive_origin = ReceiveOrigin("main", "main", "test", ReceiveEpoch(), MAIN)
    return p


@pytest.mark.parametrize(
    "raw",
    [
        wire(),
        wire(dest=OTHER),
        wire(3, POS),
        wire(4, USER),
    ],
)
@pytest.mark.parametrize("secondary", [False, True])
def test_public_slot_and_original_bytes(raw, secondary):
    crypto = CryptoService("" if secondary else "AQ==")
    crypto.add_channel_key("broken", "abc")
    crypto.add_channel_key("private", PRIVATE_B64)
    if secondary:
        crypto.add_channel_key("LongFast", "AQ==")
    crypto.add_meshcore_channel_key("other", PRIVATE.hex())
    p = native(crypto, raw)
    assert p.matched_channel_index == (3 if secondary else 0)
    p.decoded_payload = {"text": "local enrichment"}
    candidate = prepare(p, crypto, RADIO)
    assert candidate and validated_frame(candidate, crypto, RADIO) == raw
    p.raw_radio_packet = wire(key=PRIVATE)
    assert validated_frame(candidate, crypto, RADIO) == raw
    assert prepare(p, crypto, RADIO) is None


@pytest.mark.parametrize(
    "raw",
    [
        wire(key=PRIVATE),
        wire(
            key=PRIVATE, channel=CryptoService.compute_channel_hash("private", PRIVATE)
        ),
        wire(key=PRIVATE, dest=OTHER),
        wire(3, POS, key=PRIVATE),
        wire(4, USER, key=PRIVATE),
        wire(3, POS, dest=OTHER),
        wire(4, USER, dest=OTHER),
        wire(channel=9),
        wire(channel=0, dest=OTHER),
        wire(dest=0),
        wire(flags=0x73),
        wire(6),
        wire(1, b"bad\0"),
        wire(1, b"\xff"),
        wire(source=OTHER),
        wire(1, b"x" * 250),
        wire(3, mesh.Position(latitude_i=1).SerializeToString()),
        wire(3, mesh.Position(latitude_i=911000000, longitude_i=1).SerializeToString()),
        wire(4, mesh.User(id="!11223344").SerializeToString()),
    ],
)
def test_excluded_wire(raw):
    crypto = CryptoService()
    crypto.add_channel_key("private", PRIVATE_B64)
    assert prepare(native(crypto, raw), crypto, RADIO) is None


@pytest.mark.parametrize(
    "change",
    [
        dict(capture_source="unknown"),
        dict(capture_source="serial"),
        dict(capture_source="meshtasticd"),
        dict(protocol=Protocol.MESHCORE),
        dict(channel_unverified=True),
        dict(via_mqtt=True),
        dict(decrypted=False),
        dict(matched_channel_index=False),
        dict(matched_channel_index=-1),
        dict(matched_channel_index=None),
        dict(remote_channel_name="LongFast"),
        dict(packet_type=PacketType.POSITION),
        dict(raw_radio_packet=None),
        dict(raw_radio_packet=wire(flags=0x73)),
        dict(raw_radio_packet=wire(flags=7)),
        dict(raw_app_payload=b"substitution"),
        dict(source_id="00000000"),
        dict(receive_origin=None),
        dict(signal=None),
        dict(signal=SignalMetrics(906.875, 11, 125)),
    ],
)
def test_reject_mismatched_packet(change):
    crypto = CryptoService()
    p = native(crypto, wire())
    assert prepare(replace(p, **change), crypto, RADIO) is None


def test_origin_and_radio_must_remain_current():
    crypto = CryptoService()
    p = native(crypto, wire())
    candidate = prepare(p, crypto, RADIO)
    assert candidate
    for change in [
        dict(role="receive_only"),
        dict(network_id="other"),
        dict(main_radio=None),
    ]:
        origin = replace(p.receive_origin, **change)
        assert prepare(replace(p, receive_origin=origin), crypto, RADIO) is None
    for change in [
        dict(frequency_mhz=907),
        dict(spreading_factor=8),
        dict(bandwidth_khz=125),
        dict(sync_word=0x12),
    ]:
        radio = replace(RADIO, **change)
        assert validated_frame(candidate, crypto, radio) is None
    p.receive_origin.epoch.active = False
    assert prepare(p, crypto, RADIO) is None
    assert validated_frame(candidate, crypto, RADIO) is None


def test_changed_slots_aliases_and_ambiguous_keys():
    crypto = CryptoService()
    p = native(crypto, wire())
    candidate = prepare(p, crypto, RADIO)
    assert candidate
    crypto.add_channel_key("private", PRIVATE_B64)
    assert validated_frame(candidate, crypto, RADIO) is None
    candidate = prepare(p, crypto, RADIO)
    assert candidate
    other = mesh.Data(portnum=1, payload=b"public").SerializeToString()
    with patch.object(crypto, "decrypt_meshtastic", return_value=other):
        assert prepare(p, crypto, RADIO) is None
        assert validated_frame(candidate, crypto, RADIO) is None
    for name, key in (
        ("alias", "AQ=="),
        ("LongFast", "AQ=="),
        ("LongFast", base64.b64encode(MESHTASTIC_DEFAULT_PSK[::-1]).decode()),
    ):
        crypto.clear_channel_keys()
        crypto.add_channel_key(name, key)
        assert prepare(p, crypto, RADIO) is None
    crypto.clear_channel_keys()
    crypto.primary_channel_name = "tsaFgnoL"  # same XOR hash
    assert not native(crypto, wire()).channel_unverified
    assert prepare(p, crypto, RADIO) is None


@pytest.mark.asyncio
async def test_restart_between_yields_never_relabels_old_hal_batch():
    source = ConcentratorCaptureSource(radio_config=RADIO, poll_interval_ms=0)
    packet = ConcentratorPacket(
        wire(), 906875000, -90, 3, 11, BW_250KHZ, 1, True, 42, 8
    )
    source._wrapper = Mock()
    source._wrapper.receive.side_effect = [
        [packet, replace(packet, payload=b"stale")],
        [replace(packet, payload=b"fresh"), replace(packet, bandwidth=255)],
    ]
    await source.start()
    stream = source.packets()
    try:
        first = await anext(stream)
        assert first.receive_origin.main_radio == MAIN
        await source.stop()
        await source.start()
        current = await anext(stream)
        assert current.payload == b"fresh"
        assert not first.receive_origin.epoch.active
        assert current.receive_origin.epoch.active
        assert (await anext(stream)).receive_origin.main_radio is None
    finally:
        await stream.aclose()
        await source.stop()


def test_pending_frame_cannot_be_substituted():
    crypto = CryptoService()
    p = native(crypto, wire())
    candidate = prepare(p, crypto, RADIO)
    assert candidate
    for other in (wire(3, POS), wire(1, b"different"), wire(key=PRIVATE)):
        assert validated_frame(replace(candidate, raw=other), crypto, RADIO) is None


def test_pki_direct_stays_local_even_after_successful_decryption():
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from src.decode.pki_crypto import encrypt_pki_payload

    crypto = CryptoService()
    sender, receiver = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    crypto.set_keypair(
        receiver.private_bytes_raw(), receiver.public_key().public_bytes_raw()
    )
    crypto.register_public_key(SOURCE, sender.public_key().public_bytes_raw())
    body = encrypt_pki_payload(
        mesh.Data(portnum=1, payload=b"local").SerializeToString(),
        private_key=sender.private_bytes_raw(),
        remote_public_key=receiver.public_key().public_bytes_raw(),
        from_node_id=SOURCE,
        packet_id=77,
    )
    raw = struct.pack("<III4B", OTHER, SOURCE, 77, 0x63, 0, 0, 0) + body
    decoder = MeshtasticDecoder(crypto)
    decoder.configure_identity(OTHER)
    p = decoder.decode(raw, SignalMetrics(906.875, 11, 250))
    p.capture_source = "concentrator"
    p.receive_origin = ReceiveOrigin("main", "main", "test", ReceiveEpoch(), MAIN)
    assert p.decrypted and p.raw_app_payload == b"local"
    assert prepare(p, crypto, RADIO) is None
