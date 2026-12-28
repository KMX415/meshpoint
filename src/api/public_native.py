"""Eligibility for original native Meshtastic frames.

Capture origin is process-local. Shared-key CTR cannot establish the
transmitter's identity or intended channel name.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from src.decode.crypto_service import MESHTASTIC_DEFAULT_PSK, CryptoService
from src.decode.meshtastic_decoder import BROADCAST_ADDR, MeshtasticDecoder
from src.models.packet import Packet, PacketType, Protocol
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin

_PUBLIC_SLOT = ("LongFast", MESHTASTIC_DEFAULT_PSK)
_PUBLIC_HASH = CryptoService.compute_channel_hash(*_PUBLIC_SLOT)


@dataclass(frozen=True, repr=False)
class NativeCandidate:
    """Volatile only. Keep no decoded packet, slot names or channel keys."""

    raw: bytes
    origin: ReceiveOrigin
    revision: bytes
    rssi: float | None = None
    snr: float | None = None

    def readings(self) -> dict[str, float]:
        """Only bounded, numeric last-hop measurements for this frame."""
        result = {}
        if type(self.rssi) in (int, float) and -141 <= self.rssi <= 0:
            result["rssi"] = self.rssi
        if type(self.snr) in (int, float) and -40 <= self.snr <= 40:
            result["snr"] = self.snr
        return result


def _current(origin, radio):
    return (
        isinstance(origin, ReceiveOrigin)
        and origin.role == origin.network_id == "main"
        and isinstance(origin.epoch, ReceiveEpoch)
        and origin.epoch.active is True
        and radio.sync_word == 0x2B
        and origin.main_radio
        == (
            round(radio.frequency_mhz * 1_000_000),
            radio.bandwidth_khz,
            radio.spreading_factor,
            radio.sync_word,
        )
    )


def _policy(crypto):
    """Bind the complete ordered RX table, including unavailable slots."""
    revision = sha256()
    public = None
    for index, (name, key) in enumerate(crypto.meshtastic_rx_slots()):
        revision.update(sha256(name.encode()).digest())
        revision.update(sha256(key).digest() if key is not None else bytes(32))
        if key is None:
            continue
        if (name, key) == _PUBLIC_SLOT and public is None:
            public = index
        elif (
            key == MESHTASTIC_DEFAULT_PSK
            or CryptoService.compute_channel_hash(name, key) == _PUBLIC_HASH
        ):
            return None
    if public is not None:
        return public, revision.digest()
    return None


def _allowed_payload(data, header):
    from meshtastic.protobuf import mesh_pb2

    if (
        not data.payload
        or data.source not in (0, header["source_id"])
        or data.dest not in (0, header["dest_id"])
    ):
        return False
    if data.portnum == 1:
        return all(ord(c) >= 32 or c in "\t\r\n" for c in data.payload.decode("utf-8"))
    if header["dest_id"] != BROADCAST_ADDR:
        return False
    if data.portnum == 3:
        position = mesh_pb2.Position.FromString(data.payload)
        fields = {field.name for field, _ in position.ListFields()}
        return (
            {"latitude_i", "longitude_i"} <= fields
            and abs(position.latitude_i) <= 900_000_000
            and abs(position.longitude_i) <= 1_800_000_000
        )
    if data.portnum == 4:
        user = mesh_pb2.User.FromString(data.payload)
        return bool(user.long_name or user.short_name)
    return False


def _check(raw, crypto, packet=None):
    """Run the RC's strict, all-key selection again on the exact wire bytes."""
    if (
        type(raw) is not bytes
        or not 18 <= len(raw) <= 256
        or raw[13] != _PUBLIC_HASH
        or raw[12] & 0x10
    ):
        return None
    header = MeshtasticDecoder._parse_header(raw[:16])
    if (
        not header
        or not header["dest_id"]
        or header["source_id"] in (0, BROADCAST_ADDR)
    ):
        return None
    policy = _policy(crypto)
    if policy is None:
        return None
    index, revision = policy
    match = MeshtasticDecoder(crypto)._select_channel(header, raw[16:])
    if not match or match[0] != index or match[1] is not False:
        return None
    _, _, (_, kind, payload, _), plaintext = match
    if packet is not None and (
        type(packet.matched_channel_index) is not int
        or packet.matched_channel_index != index
        or packet.packet_type is not kind
        or packet.raw_app_payload != payload
        or packet.source_id != f"{header['source_id']:08x}"
        or packet.destination_id != f"{header['dest_id']:08x}"
        or packet.packet_id != f"{header['packet_id']:08x}"
        or packet.hop_limit != header["hop_limit"]
        or packet.hop_start != header["hop_start"]
        or packet.want_ack != header["want_ack"]
        or packet.relay_node != header["relay_node"]
    ):
        return None

    from meshtastic.protobuf import mesh_pb2

    data = mesh_pb2.Data.FromString(plaintext)
    if _allowed_payload(data, header):
        return sha256(revision + raw).digest()
    return None


def prepare(packet: Packet, crypto: CryptoService, radio) -> NativeCandidate | None:
    """Filter at enqueue. Local display, enrichment and MQTT stay independent."""
    try:
        if (
            packet.protocol is not Protocol.MESHTASTIC
            or packet.capture_source != "concentrator"
            or packet.decrypted is not True
            or packet.channel_unverified is not False
            or packet.via_mqtt is not False
            or packet.remote_channel_name is not None
            or packet.channel_hash != _PUBLIC_HASH
            or packet.packet_type
            not in (PacketType.TEXT, PacketType.POSITION, PacketType.NODEINFO)
            or not _current(packet.receive_origin, radio)
        ):
            return None
        signal = packet.signal
        if (
            round(signal.frequency_mhz * 1_000_000),
            signal.bandwidth_khz,
            signal.spreading_factor,
        ) != packet.receive_origin.main_radio[:3]:
            return None
        raw = packet.raw_radio_packet
        revision = _check(raw, crypto, packet)
        if revision is not None:
            # Snapshot this capture before queueing. Never look up a later
            # observation by node ID or retain the mutable SignalMetrics.
            return NativeCandidate(
                raw, packet.receive_origin, revision, signal.rssi, signal.snr
            )
    except Exception:
        # Malformed input or unavailable decoder. Never log payloads or keys.
        return None
    return None


def validated_frame(
    candidate: NativeCandidate, crypto: CryptoService, radio
) -> bytes | None:
    """Recheck immediately before sending under the upstream send lock."""
    try:
        if isinstance(candidate, NativeCandidate) and _current(candidate.origin, radio):
            revision = _check(candidate.raw, crypto)
            if revision is not None and revision == candidate.revision:
                return candidate.raw
    except Exception:
        return None
    return None
