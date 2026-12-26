from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Callable, Optional

from src.analytics.stats_reporter import StatsReporter
from src.capture.capture_coordinator import CaptureCoordinator
from src.config import AppConfig, MqttConfig
from src.decode.crypto_service import CryptoService
from src.decode.packet_router import PacketRouter
from src.decode.portnum_handlers import is_private_app
from src.hal.location import LocationSource, build_location_source
from src.log_format import CYAN, DIM, GREEN, RESET
from src.models.packet import Packet, Protocol, RawCapture
from src.platform_guards import is_node_platform
from src.radio.presets import MODEM_PRESETS, REGION_DEFAULTS, preset_from_params
from src.radio.receive_policy import permits_packet_tx
from src.relay.map_report import MapReportData
from src.relay.meshtastic_transmitter import MeshtasticTransmitter
from src.relay.mqtt_publisher import MqttPublisher
from src.relay.relay_manager import RelayManager
from src.storage.database import DatabaseManager
from src.storage.node_repository import NodeRepository
from src.storage.packet_repository import PacketRepository
from src.storage.telemetry_repository import TelemetryRepository
from src.transmit.private_app import private_app_slot

logger = logging.getLogger(__name__)

_SOURCE_LABELS = {
    "concentrator": "concentrator (8-ch SX1302)",
    "serial": "serial radio",
    "meshcore_usb": "MeshCore USB node",
    "mock": "mock source",
}


def resolve_mesh_node_id(config: AppConfig) -> int | None:
    from src.transmit.tx_service import TxService

    configured = config.transmit.node_id
    if configured is not None:
        return configured
    device_id = (config.device.device_id or "").strip()
    if not device_id:
        return None
    try:
        return TxService._derive_node_id(device_id)
    except RuntimeError:
        return None


class PipelineCoordinator:
    """Wires the full capture -> decode -> store -> broadcast pipeline."""

    def set_gateway_node_id(self, node_id: int) -> None:
        """Use the same resolved identity as the gateway decoder and transmitter."""
        self._gateway_node_id = f"{node_id:08x}" if 0 < node_id < 0xffffffff else None

    def local_meshtastic_id(self) -> str | None:
        if not is_node_platform(self._config):
            return self._gateway_node_id
        # The daemon handshake can finish after startup or change on reconnect.
        for source in self._capture._sources:
            if source.name == "meshtasticd":
                return self._normalize_node_id(source.local_node_id_hex)
        return None

    @staticmethod
    def _normalize_node_id(value: str | None) -> str | None:
        raw = (value or "").lower().removeprefix("!")
        if not re.fullmatch(r"[0-9a-f]{1,8}", raw):
            return None
        normalized = raw.zfill(8)
        return normalized if normalized not in ("00000000", "ffffffff") else None

    def __init__(self, config: AppConfig):
        self._config = config
        self._gateway_node_id: str | None = None
        if not is_node_platform(config):
            self.set_gateway_node_id(resolve_mesh_node_id(config) or 0)

        self._db = DatabaseManager(config.storage.database_path)
        self._crypto = CryptoService(config.meshtastic.default_key_b64)
        self._crypto.primary_channel_name = config.meshtastic.primary_channel_name
        self._router = PacketRouter(self._crypto)
        self._capture = CaptureCoordinator()
        relay_cfg = config.relay
        self._relay = RelayManager(
            enabled=relay_cfg.enabled,
            max_relay_per_minute=relay_cfg.max_relay_per_minute,
            burst_size=relay_cfg.burst_size,
            min_relay_rssi=relay_cfg.min_relay_rssi,
            max_relay_rssi=relay_cfg.max_relay_rssi,
        )
        self._transmitter: Optional[MeshtasticTransmitter] = None
        self._mqtt: Optional[MqttPublisher] = None
        self._mqtt_secondary: Optional[MqttPublisher] = None
        self._stats_reporter = StatsReporter()
        self._location_source: LocationSource = build_location_source(
            config.location, config.device
        )

        self._node_repo: Optional[NodeRepository] = None
        self._packet_repo: Optional[PacketRepository] = None
        self._telemetry_repo: Optional[TelemetryRepository] = None

        self._last_node_update: dict[str, Any] = {}
        self.nodeinfo_exchange_service = None
        self._on_packet_callbacks: list[Callable[[Packet], None]] = []
        self.private_app_rx: Callable[[Packet], None] | None = None
        self._on_location_callbacks: list[
            Callable[[Optional[float], Optional[float], Optional[float]], None]
        ] = []
        self._running = False
        self._pipeline_task: Optional[asyncio.Task] = None
        self._cleanup_task: Optional[asyncio.Task] = None
        self._location_refresh_task: Optional[asyncio.Task] = None
        self._map_report_task: Optional[asyncio.Task] = None
        self._last_live_lat: Optional[float] = None
        self._last_live_lon: Optional[float] = None
        self._last_live_alt: Optional[float] = None

    @property
    def database(self) -> DatabaseManager:
        return self._db

    @property
    def node_repo(self) -> NodeRepository:
        if self._node_repo is None:
            raise RuntimeError("Pipeline not started")
        return self._node_repo

    @property
    def packet_repo(self) -> PacketRepository:
        if self._packet_repo is None:
            raise RuntimeError("Pipeline not started")
        return self._packet_repo

    @property
    def telemetry_repo(self) -> TelemetryRepository:
        if self._telemetry_repo is None:
            raise RuntimeError("Pipeline not started")
        return self._telemetry_repo

    @property
    def capture_coordinator(self) -> CaptureCoordinator:
        return self._capture

    @property
    def relay_manager(self) -> RelayManager:
        return self._relay

    @property
    def stats_reporter(self) -> StatsReporter:
        return self._stats_reporter

    @property
    def location_source(self) -> LocationSource:
        """Live GPS source. Always present (defaults to ``StaticSource``)."""
        return self._location_source

    @property
    def mqtt_publisher(self) -> Optional[MqttPublisher]:
        return self._mqtt

    @property
    def mqtt_secondary_publisher(self) -> Optional[MqttPublisher]:
        return self._mqtt_secondary

    def on_packet(self, callback: Callable[[Packet], None]) -> None:
        """Register a callback invoked for each decoded packet."""
        self._on_packet_callbacks.append(callback)

    def on_location_update(
        self,
        callback: Callable[[Optional[float], Optional[float], Optional[float]], None],
    ) -> None:
        """Register a callback fired when a live GPS source publishes a new fix.

        ``device.{latitude,longitude,altitude}`` (the Meshradar pin) is never
        mutated. Callbacks receive live fix coordinates only.
        """
        self._on_location_callbacks.append(callback)

    async def start(self) -> None:
        await self._db.connect()
        self._node_repo = NodeRepository(self._db, self.local_meshtastic_id)
        self._packet_repo = PacketRepository(self._db)
        self._telemetry_repo = TelemetryRepository(self._db)

        self._setup_channel_keys()
        self._setup_relay_transmitter()
        self._setup_mqtt()
        self._setup_location_banner()
        await self._location_source.start()
        await self._capture.start()

        self._running = True
        self._pipeline_task = asyncio.create_task(
            self._run_pipeline(), name="pipeline"
        )
        self._cleanup_task = asyncio.create_task(
            self._cleanup_loop(), name="db-cleanup"
        )
        self._location_refresh_task = asyncio.create_task(
            self._location_refresh_loop(), name="location-refresh"
        )
        if self._config.mqtt.map_reporting_enabled and self._mqtt:
            self._map_report_task = asyncio.create_task(
                self._map_report_loop(), name="mqtt-map-report"
            )
        registered = [src.name for src in self._capture._sources]
        sources = ", ".join(
            _SOURCE_LABELS.get(s, s) for s in registered
        ) or "none"
        logger.info(
            f" {CYAN}--{RESET} {GREEN}PIPELINE{RESET}  started  "
            f"{DIM}sources: {sources}{RESET}"
        )

    async def stop(self) -> None:
        self._running = False
        await self._capture.stop()
        for task in (
            self._pipeline_task,
            self._cleanup_task,
            self._location_refresh_task,
            self._map_report_task,
        ):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await self._location_source.stop()
        if self._transmitter:
            self._transmitter.disconnect()
        await asyncio.gather(
            self._stop_mqtt(self._mqtt),
            self._stop_mqtt(self._mqtt_secondary),
        )
        await self._db.disconnect()
        logger.info(
            f" {CYAN}--{RESET} {DIM}PIPELINE{RESET}  stopped"
        )

    async def _cleanup_loop(self) -> None:
        """Periodically prune old packets and telemetry to bound DB growth."""
        interval = self._config.storage.cleanup_interval_seconds
        max_packets = self._config.storage.max_packets_retained
        max_telemetry = self._config.storage.max_telemetry_retained
        try:
            while self._running:
                await asyncio.sleep(interval)
                removed = await self._packet_repo.cleanup_old(max_packets)
                if removed:
                    logger.info(
                        f" {CYAN}--{RESET} {DIM}CLEANUP{RESET}  "
                        f"pruned {removed} old packets  "
                        f"{DIM}(max {max_packets}){RESET}"
                    )
                removed_telemetry = await self._telemetry_repo.cleanup_old(
                    max_telemetry
                )
                if removed_telemetry:
                    logger.info(
                        f" {CYAN}--{RESET} {DIM}CLEANUP{RESET}  "
                        f"pruned {removed_telemetry} old telemetry rows  "
                        f"{DIM}(max {max_telemetry}){RESET}"
                    )
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Cleanup loop error")

    async def _location_refresh_loop(self) -> None:
        """Periodically pull the latest fix from the active location source.

        Live sources (gpsd/uart) notify listeners when the fix changes.
        ``device.{latitude,longitude,altitude}`` stays the registered Meshradar
        pin and is not overwritten here.
        """
        interval = max(1, self._config.location.update_interval_seconds)
        try:
            while self._running:
                await asyncio.sleep(interval)
                self._apply_latest_location_fix()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Location refresh loop error")

    def _apply_latest_location_fix(self) -> None:
        if self._location_source.source_name == "static":
            return

        status = self._location_source.get_status()
        if not status.available or status.fix is None:
            return
        if not status.fix.has_position:
            return

        lat = status.fix.latitude
        lon = status.fix.longitude
        alt = status.fix.altitude_m

        if (
            self._last_live_lat == lat
            and self._last_live_lon == lon
            and self._last_live_alt == alt
        ):
            return

        self._last_live_lat = lat
        self._last_live_lon = lon
        self._last_live_alt = alt

        for cb in self._on_location_callbacks:
            try:
                cb(lat, lon, alt)
            except Exception:
                logger.exception("Location update callback failed")

    async def _map_report_loop(self) -> None:
        """Publish immediately when connected, then at most once per configured interval (min 3600s)."""
        configured = int(self._config.mqtt.map_report_interval_seconds or 3600)
        interval = max(3600, configured)
        retry = min(300, interval)
        if configured < 3600:
            logger.warning(
                "mqtt.map_report_interval_seconds=%d is below the "
                "Meshtastic minimum; using 3600",
                configured,
            )

        try:
            while self._running:
                if self._mqtt and self._mqtt.connected:
                    published = await self._publish_map_report()
                    await asyncio.sleep(interval if published else retry)
                else:
                    await asyncio.sleep(5)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("MQTT map report loop crashed")

    async def _publish_map_report(self) -> bool:
        mqtt = self._mqtt
        node_id = self._config.transmit.node_id
        latitude = self._config.device.latitude
        longitude = self._config.device.longitude
        if not mqtt or node_id is None:
            logger.warning(
                "MQTT map report skipped: transmit.node_id is not configured"
            )
            return False
        if (
            latitude is None
            or longitude is None
            or (latitude == 0 and longitude == 0)
        ):
            logger.warning(
                "MQTT map report skipped: device latitude/longitude unavailable"
            )
            return False

        radio = self._config.radio
        preset_name = preset_from_params(
            radio.spreading_factor,
            radio.bandwidth_khz,
            radio.coding_rate,
        ) or "LONG_FAST"
        preset = MODEM_PRESETS.get(preset_name)
        expected_name = preset.display_name if preset else "LongFast"
        expected_frequency = REGION_DEFAULTS.get(
            radio.region, {}
        ).get("frequency_mhz")
        primary_channel = (
            self._config.meshtastic.primary_channel_name or expected_name
        )
        has_default_channel = (
            self._config.meshtastic.default_key_b64 == "AQ=="
            and primary_channel.lower() == expected_name.lower()
            and expected_frequency is not None
            and radio.frequency_mhz is not None
            and abs(float(radio.frequency_mhz) - expected_frequency) < 0.0001
        )
        online_nodes = await self.node_repo.get_active_count(
            hours=2, protocol="meshtastic"
        )
        report = MapReportData(
            node_id=node_id,
            long_name=self._config.transmit.long_name,
            short_name=self._config.transmit.short_name,
            latitude=latitude,
            longitude=longitude,
            altitude=self._config.device.altitude,
            firmware_version=self._config.device.firmware_version,
            region=radio.region,
            modem_preset=preset_name,
            primary_channel_name=primary_channel,
            has_default_channel=has_default_channel,
            num_online_local_nodes=online_nodes,
            position_precision=self._config.mqtt.map_report_position_precision,
        )
        return mqtt.publish_map_report(report)

    async def _run_pipeline(self) -> None:
        try:
            async for raw_capture in self._capture.packets():
                if not self._running:
                    break
                await self._process_capture(raw_capture)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Pipeline error")

    async def _process_capture(self, raw: RawCapture) -> None:
        if raw.capture_source == "concentrator":
            if not permits_packet_tx(raw):
                # The shared decoder can learn node keys. Passive networks must not
                # mutate that state, even before callbacks and exports are considered.
                return
        # Match bare "meshcore_usb" and labelled forms (meshcore_usb_868, …)
        # so Wave B multi-companion tags still hit the event adapter.
        if self._is_meshcore_usb_capture(raw.capture_source):
            packet = self._adapt_meshcore_usb(raw)
        elif raw.meshtastic_api_packet is not None:
            packet = self._router.decode_meshtastic_api(
                raw.meshtastic_api_packet, signal=raw.signal
            )
        else:
            packet = self._router.decode(
                raw.payload,
                signal=raw.signal,
                protocol_hint=raw.protocol_hint,
                pre_decoded=raw.pre_decoded,
            )
        if packet is None:
            return

        packet.capture_source = raw.capture_source
        packet.receive_origin = raw.receive_origin
        if raw.capture_source == "concentrator":
            if not permits_packet_tx(packet):
                # Per-listener counters remain local to the capture source. Do not feed
                # these observations into main-network node state, callbacks or exports.
                return
        if is_private_app(packet):
            # Never let a missing, disabled or failed handler fall through to
            # storage, general packet observers, upstream, or either broker.
            local = self.local_meshtastic_id()
            if local and packet.destination_id == local:
                self._deliver_private_app(packet, raw, local)
            elif local:
                # Preserve the existing relay decision for nonlocal traffic.
                packet.raw_app_payload = None
                await self._relay.process_packet(packet)
            return
        await self._store_packet(packet)
        self._notify_callbacks(packet)
        await self._relay.process_packet(packet)
        self._publish_mqtt(packet)
        self._record_stats(packet)

    def _deliver_private_app(self, packet: Packet, raw: RawCapture, local: str) -> None:
        # No await between native slot selection and dispatch. Serial and API
        # packets can carry a stick-local slot or a reconstructed radio header.
        callback = self.private_app_rx
        if (callback is None or raw.capture_source != "concentrator"
                or raw.pre_decoded is not None or raw.meshtastic_api_packet is not None
                or packet.via_mqtt or not packet.decrypted or not packet.raw_app_payload
                or not packet.private_app_slot_verified or packet.matched_channel_index is None
                or self._normalize_node_id(packet.source_id) in (None, local)
                or not permits_packet_tx(packet, self._config.radio)):
            return
        # The private hook additionally rejects keys aliased across named slots.
        slot = private_app_slot(self._crypto, packet.matched_channel_index)
        if slot is None or self._crypto.compute_channel_hash(*slot) != packet.channel_hash:
            return
        try:
            callback(packet)
        except Exception:
            # Plugin exception text can contain private payloads.
            logger.warning("Private application receiver failed")

    @staticmethod
    def _is_meshcore_usb_capture(source: str) -> bool:
        return source == "meshcore_usb" or source.startswith("meshcore_usb_")

    @staticmethod
    def _adapt_meshcore_usb(raw: RawCapture) -> Optional[Packet]:
        from src.decode.meshcore_event_adapter import adapt_event
        return adapt_event(raw.payload, signal=raw.signal)

    async def _store_packet(self, packet: Packet) -> None:
        try:
            await self._packet_repo.insert(packet)
            # Keep the raw observation and downstream callbacks. A rebroadcast
            # is not a remote peer or a sample of a remote peer's telemetry.
            if packet.protocol == Protocol.MESHTASTIC:
                local = self.local_meshtastic_id()
                if local and self._normalize_node_id(packet.source_id) == local:
                    return
            await self._update_node(packet)
            await self._store_telemetry(packet)
        except Exception:
            logger.exception("Failed to store packet %s", packet.packet_id)

    async def _update_node(self, packet: Packet) -> None:
        service = self.nodeinfo_exchange_service
        if service is not None and not service.nodeinfo_exchanges.observe(
                packet, service.source_node_id, self._crypto):
            packet.nodeinfo_metadata_accepted = False
            return
        decoder = (
            self._router.meshtastic_decoder
            if packet.protocol == Protocol.MESHTASTIC
            else self._router.meshcore_decoder
        )
        node_update = decoder.extract_node_update(packet)
        if node_update:
            await self._node_repo.upsert(node_update)
            self._last_node_update[node_update.node_id] = node_update
            # A key-only MeshCore advert must not replace contact-enriched
            # coordinates in the heartbeat with an incomplete event snapshot.
            reported_node = node_update
            if packet.protocol == Protocol.MESHCORE:
                reported_node = await self._node_repo.get_by_id(node_update.node_id)
            if reported_node is not None:
                self._stats_reporter.record_node(reported_node.to_dict())
            if node_update.public_key:
                try:
                    node_int = int(node_update.node_id, 16)
                    new_key = bytes.fromhex(node_update.public_key)
                    prior = self._crypto.lookup_public_key(node_int)
                    self._crypto.register_public_key(node_int, new_key)
                    if prior != new_key:
                        logger.info(
                            "Updated peer PKI public_key for %s",
                            node_update.node_id,
                        )
                except ValueError:
                    logger.debug(
                        "Ignoring invalid public_key for node %s",
                        node_update.node_id,
                    )
        elif packet.source_id:
            await self._node_repo.increment_packet_count(packet.source_id)

    async def _store_telemetry(self, packet: Packet) -> None:
        decoder = (
            self._router.meshtastic_decoder
            if packet.protocol == Protocol.MESHTASTIC
            else self._router.meshcore_decoder
        )
        telemetry = decoder.extract_telemetry(packet)
        if telemetry:
            await self._telemetry_repo.insert(telemetry)

    def _record_stats(self, packet: Packet) -> None:
        """Feed the StatsReporter with packet metrics for heartbeat reporting."""
        rssi = packet.signal.rssi if packet.signal else None
        snr = packet.signal.snr if packet.signal else None
        self._stats_reporter.record_packet(
            protocol=packet.protocol.value,
            packet_type=packet.packet_type.value,
            rssi=rssi,
            snr=snr,
            hop_start=packet.hop_start,
            hop_limit=packet.hop_limit,
        )

        if (
            packet.signal
            and packet.source_id
            and self._config.device.latitude is not None
            and self._config.device.longitude is not None
        ):
            node = self._last_node_update.get(packet.source_id)
            if node and node.has_position:
                self._stats_reporter.record_farthest_direct(
                    source_id=packet.source_id,
                    rssi=rssi,
                    device_lat=self._config.device.latitude,
                    device_lon=self._config.device.longitude,
                    node_lat=node.latitude,
                    node_lon=node.longitude,
                    hop_start=packet.hop_start,
                    hop_limit=packet.hop_limit,
                )

    def _notify_callbacks(self, packet: Packet) -> None:
        for callback in self._on_packet_callbacks:
            try:
                callback(packet)
            except Exception:
                logger.exception("Packet callback error")

    def _setup_relay_transmitter(self) -> None:
        if not self._config.relay.enabled:
            logger.info(
                f" {CYAN}--{RESET} {DIM}RELAY{RESET}    disabled"
            )
            return

        # Native onboard relay (preferred, identity-preserving) is
        # wired later in src/api/server.py once tx_service is built.
        # That registration replaces whatever this method binds, so
        # we only spin up the legacy USB-companion transmitter when
        # the user has explicitly configured ``relay.serial_port``
        # AND has not enabled native transmit.
        native_available = self._config.transmit.enabled
        legacy_configured = bool(self._config.relay.serial_port)

        if native_available:
            logger.info(
                f" {CYAN}--{RESET} {GREEN}RELAY{RESET}    "
                f"native onboard SX1302  "
                f"{DIM}max {self._config.relay.max_relay_per_minute}/min{RESET}"
            )
            return

        if not legacy_configured:
            logger.warning(
                "Relay enabled but no transmit backend available. "
                "Either set transmit.enabled=true to use the onboard "
                "SX1302 (preferred), or set relay.serial_port to a "
                "USB-attached Meshtastic radio."
            )
            return

        logger.warning(
            "Relay TX is using the LEGACY USB-companion path "
            "(transmit.enabled=false). The onboard SX1302 path is "
            "preferred: enable transmit in config/local.yaml to "
            "activate identity-preserving relay through the same "
            "radio that handles outbound messaging."
        )

        self._transmitter = MeshtasticTransmitter(self._config.relay)
        self._transmitter.connect()
        self._relay.set_transmit_function(self._transmitter.transmit)
        logger.info(
            f" {CYAN}--{RESET} {GREEN}RELAY{RESET}    "
            f"USB-companion ready  "
            f"{DIM}max {self._config.relay.max_relay_per_minute}/min{RESET}"
        )

    def _setup_mqtt(self) -> None:
        self._mqtt = self._start_mqtt(self._config.mqtt)
        self._mqtt_secondary = self._start_mqtt(self._config.mqtt_secondary, secondary=True)

    def _start_mqtt(
        self, config: MqttConfig, *, secondary: bool = False
    ) -> Optional[MqttPublisher]:
        label = "MQTT secondary" if secondary else "MQTT"
        if config.enabled is not True:
            logger.info(
                f" {CYAN}--{RESET} {DIM}{label}{RESET}     disabled"
            )
            return None
        try:
            publisher = MqttPublisher(
                config,
                self._config.device.device_name,
                channel_keys={
                    name: value for name, value in self._config.meshtastic.channel_keys.items()
                    if self._crypto.get_channel_key(name) is not None
                } or None,
                own_node_id=self._config.transmit.node_id,
                secondary=secondary,
            )
            if publisher.connect():
                logger.info(
                    f" {CYAN}--{RESET} {GREEN}{label}{RESET}     "
                    f"publisher loop started for {publisher.gateway_id}"
                )
                return publisher
            logger.warning("%s publisher failed to start", label)
        except Exception:
            logger.exception("%s setup failed", label)
        return None

    @staticmethod
    async def _stop_mqtt(publisher: Optional[MqttPublisher]) -> None:
        if publisher is None:
            return
        try:
            await asyncio.to_thread(publisher.disconnect)
        except Exception:
            logger.exception("MQTT disconnect failed")

    def _publish_mqtt(self, packet: Packet) -> None:
        for publisher in (self._mqtt, self._mqtt_secondary):
            if publisher:
                try:
                    publisher.publish(packet)
                except Exception:
                    logger.exception("MQTT publish error for packet %s", packet.packet_id)

    def _setup_channel_keys(self) -> None:
        for name, key in self._config.meshtastic.channel_keys.items():
            self._crypto.add_channel_key(name, key)
        for name, key in self._config.meshcore.channel_keys.items():
            self._crypto.add_meshcore_channel_key(name, key)

    def _setup_location_banner(self) -> None:
        """One-line startup banner matching the RELAY/MQTT/PIPELINE rows."""
        source_name = self._location_source.source_name
        if source_name == "gpsd":
            host = self._config.location.gpsd_host
            port = self._config.location.gpsd_port
            detail = f"gpsd @ {host}:{port}"
            color = GREEN
        elif source_name == "uart":
            detail = "on-board UART (placeholder, falls back to static)"
            color = DIM
        else:
            detail = "static config coordinates"
            color = DIM
        logger.info(
            f" {CYAN}--{RESET} {color}LOCATION{RESET} {detail}"
        )
