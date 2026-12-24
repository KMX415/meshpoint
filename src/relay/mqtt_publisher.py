"""MQTT publisher with two-gate privacy model.

Gate 1: mqtt.enabled must be true (off by default).
Gate 2: only packets from channels listed in publish_channels are published.

Only broadcasts are eligible. Other Meshtastic senders must opt in to MQTT
on every broker, including local brokers. A separate packet copy
applies location privacy before protobuf, JSON, or Home Assistant output.

Supports dual-protocol publishing (Meshtastic + MeshCore) with optional
JSON mirror for Home Assistant and Node-RED consumers.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from threading import Lock
from typing import Optional

from src.config import MqttConfig
from src.models.packet import Packet, PacketType, Protocol
from src.radio.receive_policy import permits_packet_tx
from src.relay.channel_resolver import ChannelResolver
from src.relay.mqtt_privacy import is_broadcast, prepare_packet
from src.relay.map_report import MapReportData, build_map_report_message
from src.relay.mqtt_formatter import (
    MeshCoreMqttFormatter,
    MeshtasticMqttFormatter,
    MqttMessage,
)

logger = logging.getLogger(__name__)

try:
    import paho.mqtt.client as paho_mqtt
    from paho.mqtt.client import CallbackAPIVersion
    PAHO_AVAILABLE = True
except ImportError:
    paho_mqtt = None
    CallbackAPIVersion = None
    PAHO_AVAILABLE = False


class MqttPublisher:
    """Publishes decoded packets to an MQTT broker.

    Enforces a two-gate safety model:
      1) MQTT must be explicitly enabled in config
      2) Only packets from whitelisted channels are published
    """

    def __init__(
        self,
        config: MqttConfig,
        device_name: str,
        channel_keys: Optional[dict[str, str]] = None,
        own_node_id: Optional[int] = None,
        *,
        secondary: bool = False,
    ):
        self._config = config
        self._secondary = secondary
        self._restart_required = False
        self._output_lock = Lock()
        self._own_node_id = own_node_id
        self._blocked_opt_out_count = 0
        self._last_opt_out_log_monotonic = None
        self._gateway_id = _resolve_gateway_id(config.gateway_id, device_name)
        self._client: Optional[paho_mqtt.Client] = None
        self._connected = False
        self._publish_count = 0
        self._blocked_destination_count = 0
        self._last_privacy_log_monotonic = None
        self._disconnect_count = 0
        self._retry_logged = False
        self._last_connect_rc: int | None = None
        self._last_disconnect_rc: int | None = None
        self._last_publish_monotonic: float | None = None
        self._last_map_report_monotonic: float | None = None
        self._connected_since_monotonic: float | None = None

        self._allowed_channels = set(
            ch.lower() for ch in config.publish_channels
        )

        self._channel_resolver = ChannelResolver(channel_keys=channel_keys)

        self._mt_formatter = MeshtasticMqttFormatter(
            topic_root=config.topic_root,
            region=config.region,
            gateway_id=self._gateway_id,
            location_precision="exact",  # One shared policy is applied before formatting.
            channel_resolver=self._channel_resolver,
        )
        self._mc_formatter = MeshCoreMqttFormatter(
            topic_root=config.topic_root,
            region=config.region,
            gateway_id=self._gateway_id,
            location_precision="exact",
        )
        self._ha_discovery: Optional[HomeAssistantDiscovery] = None
        self._topic_prefix = self._resolve_topic_prefix()

    @property
    def gateway_id(self) -> str:
        return self._gateway_id

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def publish_count(self) -> int:
        return self._publish_count

    def get_runtime_status(self) -> dict:
        """Live broker connection stats for the Configuration dashboard."""
        return {
            "connected": self._connected,
            "restart_required": self._restart_required,
            "publish_count": self._publish_count,
            "blocked_destination_count": self._blocked_destination_count,
            "blocked_opt_out_count": self._blocked_opt_out_count,
            "disconnect_count": self._disconnect_count,
            "last_connect_rc": self._last_connect_rc,
            "last_disconnect_rc": self._last_disconnect_rc,
            "last_publish_at": _iso_from_monotonic(self._last_publish_monotonic),
            "last_map_report_at": _iso_from_monotonic(
                self._last_map_report_monotonic
            ),
            "connected_since": _iso_from_monotonic(self._connected_since_monotonic),
            "topic_prefix": self._topic_prefix,
            "gateway_id": self._gateway_id,
            "broker_host": self._config.broker,
            "broker_port": self._config.port,
        }

    def connect(self) -> bool:
        """Start the MQTT loop. Only a successful CONNACK sets connected."""
        if self._restart_required or self._config.enabled is not True:
            return False
        if not PAHO_AVAILABLE:
            logger.error(
                "paho-mqtt not installed. Run: "
                "sudo /opt/meshpoint/venv/bin/pip install paho-mqtt"
            )
            return False

        try:
            session_id = f"meshpoint-{self._gateway_id[1:]}"
            # Two sessions may share a broker and gateway. Keep the primary's
            # existing client ID and never change the on-wire gateway identity.
            if self._secondary:
                session_id += "-2"
            self._client = paho_mqtt.Client(
                CallbackAPIVersion.VERSION1,
                client_id=session_id,
                protocol=paho_mqtt.MQTTv311,
            )
            self._client.on_connect = self._on_connect
            self._client.on_connect_fail = self._on_connect_fail
            self._client.on_disconnect = self._on_disconnect

            if self._config.username:
                self._client.username_pw_set(
                    self._config.username, self._config.password
                )

            if self._config.tls_enabled:
                ca_path = (self._config.tls_ca_cert or "").strip()
                if ca_path:
                    self._client.tls_set(ca_certs=ca_path)
                else:
                    self._client.tls_set()
                logger.info("MQTT TLS enabled for %s:%d", self._config.broker, self._config.port)

            # A blocking connect can fail before the retry loop exists at boot.
            # Let Paho own both the first attempt and subsequent reconnects.
            self._client.reconnect_delay_set(min_delay=1, max_delay=120)
            self._client.connect_async(
                self._config.broker, self._config.port, keepalive=60
            )
            rc = self._client.loop_start()
            if rc != paho_mqtt.MQTT_ERR_SUCCESS:
                logger.error("MQTT network loop failed to start (rc=%s)", rc)
                return False
            logger.info(
                "MQTT connecting to %s:%d as %s",
                self._config.broker, self._config.port, self._gateway_id,
            )
            logger.info(
                "MQTT topic prefix resolved: %s",
                self._topic_prefix,
            )
            return True
        except Exception:
            logger.exception("MQTT connection failed")
            return False

    def _mark_disconnected(self) -> None:
        self._connected = False
        self._connected_since_monotonic = None
        self._ha_discovery = None

    def pause_until_restart(self) -> None:
        """Stop all new publications before waiting for the old network loop to exit."""
        with self._output_lock:
            self._restart_required = True
            self._mark_disconnected()

    def disconnect(self) -> None:
        with self._output_lock:
            client, self._client = self._client, None
            self._mark_disconnected()
        # Never join the Paho callback thread while holding its output lock.
        if client:
            try:
                client.disconnect()
            finally:
                client.loop_stop()
            logger.info("MQTT disconnected")

    def publish(self, packet: Packet) -> bool:
        """Publish a packet if it passes the two-gate safety check."""
        if not self._connected or not permits_packet_tx(packet):
            return False

        if not self._passes_safety_gates(packet):
            return False

        packet = prepare_packet(packet, self._config.location_precision)
        with self._output_lock:
            if self._restart_required or not self._connected or not self._client:
                return False
            return self._publish_prepared(packet)

    def _publish_prepared(self, packet: Packet) -> bool:
        stream_enabled = self._config.publish_packets is True
        messages = self._format_packet(packet) if stream_enabled else []
        published = False
        for msg in messages:
            result = self._client.publish(msg.topic, msg.payload, qos=1)
            logger.debug("MQTT pub rc=%d topic=%s size=%d", result.rc, msg.topic, len(msg.payload))
            if result.rc == paho_mqtt.MQTT_ERR_SUCCESS:
                published = True

        discovery = self._ha_discovery
        if discovery and self._config.homeassistant_discovery is True:
            position = _reports_position(packet)
            has_state = position or packet.packet_type == PacketType.TELEMETRY
            # Withdrawing retained state is not a published packet, and must
            # still happen on a failed stream publish.
            if position and not (
                packet.decoded_payload and packet.decoded_payload.get("latitude") is not None
                and packet.decoded_payload.get("longitude") is not None
            ):
                discovery.clear_position(packet.source_id)
            elif published or (not stream_enabled and has_state):
                discovery.announce_node(packet)
                state_published = discovery.publish_state(packet)
                published = published or state_published

        if published:
            self._publish_count += 1
            self._last_publish_monotonic = time.monotonic()
            logger.debug("MQTT published %s (%s)", packet.packet_id, packet.packet_type.value)
        return published

    def publish_map_report(self, report: MapReportData) -> bool:
        """Publish this Meshpoint's opt-in, MQTT-only map report."""
        if self._secondary or not self._connected or self._config.enabled is not True:
            return False

        try:
            message = build_map_report_message(
                report,
                topic_root=self._config.topic_root,
                mqtt_region=self._config.region,
            )
            with self._output_lock:
                if self._restart_required or not self._connected or not self._client:
                    return False
                result = self._client.publish(
                    message.topic, message.payload, qos=1
                )
        except Exception:
            logger.exception("MQTT map report build/publish failed")
            return False

        if result.rc != 0:
            logger.warning("MQTT map report publish failed rc=%d", result.rc)
            return False

        self._publish_count += 1
        self._last_publish_monotonic = time.monotonic()
        self._last_map_report_monotonic = self._last_publish_monotonic
        logger.info(
            "MQTT map report published for !%08x to %s",
            report.node_id & 0xFFFFFFFF,
            message.topic,
        )
        return True

    def _passes_safety_gates(self, packet: Packet) -> bool:
        if packet.channel_unverified or self._config.enabled is not True:
            return False
        if not is_broadcast(packet):
            self._blocked_destination_count += 1
            now = time.monotonic()
            if self._last_privacy_log_monotonic is None or now - self._last_privacy_log_monotonic >= 60:
                logger.info(
                    "MQTT privacy: blocked direct-message or unrecognized destination "
                    "(%d total); broadcasts remain eligible",
                    self._blocked_destination_count,
                )
                self._last_privacy_log_monotonic = now
            return False
        if packet.packet_type == PacketType.ENCRYPTED:
            return False

        if not packet.decrypted and packet.encrypted_payload:
            return False

        if not self._sender_allows_mqtt(packet):
            return False

        channel_name = self._resolve_channel_name(packet)
        if channel_name.lower() not in self._allowed_channels:
            logger.debug(
                "MQTT gate 2 blocked: channel '%s' not in allowed list", channel_name
            )
            return False

        return True

    def _sender_allows_mqtt(self, packet: Packet) -> bool:
        """Require explicit Meshtastic consent from other nodes on every broker."""
        if packet.protocol != Protocol.MESHTASTIC:
            return True
        if self._is_own_packet(packet) or packet.ok_to_mqtt is True:
            return True
        self._blocked_opt_out_count += 1
        now = time.monotonic()
        if self._last_opt_out_log_monotonic is None or now - self._last_opt_out_log_monotonic >= 60:
            logger.info(
                "MQTT privacy: skipped packets whose sender did not opt in to MQTT (%d total)",
                self._blocked_opt_out_count,
            )
            self._last_opt_out_log_monotonic = now
        return False

    def _is_own_packet(self, packet: Packet) -> bool:
        if self._own_node_id is None or not isinstance(packet.source_id, str):
            return False
        try:
            return int(packet.source_id, 16) == (self._own_node_id & 0xFFFFFFFF)
        except ValueError:
            return False

    def _resolve_channel_name(self, packet: Packet) -> str:
        if packet.protocol == Protocol.MESHTASTIC and packet.remote_channel_name:
            return packet.remote_channel_name
        return self._channel_resolver.resolve(
            packet.channel_hash, packet.protocol
        )

    def _format_packet(self, packet: Packet) -> list[MqttMessage]:
        messages: list[MqttMessage] = []

        if packet.protocol == Protocol.MESHTASTIC:
            msg = self._mt_formatter.format(packet)
            if msg:
                messages.append(msg)
            if self._config.publish_json:
                json_msg = self._mt_formatter.format_json(packet)
                if json_msg:
                    messages.append(json_msg)

        elif packet.protocol == Protocol.MESHCORE:
            msg = self._mc_formatter.format_prepared(packet)
            if msg:
                messages.append(msg)

        return messages

    def _on_connect_fail(self, client, userdata) -> None:
        if self._restart_required or client is not self._client:
            return
        if not self._retry_logged:
            logger.warning("MQTT broker unreachable, retrying in background")
            self._retry_logged = True

    def _on_connect(self, client, userdata, flags, rc) -> None:
        with self._output_lock:
            if not self._restart_required and client is self._client:
                self._last_connect_rc = rc
                self._mark_disconnected()
                if rc != 0:
                    logger.warning("MQTT connection refused (rc=%d)", rc)
                    return
                self._retry_logged = False
                if self._config.homeassistant_discovery is True and client:
                    self._ha_discovery = HomeAssistantDiscovery(client, self._gateway_id)
                self._connected_since_monotonic = time.monotonic()
                self._connected = True
                logger.info("MQTT publisher started as %s", self._gateway_id)
                logger.debug("MQTT connected to broker=%s", self._config.broker)
                return
        # A late CONNACK must not revive the previous destination after a save.
        if client and rc == 0:
            client.disconnect()

    def _on_disconnect(self, client, userdata, rc) -> None:
        if self._restart_required or client is not self._client:
            return
        self._mark_disconnected()
        self._last_disconnect_rc = rc
        if rc != 0:
            self._disconnect_count += 1
            logger.warning("MQTT unexpected disconnect (rc=%d), auto-reconnecting", rc)

    def _resolve_topic_prefix(self) -> str:
        root = (self._config.topic_root or "").strip().strip("/")
        region = (self._config.region or "").strip().strip("/")
        if not root and not region:
            return "msh/US"
        if not region:
            return root
        if not root:
            return region
        root_lower = root.lower()
        region_lower = region.lower()
        if root_lower == region_lower or root_lower.endswith(f"/{region_lower}"):
            return root
        return f"{root}/{region}"


def _reports_position(packet: Packet) -> bool:
    # Contacts and key-only events are NODEINFO too. They must never create,
    # move or withdraw a tracker based on a saved position.
    return packet.packet_type == PacketType.POSITION or (
        packet.protocol == Protocol.MESHCORE and packet.packet_type == PacketType.NODEINFO
        and packet.meshcore_advert_position
    )


class HomeAssistantDiscovery:
    """Publishes HA auto-discovery configs for mesh node sensors."""

    DISCOVERY_PREFIX = "homeassistant"

    def __init__(self, client: paho_mqtt.Client, gateway_id: str):
        self._client = client
        self._gateway_id = gateway_id
        self._announced_sensors: set[tuple[str, str]] = set()

    def announce_node(self, packet: Packet) -> None:
        if not packet.decoded_payload or not packet.source_id:
            return

        node_id = packet.source_id
        for field, build_config in (
            ("battery_level", self._battery_config),
            ("temperature", self._temperature_config),
            ("latitude", self._gps_tracker_config),
        ):
            sensor = (node_id, field)
            if packet.decoded_payload.get(field) is None or sensor in self._announced_sensors:
                continue
            if (field == "latitude" and packet.protocol == Protocol.MESHCORE
                    and not _reports_position(packet)):
                continue
            topic, config_payload = build_config(node_id, packet.protocol)
            result = self._client.publish(topic, config_payload, qos=1, retain=True)
            if result.rc == 0:
                self._announced_sensors.add(sensor)

    def publish_state(self, packet: Packet) -> bool:
        """Publish retained state for Home Assistant discovery topics."""
        if not packet.decoded_payload or not packet.source_id:
            return False

        node_id = packet.source_id
        payload = packet.decoded_payload

        if packet.packet_type == PacketType.TELEMETRY:
            state = {
                key: payload[key]
                for key in (
                    "battery_level",
                    "temperature",
                    "voltage",
                    "humidity",
                    "barometric_pressure",
                    "channel_utilization",
                    "air_util_tx",
                )
                if key in payload and payload[key] is not None
            }
            if state:
                topic = f"meshpoint/{node_id}/telemetry"
                return self._client.publish(
                    topic,
                    json.dumps(state),
                    qos=1,
                    retain=True,
                ).rc == 0
            return False

        if _reports_position(packet):
            lat = payload.get("latitude")
            lon = payload.get("longitude")
            if lat is None or lon is None:
                return False
            position = {
                "latitude": lat,
                "longitude": lon,
            }
            alt = payload.get("altitude")
            if alt is not None:
                position["altitude"] = alt
            topic = f"meshpoint/{node_id}/position"
            return self._client.publish(
                topic,
                json.dumps(position),
                qos=1,
                retain=True,
            ).rc == 0
        return False

    def clear_position(self, node_id: str) -> None:
        if node_id:
            self._client.publish(f"meshpoint/{node_id}/position", b"", qos=1, retain=True)

    def _device_block(self, node_id: str, protocol: Protocol) -> dict:
        return {
            "identifiers": [f"meshpoint_{node_id}"],
            "name": f"Mesh Node {node_id[-4:]}",
            "manufacturer": "MeshCore" if protocol == Protocol.MESHCORE else "Meshtastic",
            "via_device": self._gateway_id,
        }

    def _battery_config(self, node_id: str, protocol: Protocol) -> tuple[str, str]:
        import json
        topic = f"{self.DISCOVERY_PREFIX}/sensor/meshpoint_{node_id}/battery/config"
        config = {
            "name": "Battery",
            "unique_id": f"meshpoint_{node_id}_battery",
            "device": self._device_block(node_id, protocol),
            "state_topic": f"meshpoint/{node_id}/telemetry",
            "value_template": "{{ value_json.battery_level }}",
            "unit_of_measurement": "%",
            "device_class": "battery",
        }
        return topic, json.dumps(config)

    def _temperature_config(self, node_id: str, protocol: Protocol) -> tuple[str, str]:
        import json
        topic = f"{self.DISCOVERY_PREFIX}/sensor/meshpoint_{node_id}/temperature/config"
        config = {
            "name": "Temperature",
            "unique_id": f"meshpoint_{node_id}_temperature",
            "device": self._device_block(node_id, protocol),
            "state_topic": f"meshpoint/{node_id}/telemetry",
            "value_template": "{{ value_json.temperature }}",
            "unit_of_measurement": "\u00b0C",
            "device_class": "temperature",
        }
        return topic, json.dumps(config)

    def _gps_tracker_config(self, node_id: str, protocol: Protocol) -> tuple[str, str]:
        import json
        topic = f"{self.DISCOVERY_PREFIX}/device_tracker/meshpoint_{node_id}/config"
        config = {
            "name": "Location",
            "unique_id": f"meshpoint_{node_id}_tracker",
            "device": self._device_block(node_id, protocol),
            "json_attributes_topic": f"meshpoint/{node_id}/position",
            "source_type": "gps",
        }
        return topic, json.dumps(config)


def _iso_from_monotonic(monotonic_at: float | None) -> str | None:
    if monotonic_at is None:
        return None
    elapsed = time.monotonic() - monotonic_at
    return datetime.fromtimestamp(
        time.time() - elapsed, tz=timezone.utc
    ).isoformat()


def _resolve_gateway_id(override: Optional[str], device_name: str) -> str:
    """Use explicit config override or derive from device name."""
    if override:
        raw = override.strip()
        if raw.startswith("!"):
            return raw.lower()
        return f"!{raw.lower()}"
    return _generate_gateway_id(device_name)


def _generate_gateway_id(device_name: str) -> str:
    """Deterministic Meshtastic-format gateway ID from device name.

    Format: !XXXXXXXX (8 hex chars) derived from device name hash.
    Broker requires standard node ID format for ServiceEnvelope distribution.
    """
    import hashlib
    digest = hashlib.md5(device_name.lower().encode(), usedforsecurity=False).hexdigest()[:8]  # nosec B324
    return f"!{digest}"
