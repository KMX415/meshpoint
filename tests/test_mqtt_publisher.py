"""Tests for MQTT publisher logging and gateway ID behavior."""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock

from src.config import MqttConfig
from src.models.packet import PacketType, Protocol
from src.relay.mqtt_publisher import HomeAssistantDiscovery, MqttPublisher, _generate_gateway_id


class TestGatewayId(unittest.TestCase):
    def test_gateway_id_is_deterministic_and_case_insensitive(self):
        lower = _generate_gateway_id("meshpoint-alpha")
        upper = _generate_gateway_id("MESHPOINT-ALPHA")
        self.assertEqual(lower, upper)
        self.assertTrue(lower.startswith("!"))
        self.assertEqual(len(lower), 9)

    def test_config_override_used_by_publisher(self) -> None:
        cfg = MqttConfig(enabled=True, gateway_id="aabbccdd")
        pub = MqttPublisher(cfg, device_name="ignored")
        self.assertEqual(pub.gateway_id, "!aabbccdd")

    def test_longturbo_requires_explicit_publish_channel(self) -> None:
        packet = MagicMock(
            protocol=Protocol.MESHTASTIC,
            destination_id="ffffffff",
            packet_type=PacketType.TEXT,
            decrypted=True,
            channel_unverified=False,
            encrypted_payload=None,
            channel_hash=118,
            remote_channel_name=None,
            ok_to_mqtt=True,
        )
        default_pub = MqttPublisher(MqttConfig(enabled=True), "meshpoint")
        allowed_pub = MqttPublisher(
            MqttConfig(enabled=True, publish_channels=["LongTurbo"]),
            "meshpoint",
        )
        self.assertFalse(default_pub._passes_safety_gates(packet))
        self.assertTrue(allowed_pub._passes_safety_gates(packet))

    def test_usb_channel_name_drives_gate_and_topic(self) -> None:
        packet = MagicMock(
            protocol=Protocol.MESHTASTIC,
            destination_id="ffffffff",
            packet_type=PacketType.TEXT,
            decrypted=True,
            channel_unverified=False,
            encrypted_payload=None,
            channel_hash=0,
            remote_channel_name="LongTurbo",
            ok_to_mqtt=True,
        )
        pub = MqttPublisher(
            MqttConfig(enabled=True, publish_channels=["LongTurbo"]),
            "meshpoint",
        )
        self.assertTrue(pub._passes_safety_gates(packet))
        self.assertEqual(pub._mt_formatter._resolve_channel(packet), "LongTurbo")


def _broadcast(source_id: str = "92551c98", ok_to_mqtt=None, protocol=Protocol.MESHTASTIC):
    return MagicMock(
        protocol=protocol,
        source_id=source_id,
        destination_id="ffffffff",
        packet_type=PacketType.TELEMETRY,
        decrypted=True,
        channel_unverified=False,
        encrypted_payload=None,
        channel_hash=8,
        remote_channel_name=None,
        ok_to_mqtt=ok_to_mqtt,
    )


class TestOkToMqtt(unittest.TestCase):
    def test_sender_opted_in_is_published(self) -> None:
        pub = MqttPublisher(MqttConfig(enabled=True), "meshpoint")
        self.assertTrue(pub._passes_safety_gates(_broadcast(ok_to_mqtt=True)))

    def test_sender_opted_out_is_blocked_and_counted(self) -> None:
        pub = MqttPublisher(MqttConfig(enabled=True), "meshpoint")
        self.assertFalse(pub._passes_safety_gates(_broadcast(ok_to_mqtt=False)))
        self.assertEqual(pub.get_runtime_status()["blocked_opt_out_count"], 1)

    def test_missing_bitfield_counts_as_opt_out(self) -> None:
        pub = MqttPublisher(MqttConfig(enabled=True), "meshpoint")
        self.assertFalse(pub._passes_safety_gates(_broadcast(ok_to_mqtt=None)))

    def test_own_packets_are_exempt(self) -> None:
        pub = MqttPublisher(MqttConfig(enabled=True), "meshpoint", own_node_id=0x40B0AD8E)
        self.assertTrue(pub._passes_safety_gates(_broadcast("40b0ad8e", ok_to_mqtt=None)))

    def test_private_broker_ip_requires_consent(self) -> None:
        pub = MqttPublisher(MqttConfig(enabled=True, broker="192.168.1.10"), "meshpoint")
        self.assertFalse(pub._passes_safety_gates(_broadcast(ok_to_mqtt=False)))

    def test_private_hostname_is_not_exempt(self) -> None:
        pub = MqttPublisher(MqttConfig(enabled=True, broker="mqtt.local"), "meshpoint")
        self.assertFalse(pub._passes_safety_gates(_broadcast(ok_to_mqtt=False)))

    def test_meshcore_is_not_gated(self) -> None:
        pub = MqttPublisher(MqttConfig(enabled=True, publish_channels=["MeshCore"]), "meshpoint")
        packet = _broadcast(ok_to_mqtt=None, protocol=Protocol.MESHCORE)
        packet.destination_id = "ffff"
        self.assertTrue(pub._sender_allows_mqtt(packet))


class TestHomeAssistantState(unittest.TestCase):
    def test_temperature_discovery_uses_celsius(self):
        client = MagicMock()
        ha = HomeAssistantDiscovery(client, "!deadbeef")
        packet = MagicMock(source_id="abcd1234", decoded_payload={"temperature": 0.0})

        ha.announce_node(packet)

        client.publish.assert_called_once()
        (topic, body), options = client.publish.call_args
        self.assertEqual(topic, "homeassistant/sensor/meshpoint_abcd1234/temperature/config")
        self.assertEqual(options, {"qos": 1, "retain": True})
        config = json.loads(body)
        self.assertEqual(config["unit_of_measurement"], "\N{DEGREE SIGN}C")
        self.assertEqual(config["device_class"], "temperature")
        self.assertEqual(config["state_topic"], "meshpoint/abcd1234/telemetry")

    def test_discovery_announces_new_sensors_once_per_node(self):
        client = MagicMock()
        ha = HomeAssistantDiscovery(client, "!deadbeef")
        client.publish.return_value.rc = 0
        packet = MagicMock(source_id="abcd1234")
        for payload in (
            {"battery_level": 0, "temperature": None},
            {"battery_level": 85, "temperature": 22.5},
            {"latitude": 0.0, "longitude": 1.0},
        ):
            packet.decoded_payload = payload
            ha.announce_node(packet)
            ha.announce_node(packet)

        packet.source_id = "abcd5678"
        packet.decoded_payload = {"temperature": 10}
        ha.announce_node(packet)

        calls = client.publish.call_args_list
        self.assertEqual([call.args[0] for call in calls], [
            "homeassistant/sensor/meshpoint_abcd1234/battery/config",
            "homeassistant/sensor/meshpoint_abcd1234/temperature/config",
            "homeassistant/device_tracker/meshpoint_abcd1234/config",
            "homeassistant/sensor/meshpoint_abcd5678/temperature/config",
        ])
        self.assertEqual(json.loads(calls[0].args[1])["unit_of_measurement"], "%")

    def test_rejected_discovery_is_retried_without_repeating_accepted_sensor(self):
        client = MagicMock()
        ha = HomeAssistantDiscovery(client, "!deadbeef")
        packet = MagicMock(source_id="abcd1234", decoded_payload={"battery_level": 85, "temperature": 20})
        client.publish.side_effect = [MagicMock(rc=0), MagicMock(rc=4), MagicMock(rc=0)]

        for _ in range(3):
            ha.announce_node(packet)

        self.assertEqual([call.args[0].split("/")[-2] for call in client.publish.call_args_list],
                         ["battery", "temperature", "temperature"])

    def test_telemetry_publishes_retained_json_state(self):
        client = MagicMock()
        ha = HomeAssistantDiscovery(client, "!deadbeef")
        packet = MagicMock()
        packet.source_id = "abcd1234"
        packet.packet_type = PacketType.TELEMETRY
        packet.decoded_payload = {
            "battery_level": 85,
            "temperature": 22.5,
        }

        ha.publish_state(packet)

        client.publish.assert_called_once()
        topic, body = client.publish.call_args[0][:2]
        self.assertEqual(topic, "meshpoint/abcd1234/telemetry")
        self.assertEqual(json.loads(body), {"battery_level": 85, "temperature": 22.5})
        self.assertEqual(client.publish.call_args[1].get("retain"), True)

    def test_position_publishes_retained_json_state(self):
        client = MagicMock()
        ha = HomeAssistantDiscovery(client, "!deadbeef")
        packet = MagicMock()
        packet.source_id = "abcd1234"
        packet.packet_type = PacketType.POSITION
        packet.decoded_payload = {
            "latitude": 40.7,
            "longitude": -74.0,
            "altitude": 10,
        }

        ha.publish_state(packet)

        topic, body = client.publish.call_args[0][:2]
        self.assertEqual(topic, "meshpoint/abcd1234/position")
        parsed = json.loads(body)
        self.assertEqual(parsed["latitude"], 40.7)
        self.assertEqual(parsed["longitude"], -74.0)
        self.assertEqual(parsed["altitude"], 10)


class TestMqttPublisherLogging(unittest.TestCase):
    def test_on_connect_logs_start_message(self):
        pub = MqttPublisher(MqttConfig(enabled=True), device_name="meshpoint-alpha")
        with self.assertLogs("src.relay.mqtt_publisher", level="INFO") as logs:
            pub._on_connect(client=None, userdata=None, flags=None, rc=0)
        self.assertTrue(pub.connected)
        self.assertTrue(
            any("MQTT publisher started as !" in msg for msg in logs.output),
            logs.output,
        )

    def test_runtime_status_tracks_connect_and_disconnect(self) -> None:
        pub = MqttPublisher(MqttConfig(enabled=True), device_name="meshpoint-alpha")
        pub._on_connect(client=None, userdata=None, flags=None, rc=0)
        status = pub.get_runtime_status()
        self.assertTrue(status["connected"])
        self.assertIsNotNone(status["connected_since"])
        pub._on_disconnect(client=None, userdata=None, rc=7)
        status = pub.get_runtime_status()
        self.assertFalse(status["connected"])
        self.assertEqual(status["disconnect_count"], 1)
        self.assertEqual(status["last_disconnect_rc"], 7)


if __name__ == "__main__":
    unittest.main()
