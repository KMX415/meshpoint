"""Unified message transmission service for Meshtastic and MeshCore.

Routes outbound messages to the appropriate TX path: native SX1261
for Meshtastic, USB/TCP companion for MeshCore.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import secrets
import time
from dataclasses import dataclass
from typing import Callable, Optional

from src.models.meshtastic_hardware import HW_MODEL_PORTDUINO
from src.models.packet import Protocol
from src.transmit.duty_cycle import DutyCycleTracker
from src.transmit.meshtastic_header import transmitter_marker
from src.transmit.native_airtime import duty_airtime_ms
from src.transmit.nodeinfo_exchange import NodeInfoExchanges
from src.transmit.private_app import PrivateAppSubmission, private_app_slot
from src.transmit.reply_hop_policy import MeshtasticReplyHopPolicy

from src.radio.receive_policy import guarded_reply, permits_packet_tx, trigger_packet

logger = logging.getLogger(__name__)

BROADCAST_ADDR_MT = 0xFFFFFFFF
BROADCAST_ADDR_MC = 0xFFFF

RESERVED_NODE_IDS: frozenset[int] = frozenset({0x00000000, 0xFFFFFFFF})

PORTNUM_NODEINFO = 4
HW_MODEL_PRIVATE_HW = 255
DEFAULT_HOP_LIMIT = 3

PRESET_DISPLAY_NAMES: dict[tuple[int, int], str] = {
    (7, 250): "ShortFast",
    (7, 500): "ShortTurbo",
    (8, 250): "ShortSlow",
    (9, 250): "MediumFast",
    (10, 250): "MediumSlow",
    (11, 250): "LongFast",
    (11, 500): "LongTurbo",
    (11, 125): "LongMod",
    (12, 125): "LongSlow",
    (12, 62): "VLongSlow",
}


@dataclass
class SendResult:
    """Outcome of a transmission attempt."""

    success: bool
    packet_id: str = ""
    protocol: str = ""
    timestamp: float = 0.0
    error: str = ""
    airtime_ms: int = 0
    heard_repeats: int | None = None
    status: str = "sent"


class TxService:
    """Orchestrates message sending across Meshtastic and MeshCore."""

    def __init__(
        self,
        wrapper=None,
        crypto=None,
        channel_plan=None,
        transmit_config=None,
        meshcore_tx=None,
        meshtasticd_tx=None,
        duty_tracker: Optional[DutyCycleTracker] = None,
        radio_config=None,
        primary_channel_name: str = "",
        device_id: Optional[str] = None,
        persist_derived_node_id: bool = True,
        node_repo=None,
        serial_sources: Optional[list] = None,
    ):
        self._wrapper = wrapper
        self._native_tx_lock = asyncio.Lock()
        self._native_send_tasks = set()
        self._crypto = crypto
        self._channel_plan = channel_plan
        self._config = transmit_config
        self._meshcore_tx = meshcore_tx
        self._meshtasticd_tx = meshtasticd_tx
        self._duty = duty_tracker
        self._radio_config = radio_config
        self._primary_channel_name = primary_channel_name
        self._device_id = device_id
        self._builder = None
        self._packet_counter = random.randint(1, 0xFFFF)
        self._node_id_source: str = "random"
        self._source_node_id = self._resolve_node_id()
        if persist_derived_node_id:
            self._persist_derived_node_id_if_needed()
        self._device_metrics_provider = None
        self._local_stats_provider = None
        # Optional: route Meshtastic DMs via the USB stick that last
        # heard the contact (fork f6b2bcd / 55950c8).
        self._node_repo = node_repo
        self._serial_sources = serial_sources or []
        self.nodeinfo_exchanges = NodeInfoExchanges()

    @property
    def meshtastic_enabled(self) -> bool:
        if self._meshtasticd_tx is not None and self._meshtasticd_tx.connected:
            return True
        if self._config is None or not self._config.enabled:
            return False
        return self._wrapper is not None

    @property
    def serial_dm_enabled(self) -> bool:
        return bool(
            self._config and self._config.enabled and self._node_repo
            and any(getattr(source, "connected", False) for source in self._serial_sources)
        )

    async def dashboard_meshtastic_enabled(self) -> bool:
        """A connected meshtasticd bridge may have its radio set to receive only."""
        if self._meshtasticd_tx is None:
            return self.meshtastic_enabled
        return await self._meshtasticd_tx.radio_tx_enabled()

    @property
    def meshcore_enabled(self) -> bool:
        return self._meshcore_tx is not None and self._meshcore_tx.connected

    @property
    def source_node_id(self) -> int:
        if self._meshtasticd_tx is not None:
            source = getattr(self._meshtasticd_tx, '_source', None)
            node_hex = getattr(source, 'local_node_id_hex', None)
            if isinstance(node_hex, str) and node_hex:
                return int(node_hex, 16)
        return self._source_node_id

    def set_telemetry_reply_providers(
        self,
        device_metrics_provider=None,
        local_stats_provider=None,
    ) -> None:
        self._device_metrics_provider = device_metrics_provider
        self._local_stats_provider = local_stats_provider

    @staticmethod
    def _recipient_pubkey_for_reply(original, requester: int, crypto) -> bytes | None:
        """Use PKI only when the inbound request was PKI-encrypted (ch=0x00)."""
        if original.channel_hash != 0:
            return None
        if crypto is None:
            return None
        key = crypto.lookup_public_key(requester)
        if key is None:
            key = crypto.refresh_public_key_from_db(requester)
        return key

    @staticmethod
    def _reply_hop_fields(original, configured_hop_limit: int) -> tuple[int, int]:
        """Mirror firmware hop limits for want_response replies."""
        return MeshtasticReplyHopPolicy.reply_hop_fields(
            original.hop_limit,
            original.hop_start,
            configured_hop_limit,
        )

    @property
    def node_id_source(self) -> str:
        """Where the resolved node_id came from: 'config', 'derived', or 'random'."""
        return self._node_id_source

    async def send_text(
        self,
        text: str,
        destination: int | str = 0,
        protocol: str = "meshtastic",
        channel: int = 0,
        want_ack: bool = False,
        echo_hash: int | None = None,
    ) -> SendResult:
        """Send a text message over the specified protocol.

        ``echo_hash`` stamps the on-air hash byte without changing which
        channel key encrypts the payload (keyed / name-mismatch replies).
        """
        if protocol.lower() in ("meshtastic", "mt"):
            return await self._send_meshtastic(
                text, destination, channel, want_ack, echo_hash
            )
        elif protocol.lower() in ("meshcore", "mc"):
            return await self._send_meshcore(text, destination, channel)
        else:
            return SendResult(
                success=False, error=f"Unknown protocol: {protocol}"
            )

    def _private_app_radio(self):
        """Identify a running native transmitter, without probing any hardware."""
        from src.hal.concentrator_config import _REGION_BAND_LIMITS_HZ
        from src.radio.additional_regions import validate_tx_power

        radio = self._radio_config
        if (not self.traceroute_enabled or self._config.enabled is not True
                or getattr(self._wrapper, "_started", False) is not True
                or self._duty is None or radio is None or self._duty.region != radio.region
                or type(self._config.hop_limit) is not int or not 0 <= self._config.hop_limit <= 7):
            return None
        power = self._config.tx_power_dbm
        try:
            validate_tx_power(radio.region, power)
            low, high = _REGION_BAND_LIMITS_HZ[radio.region]
            center = int(radio.frequency_mhz * 1_000_000)
            half = radio.bandwidth_khz * 500
            if (not low + half <= center <= high - half or radio.sync_word != 0x2B
                    or radio.bandwidth_khz not in (125, 250, 500)
                    or radio.spreading_factor not in range(7, 13)
                    or radio.coding_rate not in ("4/5", "4/6", "4/7", "4/8")
                    or type(power) is not int or not 0 <= power <= 30):
                return None
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        return (self._wrapper, self._wrapper._generation, self._duty, radio.region, center,
                radio.bandwidth_khz, radio.spreading_factor, radio.coding_rate, power)

    def private_app_budget_ms(self) -> int:
        """Advisory snapshot only. Every send competes for the same live budget."""
        return self._duty.remaining_budget_ms() if self._private_app_radio() else 0

    async def send_private_app(
        self, payload: bytes, dest: str | int, channel: int, hop_limit: int | None = None,
        *, permitted: Callable[[], bool],
    ) -> SendResult:
        """Send one unicast application frame and await local native completion."""
        def reject(error):
            return SendResult(False, protocol="meshtastic", status="rejected", error=error)

        radio = self._private_app_radio()
        if not radio or permitted() is not True:
            return reject("Native application TX unavailable")
        if type(payload) is not bytes or not 1 <= len(payload) <= 200:
            return reject("Expected 1-200 application bytes")
        if isinstance(dest, str) and re.fullmatch(r"!?[0-9a-fA-F]{8}", dest):
            dest = int(dest.lstrip("!"), 16)
        if type(dest) is not int or not 0 < dest < BROADCAST_ADDR_MT or dest == self._source_node_id:
            return reject("Invalid unicast destination")
        limit = self._config.hop_limit
        hops = limit if hop_limit is None else hop_limit
        if type(hops) is not int or not 0 <= hops <= limit:
            return reject("Invalid hop limit")
        slot = private_app_slot(self._crypto, channel)
        if slot is None:
            return reject("Channel unavailable or ambiguous")
        builder = self._get_builder()
        if not builder:
            return reject("Builder unavailable")
        packet_id = self._next_packet_id()
        frame = builder.build_private_app(
            payload, dest, self._source_node_id, packet_id, channel_key=slot[1],
            channel_hash=self._crypto.compute_channel_hash(*slot), hop_limit=hops,
        )
        if not frame or len(frame) > 255:
            return reject("Private application frame unavailable")

        def still_allowed():
            return (permitted() is True and radio == self._private_app_radio()
                    and self._config.hop_limit == limit
                    and private_app_slot(self._crypto, channel) == slot)

        submission = PrivateAppSubmission(still_allowed, self._duty)
        # The final duty check uses the encoded frame under the TX lock.
        code = await self._send_native(self._build_hal_packet(frame), 0, submission=submission)
        if not submission.airtime_ms:
            return reject(self._native_send_error(code) if code in (-2, -3, -4) else submission.error)
        return SendResult(
            success=code == 0, protocol="meshtastic", packet_id=f"{packet_id:08x}",
            status="completed" if code == 0 else "uncertain",
            error="" if code == 0 else "Transmission completion unknown",
            timestamp=time.time(), airtime_ms=submission.airtime_ms,
        )

    @property
    def nodeinfo_exchange_enabled(self) -> bool:
        return self.traceroute_enabled

    async def request_nodeinfo(self, destination, channel=0, hop_limit=None) -> SendResult:
        if not self.nodeinfo_exchange_enabled:
            return SendResult(False, error="Native RF NodeInfo exchange unavailable", status="unsupported")
        if isinstance(destination, str) and not re.fullmatch(r"!?[0-9a-fA-F]{8}", destination):
            return SendResult(False, error="Invalid NodeInfo destination")
        dest = self._resolve_destination(destination, Protocol.MESHTASTIC)
        hops = self._config.hop_limit if hop_limit is None else hop_limit
        if type(dest) is not int or dest in RESERVED_NODE_IDS or dest == self._source_node_id or not 0 < dest <= 0xffffffff:
            return SendResult(False, error="Invalid NodeInfo destination")
        if type(channel) is not int or not 0 <= channel <= 7 or type(hops) is not int or not 0 <= hops <= 7:
            return SendResult(False, error="Invalid channel or hop limit")
        try:
            channel_hash, key = self._resolve_channel(channel)
        except ValueError:
            return SendResult(False, error="Channel unavailable; check its configuration")
        if key is None:
            return SendResult(False, error="Channel key unavailable")
        packet_id = self._next_packet_id()
        request_id = f"{packet_id:08x}"
        try:
            self.nodeinfo_exchanges.begin(request_id, f"{dest:08x}", channel_hash, key)
        except ValueError as exc:
            return SendResult(False, error=str(exc), status="rate_limited")
        try:
            result = await self._send_nodeinfo_exchange(dest, packet_id, key, channel_hash, hops)
        except asyncio.CancelledError:
            self.nodeinfo_exchanges.fail(request_id, "NodeInfo transmission interrupted")
            raise
        except Exception:
            self.nodeinfo_exchanges.fail(request_id, "NodeInfo transmission failed")
            return SendResult(False, packet_id=request_id, error="NodeInfo transmission failed", status="transmission_failed")
        if not result.success:
            self.nodeinfo_exchanges.fail(request_id, result.error)
        result.status = self.nodeinfo_exchanges.status(request_id)['status']
        return result

    async def _send_nodeinfo_exchange(self, dest, packet_id, key, channel_hash, hops, request_id=0):
        builder = self._get_builder()
        if builder is None:
            return SendResult(False, packet_id=f"{packet_id:08x}", error="NodeInfo builder unavailable")
        frame = builder.build_nodeinfo_exchange(
            self._source_node_id, dest, packet_id, long_name=self._config.long_name,
            short_name=self._config.short_name, hw_model=HW_MODEL_PORTDUINO,
            public_key=self._crypto.public_key, channel_key=key, channel_hash=channel_hash,
            unmonitored=self._config.nodeinfo.unmonitored,
            hop_limit=hops, request_id=request_id)
        if frame is None:
            return SendResult(False, packet_id=f"{packet_id:08x}", error="NodeInfo build failed")
        return await self._send_built_packet(frame, packet_id, label="NodeInfo exchange")

    @guarded_reply
    async def reply_nodeinfo(self, packet) -> None:
        tracker = self.nodeinfo_exchanges
        data = packet.decoded_payload or {}
        if (not self.nodeinfo_exchange_enabled or not tracker.native_nodeinfo(packet)
                or not data.get('want_response') or data.get('request_id')
                or packet.destination_id.lower() != f"{self._source_node_id:08x}"
                or packet.source_id.lower() == f"{self._source_node_id:08x}"):
            return
        try:
            dest, request_id = int(packet.source_id, 16), int(packet.packet_id, 16)
        except (ValueError, TypeError):
            return
        if not 0 < dest < 0xffffffff or not 0 < request_id <= 0xffffffff:
            return
        if data.get("id") and data["id"].lower().lstrip("!") != packet.source_id.lower():
            return
        index = packet.matched_channel_index
        if type(index) is not int or not 0 <= index <= 7:
            return  # No fallback for PKI, unknown channels or companion captures.
        try:
            _, key = self._resolve_channel(index)
        except ValueError:
            return
        if key is None or not tracker.permit_reply(packet):
            return
        hops, _ = self._reply_hop_fields(packet, self._config.hop_limit)
        await self._send_nodeinfo_exchange(dest, self._next_packet_id(), key,
                                           packet.channel_hash, hops, request_id)

    async def send_nodeinfo(
        self,
        long_name: str,
        short_name: str,
        hw_model: int = HW_MODEL_PORTDUINO,
    ) -> SendResult:
        """Broadcast a Meshtastic NodeInfo packet announcing this Meshpoint.

        Lets recipient Meshtastic clients form a stable contact entry so
        DMs route to/from the Meshpoint correctly. Uses the same
        ``source_node_id`` as outbound text messages.
        """
        if not self.meshtastic_enabled:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="Meshtastic TX not available",
            )

        if self._meshtasticd_tx is not None:
            return await self._meshtasticd_tx.send_nodeinfo(
                long_name, short_name, hw_model=hw_model
            )

        builder = self._get_builder()
        if builder is None or not hasattr(builder, "build_nodeinfo"):
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="NodeInfo builder unavailable",
            )

        packet_id = self._next_packet_id()
        channel_hash, channel_key = self._resolve_channel(0)
        public_key = None
        if self._crypto is not None:
            public_key = self._crypto.public_key

        try:
            nodeinfo_hop_limit = self._config.hop_limit if self._config else DEFAULT_HOP_LIMIT
            packet_bytes = builder.build_nodeinfo(
                source_id=self._source_node_id,
                packet_id=packet_id,
                long_name=long_name,
                short_name=short_name,
                hw_model=hw_model,
                public_key=public_key,
                channel_key=channel_key,
                channel_hash=channel_hash,
                hop_limit=nodeinfo_hop_limit,
                hop_start=nodeinfo_hop_limit,
                unmonitored=self._config.nodeinfo.unmonitored,
            )
        except Exception as exc:
            logger.exception("NodeInfo build failed")
            return SendResult(
                success=False,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                error=f"NodeInfo build failed: {exc}",
            )

        if packet_bytes is None:
            return SendResult(
                success=False,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                error="NodeInfo packet build returned None",
            )

        logger.info(
            "TX NodeInfo: src=%08x id=%08x long=%r short=%r len=%d",
            self._source_node_id, packet_id, long_name, short_name,
            len(packet_bytes),
        )

        tx_pkt = self._build_hal_packet(packet_bytes)
        airtime_ms = await self._get_airtime(tx_pkt)

        if self._duty and not self._duty.check_budget(airtime_ms):
            return SendResult(
                success=False,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                error="Duty cycle limit reached",
                airtime_ms=airtime_ms,
            )

        result_code = await self._send_native(tx_pkt, airtime_ms)
        if result_code == 0:
            return SendResult(
                success=True,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                timestamp=time.time(),
                airtime_ms=airtime_ms,
            )
        return SendResult(
            success=False,
            protocol="meshtastic",
            packet_id=f"{packet_id:08x}",
            error=self._native_send_error(result_code),
        )

    async def _send_meshtastic(
        self,
        text: str,
        destination: int | str,
        channel: int,
        want_ack: bool,
        echo_hash: int | None = None,
    ) -> SendResult:
        """Transmit via USB stick when that stick last heard the dest, else SX1261."""
        if channel > 0 and self._crypto is not None:
            slots = list(self._crypto._keys.items())
            if channel <= len(slots):
                name, key = slots[channel - 1]
                if key is None:
                    return SendResult(success=False, protocol="meshtastic",
                                      error=f"Channel {name!r} unavailable: correct its Base64 PSK")
        dest_int = self._resolve_destination(destination, Protocol.MESHTASTIC)

        if (
            self._config is not None
            and self._config.enabled
            and dest_int != BROADCAST_ADDR_MT
        ):
            serial_source = await self._resolve_serial_send_source(dest_int)
            if serial_source is not None:
                try:
                    channel_name = self._channel_name_for_index(channel)
                except ValueError as exc:
                    return SendResult(success=False, protocol="meshtastic", error=str(exc))
                stick_channel_index = serial_source.resolve_channel_index(
                    channel_name
                )
                if stick_channel_index is None:
                    return SendResult(
                        success=False,
                        protocol="meshtastic",
                        error=(
                            f"{serial_source.name} has no channel named "
                            f"'{channel_name}' -- refusing to send on a "
                            "possibly-wrong channel"
                        ),
                    )
                result = serial_source.send_text(
                    text,
                    dest_int,
                    channel_index=stick_channel_index,
                    want_ack=want_ack,
                )
                return SendResult(
                    success=result["success"],
                    protocol="meshtastic",
                    packet_id=result["packet_id"],
                    timestamp=time.time(),
                    error=result["error"],
                )

        if not self.meshtastic_enabled:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="Meshtastic TX not available",
            )

        if self._meshtasticd_tx is not None:
            return await self._meshtasticd_tx.send_text(
                text, destination, channel, want_ack
            )

        builder = self._get_builder()
        if builder is None:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="Packet builder unavailable",
            )

        packet_id = self._next_packet_id()
        try:
            channel_hash, channel_key = self._resolve_channel(channel)
        except ValueError as exc:
            return SendResult(success=False, protocol="meshtastic", error=str(exc))
        if echo_hash is not None:
            channel_hash = echo_hash
        recipient_pubkey = None
        if dest_int != BROADCAST_ADDR_MT and self._crypto is not None:
            recipient_pubkey = self._crypto.lookup_public_key(dest_int)

        hop_limit = self._config.hop_limit if self._config else DEFAULT_HOP_LIMIT
        packet_bytes = builder.build_text_message(
            text=text,
            dest=dest_int,
            source_id=self._source_node_id,
            packet_id=packet_id,
            channel_key=channel_key,
            channel_hash=channel_hash,
            hop_limit=hop_limit,
            hop_start=hop_limit,
            want_ack=want_ack,
            recipient_public_key=recipient_pubkey,
        )
        if packet_bytes is None:
            return SendResult(
                success=False,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                error="Packet build failed",
            )

        logger.info(
            "TX packet: dest=%08x src=%08x id=%08x hash=0x%02X len=%d hdr=%s",
            dest_int, self._source_node_id, packet_id, channel_hash,
            len(packet_bytes), packet_bytes[:16].hex(),
        )

        tx_pkt = self._build_hal_packet(packet_bytes)
        airtime_ms = await self._get_airtime(tx_pkt)

        logger.info(
            "TX HAL: freq=%d bw=%d sf=%d cr=%d pow=%d preamble=%d "
            "crc=%s hdr=%s pol=%s size=%d",
            tx_pkt.freq_hz, tx_pkt.bandwidth, tx_pkt.datarate,
            tx_pkt.coderate, tx_pkt.rf_power, tx_pkt.preamble,
            not tx_pkt.no_crc, not tx_pkt.no_header,
            "inv" if tx_pkt.invert_pol else "norm", tx_pkt.size,
        )

        if self._duty and not self._duty.check_budget(airtime_ms):
            return SendResult(
                success=False,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                error="Duty cycle limit reached",
                airtime_ms=airtime_ms,
            )

        result_code = await self._send_native(tx_pkt, airtime_ms)

        if result_code == 0:
            return SendResult(
                success=True,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                timestamp=time.time(),
                airtime_ms=airtime_ms,
            )
        return SendResult(
            success=False,
            protocol="meshtastic",
            packet_id=f"{packet_id:08x}",
            error=self._native_send_error(result_code),
        )

    @guarded_reply
    async def send_routing_ack(self, original) -> SendResult:
        """Reply with a Meshtastic routing ACK to an inbound DM."""
        if not self.meshtastic_enabled:
            return SendResult(success=False, protocol="meshtastic", error="TX unavailable")

        builder = self._get_builder()
        if builder is None or not hasattr(builder, "build_routing_ack"):
            return SendResult(success=False, protocol="meshtastic", error="Builder unavailable")

        try:
            request_id = int(original.packet_id, 16)
            dest = int(original.source_id, 16)
        except ValueError:
            return SendResult(success=False, protocol="meshtastic", error="Invalid packet ids")

        packet_id = self._next_packet_id()
        channel_hash = original.channel_hash
        _, channel_key = self._resolve_channel_by_hash(channel_hash)
        if channel_hash != 0 and channel_key is None:
            return SendResult(success=False, protocol="meshtastic", error="No usable key for reply channel")
        recipient_pubkey = self._recipient_pubkey_for_reply(
            original, dest, self._crypto
        )
        if channel_hash == 0 and recipient_pubkey is None:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="No public_key for PKI routing ACK recipient",
            )
        configured = self._config.hop_limit if self._config else DEFAULT_HOP_LIMIT
        hop_limit, hop_start = self._reply_hop_fields(original, configured)

        packet_bytes = builder.build_routing_ack(
            source_id=self._source_node_id,
            dest=dest,
            packet_id=packet_id,
            request_id=request_id,
            channel_key=channel_key,
            channel_hash=channel_hash,
            hop_limit=hop_limit,
            hop_start=hop_start,
            recipient_public_key=recipient_pubkey,
        )
        if packet_bytes is None:
            return SendResult(success=False, protocol="meshtastic", error="ACK build failed")

        return await self._send_built_packet(packet_bytes, packet_id, label="routing ACK")

    @property
    def traceroute_enabled(self) -> bool:
        return bool(self._config and self._config.enabled
                    and self._wrapper is not None and self._crypto is not None
                    and self._meshtasticd_tx is None)

    async def send_traceroute(
        self, destination: str | int, channel: int = 0, hop_limit: int | None = None
    ) -> SendResult:
        """Initiate a channel-encrypted probe through the native RF TX path."""
        if not self.traceroute_enabled:
            return SendResult(success=False, protocol="meshtastic", error="Native RF traceroute unavailable")
        dest = self._resolve_destination(destination, Protocol.MESHTASTIC)
        if dest in RESERVED_NODE_IDS or dest == self._source_node_id or not 0 < dest <= 0xffffffff:
            return SendResult(success=False, protocol="meshtastic", error="Invalid traceroute destination")
        if hop_limit is None:
            hop_limit = self._config.hop_limit
        if type(channel) is not int or not 0 <= channel <= 7:
            return SendResult(success=False, protocol="meshtastic", error="Invalid channel")
        if type(hop_limit) is not int or not 0 <= hop_limit <= 7:
            return SendResult(success=False, protocol="meshtastic", error="Invalid hop limit")
        try:
            channel_hash, channel_key = self._resolve_channel(channel)
        except ValueError:
            return SendResult(success=False, protocol="meshtastic", error="Channel unavailable; check its configuration")
        if channel_key is None:
            return SendResult(success=False, protocol="meshtastic", error="Channel key unavailable")
        builder = self._get_builder()
        if builder is None:
            return SendResult(success=False, protocol="meshtastic", error="Builder unavailable")
        packet_id = self._next_packet_id()
        packet_bytes = builder.build_traceroute_request(
            self._source_node_id, dest, packet_id,
            channel_key=channel_key, channel_hash=channel_hash, hop_limit=hop_limit,
        )
        if packet_bytes is None:
            return SendResult(success=False, protocol="meshtastic", error="Traceroute build failed")
        return await self._send_built_packet(packet_bytes, packet_id, label="traceroute request")

    @guarded_reply
    async def send_traceroute_reply(self, original) -> SendResult:
        """Reply to a traceroute probe addressed to this node."""
        if not self.meshtastic_enabled:
            return SendResult(success=False, protocol="meshtastic", error="TX unavailable")

        builder = self._get_builder()
        if builder is None or not hasattr(builder, "build_traceroute_reply"):
            return SendResult(success=False, protocol="meshtastic", error="Builder unavailable")

        try:
            requester = int(original.source_id, 16)
            request_id = int(original.packet_id, 16)
        except ValueError:
            return SendResult(success=False, protocol="meshtastic", error="Invalid source id")

        rx_snr = (
            float(original.signal.snr)
            if original.signal and original.signal.snr is not None
            else None
        )
        route_nodes, snr_towards, route_back, snr_back = (
            self._build_traceroute_reply_data(original, rx_snr)
        )

        packet_id = self._next_packet_id()
        channel_hash = original.channel_hash
        _, channel_key = self._resolve_channel_by_hash(channel_hash)
        if channel_hash != 0 and channel_key is None:
            return SendResult(success=False, protocol="meshtastic", error="No usable key for reply channel")
        recipient_pubkey = self._recipient_pubkey_for_reply(
            original, requester, self._crypto
        )
        if channel_hash == 0 and recipient_pubkey is None:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="No public_key for PKI traceroute reply recipient",
            )
        configured = self._config.hop_limit if self._config else DEFAULT_HOP_LIMIT
        hop_limit, hop_start = self._reply_hop_fields(original, configured)

        packet_bytes = builder.build_traceroute_reply(
            source_id=self._source_node_id,
            dest=requester,
            packet_id=packet_id,
            route_nodes=route_nodes,
            request_id=request_id,
            snr_towards=snr_towards or None,
            route_back=route_back or None,
            snr_back=snr_back or None,
            channel_key=channel_key,
            channel_hash=channel_hash,
            hop_limit=hop_limit,
            hop_start=hop_start,
            recipient_public_key=recipient_pubkey,
        )
        if packet_bytes is None:
            return SendResult(
                success=False, protocol="meshtastic", error="Traceroute build failed"
            )

        return await self._send_built_packet(
            packet_bytes, packet_id, label="traceroute reply"
        )

    async def send_telemetry(
        self,
        *,
        battery_level: int = 101,
        voltage: float = 5.0,
        channel_utilization: float = 0.0,
        air_util_tx: float = 0.0,
        uptime_seconds: int = 0,
    ) -> SendResult:
        if not self.meshtastic_enabled:
            return SendResult(success=False, protocol="meshtastic", error="TX unavailable")

        builder = self._get_builder()
        if builder is None or not hasattr(builder, "build_telemetry"):
            return SendResult(success=False, protocol="meshtastic", error="Builder unavailable")

        packet_id = self._next_packet_id()
        channel_hash, channel_key = self._resolve_channel(0)
        hop_limit = self._config.hop_limit if self._config else DEFAULT_HOP_LIMIT

        packet_bytes = builder.build_telemetry(
            source_id=self._source_node_id,
            packet_id=packet_id,
            battery_level=battery_level,
            voltage=voltage,
            channel_utilization=channel_utilization,
            air_util_tx=air_util_tx,
            uptime_seconds=uptime_seconds,
            channel_key=channel_key,
            channel_hash=channel_hash,
            hop_limit=hop_limit,
            hop_start=hop_limit,
        )
        if packet_bytes is None:
            return SendResult(success=False, protocol="meshtastic", error="Telemetry build failed")

        return await self._send_built_packet(packet_bytes, packet_id, label="telemetry")

    @guarded_reply
    async def send_telemetry_reply(self, original) -> SendResult:
        """Reply to an inbound telemetry request addressed to this node."""
        if not self.meshtastic_enabled:
            return SendResult(success=False, protocol="meshtastic", error="TX unavailable")

        builder = self._get_builder()
        if builder is None or not hasattr(builder, "build_telemetry_reply"):
            return SendResult(success=False, protocol="meshtastic", error="Builder unavailable")

        try:
            requester = int(original.source_id, 16)
            request_id = int(original.packet_id, 16)
        except ValueError:
            return SendResult(success=False, protocol="meshtastic", error="Invalid source id")

        payload = original.decoded_payload or {}
        variant = payload.get("telemetry_variant", "device_metrics")
        if variant == "local_stats":
            metrics = (
                self._local_stats_provider() if self._local_stats_provider else {}
            )
        else:
            metrics = (
                self._device_metrics_provider() if self._device_metrics_provider else {}
            )

        packet_id = self._next_packet_id()
        channel_hash = original.channel_hash
        _, channel_key = self._resolve_channel_by_hash(channel_hash)
        if channel_hash != 0 and channel_key is None:
            return SendResult(success=False, protocol="meshtastic", error="No usable key for reply channel")
        recipient_pubkey = self._recipient_pubkey_for_reply(
            original, requester, self._crypto
        )
        if channel_hash == 0 and recipient_pubkey is None:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="No public_key for PKI telemetry reply recipient",
            )
        configured = self._config.hop_limit if self._config else DEFAULT_HOP_LIMIT
        hop_limit, hop_start = self._reply_hop_fields(original, configured)

        build_kwargs = {
            "source_id": self._source_node_id,
            "dest": requester,
            "packet_id": packet_id,
            "request_id": request_id,
            "variant": variant,
            "telemetry_time": int(time.time()),
            "channel_key": channel_key,
            "channel_hash": channel_hash,
            "hop_limit": hop_limit,
            "hop_start": hop_start,
            "recipient_public_key": recipient_pubkey,
        }
        if variant == "local_stats":
            build_kwargs.update(
                {
                    "uptime_seconds": int(metrics.get("uptime_seconds", 0)),
                    "channel_utilization": float(
                        metrics.get("channel_utilization", 0.0)
                    ),
                    "air_util_tx": float(metrics.get("air_util_tx", 0.0)),
                    "num_packets_tx": int(metrics.get("num_packets_tx", 0)),
                    "num_packets_rx": int(metrics.get("num_packets_rx", 0)),
                    "num_packets_rx_bad": int(metrics.get("num_packets_rx_bad", 0)),
                    "num_online_nodes": int(metrics.get("num_online_nodes", 0)),
                    "num_total_nodes": int(metrics.get("num_total_nodes", 0)),
                    "num_tx_relay": int(metrics.get("num_tx_relay", 0)),
                }
            )
            noise_floor = metrics.get("noise_floor")
            if noise_floor is not None:
                build_kwargs["noise_floor"] = int(noise_floor)
        else:
            build_kwargs.update(
                {
                    "battery_level": int(metrics.get("battery_level", 101)),
                    "voltage": float(metrics.get("voltage", 5.0)),
                    "channel_utilization": float(
                        metrics.get("channel_utilization", 0.0)
                    ),
                    "air_util_tx": float(metrics.get("air_util_tx", 0.0)),
                    "uptime_seconds": int(metrics.get("uptime_seconds", 0)),
                }
            )

        packet_bytes = builder.build_telemetry_reply(**build_kwargs)
        if packet_bytes is None:
            return SendResult(
                success=False, protocol="meshtastic", error="Telemetry reply build failed"
            )

        return await self._send_built_packet(
            packet_bytes, packet_id, label="telemetry reply"
        )

    async def send_position(
        self,
        latitude: float,
        longitude: float,
        altitude: float | None = None,
    ) -> SendResult:
        if not self.meshtastic_enabled:
            return SendResult(success=False, protocol="meshtastic", error="TX unavailable")

        builder = self._get_builder()
        if builder is None or not hasattr(builder, "build_position"):
            return SendResult(success=False, protocol="meshtastic", error="Builder unavailable")

        packet_id = self._next_packet_id()
        channel_hash, channel_key = self._resolve_channel(0)
        hop_limit = self._config.hop_limit if self._config else DEFAULT_HOP_LIMIT

        packet_bytes = builder.build_position(
            source_id=self._source_node_id,
            packet_id=packet_id,
            latitude=latitude,
            longitude=longitude,
            altitude=altitude,
            channel_key=channel_key,
            channel_hash=channel_hash,
            hop_limit=hop_limit,
            hop_start=hop_limit,
        )
        if packet_bytes is None:
            return SendResult(success=False, protocol="meshtastic", error="Position build failed")

        return await self._send_built_packet(packet_bytes, packet_id, label="position")

    @staticmethod
    def _native_send_error(code: int) -> str:
        if code == -6:
            return "Invalid or unavailable HAL airtime"
        if code == -3:
            return "Receive provenance is stale or receive-only"
        if code == -4:
            return "Configured TX power exceeds the selected region ceiling"
        if code == -2:
            return "Duty cycle limit reached"
        return f"Native transmission failed or did not complete (HAL code {code})"

    async def _send_native(
        self, packet, airtime_ms: int, *, trigger=None, submission: PrivateAppSubmission | None = None
    ) -> int:
        # Plugins obtain airtime at submission. Other sends need a valid
        # preflight charge even if a second HAL query would succeed.
        if submission is None and airtime_ms <= 0:
            return -6
        trigger = trigger if trigger is not None else trigger_packet.get()
        async def transmit():
            async with self._native_tx_lock:
                if trigger is not None and not permits_packet_tx(trigger, self._radio_config):
                    return -3
                from src.radio.additional_regions import POWER_CEILINGS_DBM, validate_tx_power
                if self._radio_config and self._radio_config.region in POWER_CEILINGS_DBM:
                    try:
                        validate_tx_power(self._radio_config.region, packet.rf_power)
                    except ValueError as exc:
                        logger.warning("Native TX rejected: %s", exc)
                        return -4
                # Recheck after queueing: another sender may consume the budget.
                if submission is not None:
                    if submission.cancelled.is_set() or not submission.permitted():
                        return -1
                elif self._duty and not self._duty.check_budget(airtime_ms):
                    return -2
                try:
                    def send_if_current():
                        if trigger is not None and not permits_packet_tx(trigger, self._radio_config):
                            return -3
                        if submission is not None:
                            # Keep raw HAL timing for the initial FREE guard and timeout.
                            return self._wrapper.send(
                                packet,
                                before_submit=lambda ms: submission(duty_airtime_ms(packet, ms)),
                            )
                        return self._wrapper.send(packet)
                    code = await asyncio.to_thread(send_if_current)
                except Exception:
                    logger.exception("Native send failed")
                    code = -1
                # Failed completion can still have occupied airtime. Reserve it
                # conservatively; a retry must not reset the duty-cycle budget.
                if submission is not None:
                    if submission.airtime_ms:
                        submission.duty.record_tx(submission.airtime_ms)
                elif self._duty and code != -3:
                    self._duty.record_tx(airtime_ms)
                return code

        task = asyncio.create_task(transmit())
        self._native_send_tasks.add(task)
        task.add_done_callback(self._native_send_tasks.discard)
        # HTTP cancellation must not release TX ownership or skip accounting.
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if submission is not None:
                submission.cancelled.set()
            raise

    async def _send_built_packet(
        self, packet_bytes: bytes, packet_id: int, *, label: str
    ) -> SendResult:
        tx_pkt = self._build_hal_packet(packet_bytes)
        airtime_ms = await self._get_airtime(tx_pkt)

        if self._duty and not self._duty.check_budget(airtime_ms):
            return SendResult(
                success=False,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                error="Duty cycle limit reached",
                airtime_ms=airtime_ms,
            )

        result_code = await self._send_native(tx_pkt, airtime_ms)
        if result_code == 0:
            logger.info("TX %s OK: id=%08x airtime=%dms", label, packet_id, airtime_ms)
            return SendResult(
                success=True,
                protocol="meshtastic",
                packet_id=f"{packet_id:08x}",
                timestamp=time.time(),
                airtime_ms=airtime_ms,
            )
        return SendResult(
            success=False,
            protocol="meshtastic",
            packet_id=f"{packet_id:08x}",
            error=self._native_send_error(result_code),
        )

    async def send_raw_relay(
        self, raw_radio_bytes: bytes, *, original=None
    ) -> SendResult:
        """Forward a Meshtastic frame with one fewer hop remaining.

        Stamp this node as the latest relay while preserving the source,
        packet ID, channel, next hop and encrypted payload.

        Used by RelayManager when the onboard SX1302 is available;
        replaces the legacy USB-companion ``MeshtasticTransmitter``
        path which had to rewrite the source identity.
        """
        if original is None or not permits_packet_tx(original, self._radio_config):
            return SendResult(success=False, protocol="meshtastic", error="Receive provenance required")
        if not self.meshtastic_enabled:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="Meshtastic TX not available",
            )

        if len(raw_radio_bytes) < 16:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="Packet too short (need full 16-byte header)",
            )

        flags = raw_radio_bytes[12]
        hop_limit = flags & 0x07
        if hop_limit == 0:
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="Packet has no hops remaining",
            )

        new_flags = (flags & ~0x07) | (hop_limit - 1)
        new_packet = bytearray(raw_radio_bytes)
        new_packet[12] = new_flags
        new_packet[15] = transmitter_marker(self.source_node_id)
        new_packet_bytes = bytes(new_packet)

        tx_pkt = self._build_hal_packet(new_packet_bytes)
        airtime_ms = await self._get_airtime(tx_pkt)

        if self._duty and not self._duty.check_budget(airtime_ms):
            return SendResult(
                success=False,
                protocol="meshtastic",
                error="Duty cycle limit reached",
                airtime_ms=airtime_ms,
            )

        logger.info(
            "Relay TX (native): hops %d -> %d, size=%d, airtime=%dms",
            hop_limit, hop_limit - 1, len(new_packet_bytes), airtime_ms,
        )

        result_code = await self._send_native(tx_pkt, airtime_ms, trigger=original)
        if result_code == 0:
            return SendResult(
                success=True,
                protocol="meshtastic",
                timestamp=time.time(),
                airtime_ms=airtime_ms,
            )

        return SendResult(
            success=False,
            protocol="meshtastic",
            error=self._native_send_error(result_code),
            airtime_ms=airtime_ms,
        )

    async def _send_meshcore(
        self, text: str, destination: int | str, channel: int
    ) -> SendResult:
        """Send a message through the MeshCore companion."""
        if not self.meshcore_enabled:
            return SendResult(
                success=False,
                protocol="meshcore",
                error="MeshCore companion not connected",
            )

        is_broadcast = (
            destination == 0
            or destination == BROADCAST_ADDR_MC
            or str(destination).lower() in ("broadcast", "ffff", "0")
        )

        if is_broadcast:
            mc_result = await self._meshcore_tx.send_channel_message(
                channel, text
            )
        else:
            mc_result = await self._meshcore_tx.send_direct_message(
                destination, text
            )

        return SendResult(
            success=mc_result.success,
            protocol="meshcore",
            packet_id=mc_result.packet_id,
            heard_repeats=mc_result.heard_repeats,
            status=mc_result.status,
            timestamp=time.time(),
            error=mc_result.error,
        )

    def _get_builder(self):
        """Lazy-load the Meshtastic packet builder."""
        if self._builder is not None:
            return self._builder
        try:
            from src.transmit.meshtastic_builder import (
                MeshtasticPacketBuilder,
            )
            self._builder = MeshtasticPacketBuilder(self._crypto)
            return self._builder
        except Exception:
            logger.exception("Failed to load MeshtasticPacketBuilder")
            return None

    def _build_hal_packet(self, packet_bytes: bytes):
        """Populate a LgwPktTxS struct from raw packet bytes."""
        from src.hal.sx1302_types import LgwPktTxS
        from src.hal.sx1302_wrapper import (
            BW_KHZ_TO_HAL,
            BW_250KHZ,
            MOD_LORA,
            TX_MODE_IMMEDIATE,
        )

        radio = self._radio_config
        tx_pkt = LgwPktTxS()
        tx_pkt.freq_hz = (
            int(radio.frequency_mhz * 1_000_000) if radio else 906_875_000
        )
        tx_pkt.tx_mode = TX_MODE_IMMEDIATE
        tx_pkt.count_us = 0
        tx_pkt.rf_chain = 0
        tx_pkt.rf_power = self._config.tx_power_dbm
        tx_pkt.modulation = MOD_LORA
        tx_pkt.freq_offset = 0
        bw_khz = int(radio.bandwidth_khz) if radio else 250
        tx_pkt.bandwidth = BW_KHZ_TO_HAL.get(bw_khz, BW_250KHZ)
        tx_pkt.datarate = radio.spreading_factor if radio else 11
        tx_pkt.coderate = self._resolve_coderate(
            radio.coding_rate if radio else "4/8"
        )
        tx_pkt.invert_pol = False
        tx_pkt.f_dev = 0
        tx_pkt.preamble = 16
        tx_pkt.no_crc = False
        tx_pkt.no_header = False
        tx_pkt.size = len(packet_bytes)

        for i, b in enumerate(packet_bytes[:256]):
            tx_pkt.payload[i] = b

        return tx_pkt

    async def _get_airtime(self, tx_pkt) -> int:
        """Use the encoded frame for both preflight and rolling duty accounting."""
        try:
            hal_ms = await asyncio.to_thread(self._wrapper.get_time_on_air, tx_pkt)
        except Exception:
            logger.exception("Cannot determine native TX airtime")
            return 0
        return duty_airtime_ms(tx_pkt, hal_ms)

    def _next_packet_id(self) -> int:
        self._packet_counter = (self._packet_counter + 1) & 0xFFFFFFFF
        return self._packet_counter

    def _resolve_node_id(self) -> int:
        """Resolve the 4-byte Meshtastic source node ID.

        Priority:
          1. ``transmit.node_id`` from config (user override).
          2. Deterministic derivation from ``device.device_id`` so the
             ID stays the same across service restarts.
          3. CSPRNG fallback (rare: only legacy installs that never ran
             the wizard and have no device_id).
        """
        configured = self._config.node_id if self._config is not None else None
        if configured is not None and configured not in RESERVED_NODE_IDS:
            self._node_id_source = "config"
            logger.info(
                "source_node_id=0x%08x (source: config)", configured
            )
            return configured

        if self._device_id:
            value = self._derive_node_id(self._device_id)
            self._node_id_source = "derived"
            logger.info(
                "source_node_id=0x%08x (source: device_id, "
                "stable across restarts)",
                value,
            )
            return value

        value = self._random_non_reserved()
        self._node_id_source = "random"
        logger.warning(
            "source_node_id=0x%08x (source: RANDOM, will change on every "
            "restart). Set transmit.node_id in local.yaml or run "
            "`meshpoint setup` for a stable identity.",
            value,
        )
        return value

    def _persist_derived_node_id_if_needed(self) -> None:
        """Write the auto-derived node_id back to local.yaml so the dashboard
        and runtime stay in sync.

        Only fires when the source is ``derived`` (auto-computed from
        device_id). Pinned values are already on disk; ``random`` is a
        transient warning state we deliberately don't lock in.
        """
        if self._node_id_source != "derived":
            return
        try:
            from src.config import save_section_to_yaml
            save_section_to_yaml("transmit", {"node_id": self._source_node_id})
            logger.info(
                "Persisted auto-derived node_id=0x%08x to local.yaml",
                self._source_node_id,
            )
            if self._config is not None:
                self._config.node_id = self._source_node_id
            self._node_id_source = "config"
        except Exception as exc:
            logger.warning(
                "Could not persist auto-derived node_id (continuing with "
                "in-memory value): %s",
                exc,
            )

    @staticmethod
    def _derive_node_id(device_id: str) -> int:
        """Derive a 32-bit node_id from device_id, skipping reserved values."""
        digest = hashlib.sha256(device_id.encode("utf-8")).digest()
        for offset in range(0, 28, 4):
            value = int.from_bytes(digest[offset:offset + 4], "big")
            if value not in RESERVED_NODE_IDS:
                return value
        raise RuntimeError(
            "sha256 produced 7 reserved values in a row for device_id"
        )

    @staticmethod
    def _random_non_reserved() -> int:
        """Cryptographically random 32-bit node_id avoiding reserved values."""
        while True:
            value = secrets.randbits(32)
            if value not in RESERVED_NODE_IDS:
                return value

    async def _resolve_serial_send_source(self, dest_int: int):
        """USB stick that last heard *dest_int*, if any and still connected.

        Credit: javastraat/meshpoint ``f6b2bcd``.
        """
        if not self._node_repo or not self._serial_sources:
            return None
        try:
            lookup_id = f"{dest_int:08x}"
            source_name = await self._node_repo.get_latest_capture_source(
                lookup_id
            )
        except Exception:
            logger.debug("Serial send-source lookup failed", exc_info=True)
            return None
        if not source_name:
            return None
        for src in self._serial_sources:
            if src.name == source_name and getattr(src, "connected", False):
                return src
        return None

    def _channel_name_for_index(self, channel: int) -> str:
        """Meshpoint channel name for a dashboard channel index.

        Used to map to a USB stick's independently numbered channel table.
        Credit: javastraat/meshpoint ``55950c8``.
        """
        if channel != 0:
            return self._secondary_channel(channel)[0]
        return self._primary_channel_name or self._get_preset_name()

    def _secondary_channel(self, channel: int) -> tuple[str, bytes]:
        slots = list(self._crypto._keys.items()) if self._crypto is not None else []
        if not 1 <= channel <= len(slots):
            raise ValueError(f"Unknown Meshtastic channel {channel}")
        name, key = slots[channel - 1]
        if key is None:
            raise ValueError(f"Channel {name!r} unavailable: correct its Base64 PSK")
        return name, key

    def _resolve_channel(self, channel: int) -> tuple[int, bytes | None]:
        """Resolve channel index to (hash, encryption_key).

        Returns the correct hash and key for the given channel so TX
        packets are encrypted with the right PSK.
        """
        if channel != 0:
            name, key = self._secondary_channel(channel)
            return self._crypto.compute_channel_hash(name, key), key

        if self._crypto is None:
            return 0x08, None
        keys = self._crypto.get_all_keys()
        if not keys or keys[0] is None:
            return 0x08, None
        return self._crypto.compute_channel_hash(self._primary_channel_name, keys[0]), keys[0]

    @staticmethod
    def _build_traceroute_reply_data(
        original, rx_snr: float | None
    ) -> tuple[list[int], list[int], list[int], list[int]]:
        """Build RouteDiscovery fields like Meshtastic firmware at the destination.

        Relays append node ids plus SNR on the way in. The target only appends the
        final-hop SNR (SNRonly) and does not add itself to ``route``. Meshtastic 2.5+
        also expects ``route_back`` / ``snr_back`` on the response.
        """
        payload = original.decoded_payload or {}
        route_nodes: list[int] = []
        for node_hex in payload.get("route") or []:
            try:
                route_nodes.append(int(node_hex, 16))
            except (TypeError, ValueError):
                continue

        snr_towards: list[int] = []
        for val in payload.get("snr_towards") or []:
            try:
                snr_towards.append(int(val))
            except (TypeError, ValueError):
                continue

        encoded_snr: int | None = None
        if rx_snr is not None:
            encoded_snr = int(round(float(rx_snr) * 4))

        if encoded_snr is not None:
            snr_towards.append(encoded_snr)

        # The return path is populated by relays and the requester on RX.
        route_back: list[int] = []
        snr_back: list[int] = []

        return route_nodes, snr_towards, route_back, snr_back

    def _resolve_channel_by_hash(self, channel_hash: int) -> tuple[int, bytes | None]:
        """Resolve encryption key from a captured on-air channel hash."""
        if self._crypto is None:
            return channel_hash, None
        try:
            primary_name = self._primary_channel_name
            all_keys = self._crypto.get_all_keys()
            if all_keys and all_keys[0] is not None:
                primary_hash = self._crypto.compute_channel_hash(
                    primary_name, all_keys[0]
                )
                if primary_hash == channel_hash:
                    return channel_hash, all_keys[0]
            for ch_name, key in self._crypto._keys.items():
                if key is not None and self._crypto.compute_channel_hash(ch_name, key) == channel_hash:
                    return channel_hash, key
            # An unknown hash could belong to an unavailable private slot.
            # A PKI reply (hash zero) is independently gated on a peer key.
            if channel_hash and None in self._crypto._keys.values():
                return channel_hash, None
            if all_keys:
                return channel_hash, all_keys[0]
        except Exception:
            logger.debug("Channel-by-hash lookup failed", exc_info=True)
        return channel_hash, None

    def _get_preset_name(self) -> str:
        """Derive the Meshtastic modem preset display name from radio params."""
        if not self._radio_config:
            return "LongFast"
        sf = self._radio_config.spreading_factor
        bw = int(self._radio_config.bandwidth_khz)
        return PRESET_DISPLAY_NAMES.get((sf, bw), "Custom")

    @staticmethod
    def _resolve_destination(
        destination: int | str, protocol: Protocol
    ) -> int:
        if isinstance(destination, str):
            dest_lower = destination.lower()
            if dest_lower in ("broadcast", "all", "ffff", "ffffffff", "0"):
                return BROADCAST_ADDR_MT
            raw = destination.lstrip("!")
            try:
                return int(raw, 16)
            except ValueError:
                return BROADCAST_ADDR_MT
        if destination == 0:
            return BROADCAST_ADDR_MT
        return destination

    @staticmethod
    def _resolve_coderate(coding_rate: str) -> int:
        """Map coding rate string to HAL constant."""
        rate_map = {
            "4/5": 0x01,
            "4/6": 0x02,
            "4/7": 0x03,
            "4/8": 0x04,
        }
        return rate_map.get(coding_rate, 0x01)
