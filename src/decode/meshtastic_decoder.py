from __future__ import annotations

import logging
import struct
from datetime import datetime, timezone
from typing import Any, Optional

from src.decode.crypto_service import CryptoService
from src.decode.pki_crypto import PKC_OVERHEAD
from src.decode.portnum_handlers import (
    PORTNUM_PRIVATE_APP,
    PORTNUM_ROUTING, PORTNUM_TELEMETRY, PORTNUM_TEXT, PORTNUM_TRACEROUTE,
    dispatch_portnum,
)
from src.models.node import Node
from src.models.packet import Packet, PacketType, Protocol
from src.models.signal import SignalMetrics
from src.models.telemetry import Telemetry

logger = logging.getLogger(__name__)

MESHTASTIC_HEADER_SIZE = 16
BROADCAST_ADDR = 0xFFFFFFFF


class MeshtasticDecoder:
    """Decodes raw Meshtastic LoRa frames into structured Packet objects."""

    def __init__(self, crypto: CryptoService):
        self._crypto = crypto
        self._our_node_id: int | None = None

    def configure_identity(self, our_node_id: int | None) -> None:
        """Set this Meshpoint's Meshtastic node id for PKI DM detection."""
        self._our_node_id = our_node_id

    def decode(
        self,
        raw_bytes: bytes,
        signal: Optional[SignalMetrics] = None,
        pre_decoded: Optional[dict] = None,
    ) -> Optional[Packet]:
        if len(raw_bytes) < MESHTASTIC_HEADER_SIZE:
            logger.debug("Packet too short: %d bytes", len(raw_bytes))
            return None

        header = self._parse_header(raw_bytes[:MESHTASTIC_HEADER_SIZE])
        if header is None:
            return None

        encrypted_payload = raw_bytes[MESHTASTIC_HEADER_SIZE:]

        decoded_payload = None
        packet_type = PacketType.UNKNOWN
        decrypted = False
        raw_app_payload: Optional[bytes] = None
        request_id = 0
        remote_channel_name: Optional[str] = None
        ok_to_mqtt: Optional[bool] = None

        if pre_decoded is not None:
            # Stick already decrypted; ciphertext discarded by protobuf oneof.
            decoded_payload, packet_type = dispatch_portnum(
                pre_decoded.get("portnum", -1),
                pre_decoded.get("payload", b""),
            )
            raw_app_payload = pre_decoded.get("payload") or None
            request_id = pre_decoded.get("request_id", 0)
            remote_channel_name = pre_decoded.get("channel_name")
            ok_to_mqtt = ok_to_mqtt_from_bitfield(pre_decoded.get("bitfield"))
            if decoded_payload is not None:
                decrypted = True

        elif CryptoService.is_pki_packet(
            header["channel_hash"],
            header["dest_id"],
            self._our_node_id,
            len(encrypted_payload),
        ):
            sender_id = header["source_id"]
            sender_key = self._crypto.lookup_public_key(sender_id)
            if sender_key is None:
                logger.warning(
                    "PKI DM from %08x to %08x: no sender public_key "
                    "(wait for NodeInfo or restart after key exchange)",
                    sender_id,
                    header["dest_id"],
                )
            elif not self._crypto.has_pki():
                logger.warning(
                    "PKI DM from %08x: local keypair not loaded", sender_id
                )
            else:
                decrypted_bytes = self._crypto.decrypt_meshtastic_pki(
                    encrypted_payload,
                    header["packet_id"],
                    sender_id,
                    sender_key,
                )
                if decrypted_bytes is None:
                    refreshed_key = self._crypto.refresh_public_key_from_db(sender_id)
                    if refreshed_key is not None and refreshed_key != sender_key:
                        decrypted_bytes = self._crypto.decrypt_meshtastic_pki(
                            encrypted_payload,
                            header["packet_id"],
                            sender_id,
                            refreshed_key,
                        )
                if decrypted_bytes is None:
                    logger.warning(
                        "PKI DM from %08x: decrypt failed. Keys may be out of sync: "
                        "have the sender restart Meshtastic (fresh NodeInfo), tap "
                        "Send Now on this Meshpoint's NodeInfo card, then retry.",
                        sender_id,
                    )
                else:
                    decoded_payload, packet_type, raw_app_payload, request_id = (
                        self._decode_payload(decrypted_bytes)
                    )
                    if decoded_payload is not None:
                        decrypted = True
                        ok_to_mqtt = read_ok_to_mqtt(decrypted_bytes)
                    else:
                        logger.warning(
                            "PKI DM from %08x: decrypt OK but payload parse failed",
                            sender_id,
                        )
        elif (
            header["channel_hash"] == 0
            and header["dest_id"] != BROADCAST_ADDR
            and len(encrypted_payload) > PKC_OVERHEAD
        ):
            if self._our_node_id is None:
                logger.warning(
                    "PKI-shaped DM to %08x but decoder identity not configured",
                    header["dest_id"],
                )
            elif header["dest_id"] != self._our_node_id:
                logger.debug(
                    "PKI-shaped packet to %08x (we are %08x)",
                    header["dest_id"],
                    self._our_node_id,
                )

        matched_channel_index: Optional[int] = None
        channel_unverified = False
        private_app_slot_verified = False
        if not decrypted and pre_decoded is None and encrypted_payload:
            match = self._select_channel(header, encrypted_payload)
            if match is not None:
                matched_channel_index, slot_unverified, result, plaintext = match
                decoded_payload, packet_type, raw_app_payload, request_id = result
                decrypted = True
                private_app_slot_verified = (
                    not slot_unverified and decoded_payload.get("portnum") == PORTNUM_PRIVATE_APP
                )
                channel_unverified = slot_unverified or packet_type == PacketType.UNKNOWN
                if not channel_unverified:
                    ok_to_mqtt = read_ok_to_mqtt(plaintext)

        if decoded_payload and decoded_payload.get("portnum") == PORTNUM_PRIVATE_APP:
            # Also applies to stick-decoded and PKI frames, which have no slot proof.
            channel_unverified = True
            ok_to_mqtt = None

        if not decrypted and encrypted_payload:
            packet_type = PacketType.ENCRYPTED
            decoded_payload = {
                "encrypted": True,
                "payload_size": len(encrypted_payload),
                "channel_hash": header["channel_hash"],
            }

        if decoded_payload is not None and request_id:
            decoded_payload["request_id"] = request_id

        return Packet(
            packet_id=f"{header['packet_id']:08x}",
            source_id=f"{header['source_id']:08x}",
            destination_id=f"{header['dest_id']:08x}",
            protocol=Protocol.MESHTASTIC,
            packet_type=packet_type,
            hop_limit=header["hop_limit"],
            hop_start=header["hop_start"],
            channel_hash=header["channel_hash"],
            want_ack=header["want_ack"],
            via_mqtt=header["via_mqtt"],
            relay_node=header["relay_node"],
            decoded_payload=decoded_payload,
            encrypted_payload=encrypted_payload if not decrypted else None,
            raw_app_payload=raw_app_payload,
            ok_to_mqtt=ok_to_mqtt,
            raw_radio_packet=bytes(raw_bytes),
            decrypted=decrypted,
            matched_channel_index=matched_channel_index,
            channel_unverified=channel_unverified,
            private_app_slot_verified=private_app_slot_verified,
            remote_channel_name=remote_channel_name,
            signal=signal,
            timestamp=datetime.now(timezone.utc),
        )

    def _select_channel(self, header: dict, ciphertext: bytes):
        # CTR has no authentication tag. The one-byte channel hash is a hint,
        # never proof. Check other keys even after a matching hash succeeds.
        slots = self._crypto.meshtastic_rx_slots()
        hints = [
            i for i, (name, key) in enumerate(slots)
            if key is not None and CryptoService.compute_channel_hash(name, key) == header["channel_hash"]
        ]
        seen = set()
        match = None
        for index in [*hints, *range(len(slots))]:
            key = slots[index][1]
            if key is None or key in seen:
                continue
            seen.add(key)
            plaintext = self._crypto.decrypt_meshtastic(
                ciphertext, header["packet_id"], header["source_id"], key=key
            )
            if not plaintext:
                continue
            result = self._decode_payload(plaintext, strict=True)
            if result[0] is None:
                continue
            if match is not None:
                # Distinct keys both produced plausible data. Keep only ciphertext.
                return None
            # Zero has special PKI / primary-channel meaning downstream.
            # Never let a PSK match there authorize publishing or a reply.
            slot_unverified = header["channel_hash"] == 0 or hints != [index]
            match = (index, slot_unverified, result, plaintext)
        return match

    def decode_from_api_packet(
        self,
        packet: dict[str, Any],
        signal: Optional[SignalMetrics] = None,
    ) -> Optional[Packet]:
        """Decode a meshtastic-python receive dict (meshtasticd / TCP path).

        meshtastic-python stores the live MeshPacket protobuf in ``raw`` and
        often delivers only the decoded payload variant over TCP. This path
        reuses the same Packet model without round-tripping through LoRa bytes.
        """
        decoded = packet.get("decoded")
        if not isinstance(decoded, dict):
            return None

        source_id = int(packet.get("from", 0) or 0)
        dest_id = int(packet.get("to", 0) or 0xFFFFFFFF)
        packet_id = int(packet.get("id", 0) or 0)
        hop_limit = int(packet.get("hopLimit", 3) or 3)
        hop_start = int(packet.get("hopStart", hop_limit) or hop_limit)
        if hop_limit > hop_start:
            logger.debug(
                "Dropping API packet with impossible hops hl=%d > hs=%d",
                hop_limit,
                hop_start,
            )
            return None

        want_ack = bool(packet.get("wantAck", False))
        via_mqtt = bool(packet.get("viaMqtt", False))
        channel_hash = int(packet.get("channel", 0) or 0) & 0xFF
        relay_node = int(
            packet.get("relayNode", packet.get("relay_node", 0)) or 0
        ) & 0xFF

        portnum = _portnum_from_decoded(decoded)
        inner = decoded.get("payload", b"")
        if isinstance(inner, str):
            try:
                inner = bytes.fromhex(inner)
            except ValueError:
                inner = b""

        decoded_payload = None
        packet_type = PacketType.UNKNOWN
        raw_app_payload: Optional[bytes] = None
        request_id = int(decoded.get("requestId", decoded.get("request_id", 0)) or 0)

        if portnum == PORTNUM_PRIVATE_APP:
            # A Phone API slot is not native capture evidence. Never fall back
            # to concurrent API fields such as text or position for this port.
            decoded_payload, packet_type = dispatch_portnum(portnum, inner)
        elif inner:
            decoded_payload, packet_type, raw_app_payload, inner_request_id = (
                self._decode_payload(_build_data_bytes(portnum, inner))
            )
            request_id = inner_request_id or request_id

        if decoded_payload is None:
            decoded_payload, packet_type = _decoded_from_api_fields(decoded, portnum)
            raw_app_payload = inner or None

        if decoded_payload is None:
            return None

        # Decrypted Phone API packets report a local slot, not an OTA hash.
        if 0 <= channel_hash < 8:
            decoded_payload["channel_index"] = channel_hash
        if request_id:
            decoded_payload["request_id"] = request_id

        return Packet(
            packet_id=f"{packet_id:08x}",
            source_id=f"{source_id:08x}",
            destination_id=f"{dest_id:08x}",
            protocol=Protocol.MESHTASTIC,
            packet_type=packet_type,
            hop_limit=hop_limit,
            hop_start=hop_start,
            channel_hash=channel_hash,
            want_ack=want_ack,
            via_mqtt=via_mqtt,
            relay_node=relay_node,
            decoded_payload=decoded_payload,
            encrypted_payload=None,
            raw_app_payload=raw_app_payload,
            channel_unverified=portnum == PORTNUM_PRIVATE_APP,
            ok_to_mqtt=(None if portnum == PORTNUM_PRIVATE_APP else
                        ok_to_mqtt_from_bitfield(decoded.get("bitfield"))),
            raw_radio_packet=None,
            decrypted=True,
            signal=signal,
            timestamp=datetime.now(timezone.utc),
        )

    @staticmethod
    def _parse_header(header_bytes: bytes) -> Optional[dict]:
        """Parse the 16-byte unencrypted Meshtastic radio header.

        Layout:
        [0:4]  destination node ID  (uint32 LE)
        [4:8]  sender node ID      (uint32 LE)
        [8:12] packet ID            (uint32 LE)
        [12]   flags byte: bits 0-2=hop_limit, bit 3=want_ack,
               bit 4=via_mqtt, bits 5-7=hop_start
        [13]   channel hash
        [14]   next_hop (relay)
        [15]   relay_node (transmitter marker; zero means unspecified)

        Returns None if the header parses but fails a structural-validity
        check (currently only ``hop_limit > hop_start``, which is
        mathematically impossible for an honestly-originated Meshtastic
        packet: hop_limit starts at hop_start and only ever decrements
        through relays). Defense in depth against any future status-code
        blind spot in the wrapper letting corrupted bytes reach the
        decoder.
        """
        try:
            dest_id, source_id, packet_id = struct.unpack_from(
                "<III", header_bytes, 0
            )
            flags = header_bytes[12]
            channel_hash = header_bytes[13]
            relay_node = header_bytes[15]

            hop_limit = flags & 0x07
            want_ack = bool(flags & 0x08)
            via_mqtt = bool(flags & 0x10)
            hop_start = (flags >> 5) & 0x07

            if hop_limit > hop_start:
                logger.debug(
                    "Dropping packet with impossible hops hl=%d > hs=%d "
                    "(corrupted header bytes; source=0x%08x dest=0x%08x)",
                    hop_limit, hop_start, source_id, dest_id,
                )
                return None

            return {
                "dest_id": dest_id,
                "source_id": source_id,
                "packet_id": packet_id,
                "hop_limit": hop_limit,
                "hop_start": hop_start,
                "want_ack": want_ack,
                "via_mqtt": via_mqtt,
                "channel_hash": channel_hash,
                "relay_node": relay_node,
            }
        except Exception:
            logger.debug("Failed to parse header", exc_info=True)
            return None

    def _decode_payload(
        self, decrypted: bytes, *, strict: bool = False
    ) -> tuple[Optional[dict[str, Any]], PacketType, Optional[bytes], int]:
        """Decode the decrypted protobuf payload.

        Returns (decoded_dict, packet_type, raw_app_payload, request_id).
        """
        if len(decrypted) < 2:
            return None, PacketType.UNKNOWN, None, 0

        try:
            return self._try_protobuf_decode(decrypted, strict=strict)
        except Exception:
            logger.debug("Protobuf decode failed", exc_info=True)
            return None, PacketType.UNKNOWN, None, 0

    @staticmethod
    def _try_protobuf_decode(
        payload: bytes, *, strict: bool = False,
    ) -> tuple[Optional[dict[str, Any]], PacketType, Optional[bytes], int]:
        """Attempt to decode the inner Data protobuf message.

        The decrypted payload is a serialized protobuf `Data` message
        containing portnum + actual payload bytes.
        """
        try:
            from meshtastic.protobuf import mesh_pb2

            data_msg = mesh_pb2.Data()
            data_msg.ParseFromString(payload)
            portnum = data_msg.portnum
            inner = data_msg.payload
            request_id = int(data_msg.request_id) if data_msg.request_id else 0

            if strict:
                # Parsing alone accepts arbitrary unknown fields, including
                # messages without a port. Reject those before dispatch.
                if not 1 <= portnum <= 511:
                    return None, PacketType.UNKNOWN, None, 0
                size = data_msg.ByteSize()
                data_msg.DiscardUnknownFields()
                if data_msg.ByteSize() != size:
                    return None, PacketType.UNKNOWN, None, 0
                # Empty routing ACKs, telemetry and route requests are valid.
                if not inner:
                    ack = portnum == PORTNUM_ROUTING and request_id
                    exchange = portnum in (PORTNUM_TELEMETRY, PORTNUM_TRACEROUTE) and (
                        data_msg.want_response or request_id
                    )
                    if not (ack or exchange):
                        return None, PacketType.UNKNOWN, None, 0
                if portnum == PORTNUM_TEXT:
                    inner.decode("utf-8")

            decoded, packet_type = dispatch_portnum(portnum, inner)
            if strict and decoded and "raw_hex" in decoded and packet_type != PacketType.UNKNOWN:
                return None, PacketType.UNKNOWN, None, 0
            if decoded is not None and packet_type == PacketType.NODEINFO:
                decoded["want_response"] = bool(data_msg.want_response)
            return decoded, packet_type, bytes(inner) if inner else None, request_id
        except ImportError:
            # Without the protobuf parser we cannot exclude PRIVATE_APP. Never
            # expose unclassified decrypted bytes through a raw_hex fallback.
            return None, PacketType.UNKNOWN, None, 0
        except Exception:
            logger.debug("Data protobuf parse failed", exc_info=True)
            return None, PacketType.UNKNOWN, None, 0

    def extract_node_update(self, packet: Packet) -> Optional[Node]:
        """Extract node metadata from a decoded packet if applicable."""
        if not packet.decoded_payload:
            return None

        node = Node(
            node_id=packet.source_id,
            protocol=packet.protocol.value,
            last_heard=packet.timestamp,
        )

        if packet.packet_type == PacketType.ENCRYPTED:
            node.latest_signal = packet.signal
            return node

        if packet.packet_type == PacketType.NODEINFO:
            node.long_name = packet.decoded_payload.get("long_name")
            node.short_name = packet.decoded_payload.get("short_name")
            node.hardware_model = packet.decoded_payload.get("hw_model")
            node.public_key = packet.decoded_payload.get("public_key")

        if packet.packet_type == PacketType.POSITION:
            node.latitude = packet.decoded_payload.get("latitude")
            node.longitude = packet.decoded_payload.get("longitude")
            node.altitude = packet.decoded_payload.get("altitude")

        node.latest_signal = packet.signal
        return node

    def extract_telemetry(self, packet: Packet) -> Optional[Telemetry]:
        """Extract telemetry data from a decoded telemetry packet."""
        if packet.packet_type != PacketType.TELEMETRY:
            return None
        if not packet.decoded_payload:
            return None

        return Telemetry(
            node_id=packet.source_id,
            battery_level=packet.decoded_payload.get("battery_level"),
            voltage=packet.decoded_payload.get("voltage"),
            temperature=packet.decoded_payload.get("temperature"),
            humidity=packet.decoded_payload.get("humidity"),
            barometric_pressure=packet.decoded_payload.get("barometric_pressure"),
            channel_utilization=packet.decoded_payload.get("channel_utilization"),
            air_util_tx=packet.decoded_payload.get("air_util_tx"),
            uptime_seconds=packet.decoded_payload.get("uptime_seconds"),
            timestamp=packet.timestamp,
        )


def _portnum_from_decoded(decoded: dict[str, Any]) -> int:
    raw = decoded.get("portnum", 0)
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        if raw in ("PRIVATE_APP", "256"):
            return PORTNUM_PRIVATE_APP
        try:
            from meshtastic.protobuf import portnums_pb2

            return int(portnums_pb2.PortNum.Value(raw))
        except (ValueError, KeyError, ImportError):
            return 0
    return 0


def _build_data_bytes(portnum: int, inner: bytes) -> bytes:
    try:
        from meshtastic.protobuf import mesh_pb2

        data_msg = mesh_pb2.Data()
        data_msg.portnum = portnum
        data_msg.payload = inner
        return data_msg.SerializeToString()
    except ImportError:
        return bytes([portnum & 0xFF]) + inner


def _decoded_from_api_fields(
    decoded: dict[str, Any], portnum: int
) -> tuple[Optional[dict[str, Any]], PacketType]:
    """Use meshtastic-python's pre-parsed sub-messages when payload is empty."""
    if portnum == PORTNUM_ROUTING:
        routing = decoded.get('routing') or {}
        reason = routing.get('errorReason', routing.get('error_reason', 0))
        result = {} if reason in (0, 'NONE', None) else {'error_reason': str(reason)}
        return result, PacketType.ROUTING
    if "text" in decoded:
        return {"text": decoded["text"]}, PacketType.TEXT
    if "user" in decoded and isinstance(decoded["user"], dict):
        user = decoded["user"]
        return (
            {
                "long_name": user.get("longName", user.get("long_name")),
                "short_name": user.get("shortName", user.get("short_name")),
                "hw_model": user.get("hwModel", user.get("hw_model")),
            },
            PacketType.NODEINFO,
        )
    if "position" in decoded and isinstance(decoded["position"], dict):
        pos = decoded["position"]
        return (
            {
                "latitude": pos.get("latitude"),
                "longitude": pos.get("longitude"),
                "altitude": pos.get("altitude"),
            },
            PacketType.POSITION,
        )
    if portnum:
        return {"portnum": portnum}, PacketType.UNKNOWN
    return None, PacketType.UNKNOWN


BITFIELD_OK_TO_MQTT_MASK = 0x01  # firmware: BITFIELD_OK_TO_MQTT_SHIFT 0


def ok_to_mqtt_from_bitfield(bitfield: Any) -> Optional[bool]:
    """Only a valid protobuf uint32 can convey the sender's MQTT choice."""
    if type(bitfield) is not int or not 0 <= bitfield <= 0xFFFFFFFF:
        return None
    return bool(bitfield & BITFIELD_OK_TO_MQTT_MASK)


def read_ok_to_mqtt(decrypted: bytes) -> Optional[bool]:
    """Read the OK-to-MQTT bit from a decrypted Data protobuf."""
    try:
        from meshtastic.protobuf import mesh_pb2

        data_msg = mesh_pb2.Data()
        data_msg.ParseFromString(decrypted)
        if not data_msg.HasField("bitfield"):
            return None
        return ok_to_mqtt_from_bitfield(data_msg.bitfield)
    except Exception:
        return None
