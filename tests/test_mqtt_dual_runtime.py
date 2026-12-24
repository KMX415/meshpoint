"""Independent MQTT clients and per-destination privacy, with no network I/O."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.config import AppConfig, MqttConfig
from src.coordinator import PipelineCoordinator
from src.models.packet import Packet, PacketType, Protocol
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin
from src.relay import mqtt_publisher


@pytest.fixture
def config():
    return AppConfig(
        mqtt=MqttConfig(
            enabled=True, broker="first.invalid", gateway_id="aabbccdd",
            username="first", password="one", topic_root="first", region="",
            publish_json=True, location_precision="none", map_reporting_enabled=True,
        ),
        mqtt_secondary=MqttConfig(
            enabled=True, broker="second.invalid", gateway_id="aabbccdd",
            username="second", password="two", topic_root="second", region="EU",
            publish_packets=False, publish_json=True, location_precision="approximate",
            homeassistant_discovery=True, tls_enabled=True, tls_ca_cert="fixture.pem",
        ),
    )


@pytest.fixture
def clients():
    def client():
        instance = Mock()
        instance.loop_start.return_value = 0
        instance.publish.return_value.rc = 0
        return instance

    pair = client(), client()
    with patch.object(mqtt_publisher.paho_mqtt, "Client", side_effect=pair):
        yield pair


def start(config, clients):
    coordinator = PipelineCoordinator(config)
    coordinator._setup_mqtt()
    for client in clients:
        if client.loop_start.called:
            client.on_connect(client, None, {}, 0)
    return coordinator


def packet(**overrides):
    return replace(Packet(
        packet_id="12345678", source_id="11223344", destination_id="ffffffff",
        protocol=Protocol.MESHTASTIC, packet_type=PacketType.POSITION,
        decrypted=True, ok_to_mqtt=True, channel_hash=8,
        decoded_payload={"latitude": 12.34567, "longitude": -23.45678, "altitude": 65},
    ), **overrides)


def topics(client):
    return [call.args[0] for call in client.publish.call_args_list]


def test_shared_endpoint_has_distinct_stable_sessions_and_retries(config, clients):
    config.mqtt_secondary.broker = config.mqtt.broker
    config.mqtt_secondary.tls_enabled = False
    coordinator = start(config, clients)
    primary, secondary = clients
    ids = [call.kwargs["client_id"] for call in mqtt_publisher.paho_mqtt.Client.call_args_list]
    assert ids == ["meshpoint-aabbccdd", "meshpoint-aabbccdd-2"]
    assert coordinator.mqtt_publisher.gateway_id == coordinator.mqtt_secondary_publisher.gateway_id
    for client in clients:
        client.connect_async.assert_called_once_with("first.invalid", 1883, keepalive=60)
        client.reconnect_delay_set.assert_called_once_with(min_delay=1, max_delay=120)

    primary.on_disconnect(primary, None, 7)
    coordinator._publish_mqtt(packet())
    primary.publish.assert_not_called()
    assert coordinator.mqtt_secondary_publisher.publish_count == 1
    primary.on_connect(primary, None, {}, 0)
    secondary.on_disconnect(secondary, None, 7)
    coordinator._publish_mqtt(packet())
    assert coordinator.mqtt_publisher.publish_count == 1
    assert coordinator.mqtt_secondary_publisher.publish_count == 1
    secondary.on_connect(secondary, None, {}, 0)
    coordinator._publish_mqtt(packet())
    assert sum(t.startswith("homeassistant/") for t in topics(secondary)) == 2
    for pub in (coordinator.mqtt_publisher, coordinator.mqtt_secondary_publisher):
        assert pub.get_runtime_status()["disconnect_count"] == 1
        assert pub.publish_count == 2


@pytest.mark.parametrize("meshcore", [False, True])
def test_ha_only_receives_own_filtered_copy_and_no_stream(config, clients, meshcore):
    coordinator = start(config, clients)
    primary, secondary = clients
    primary.username_pw_set.assert_called_once_with("first", "one")
    secondary.username_pw_set.assert_called_once_with("second", "two")
    primary.tls_set.assert_not_called()
    secondary.tls_set.assert_called_once_with(ca_certs="fixture.pem")
    original = packet()
    if meshcore:
        original = replace(original, protocol=Protocol.MESHCORE, destination_id="broadcast",
                           packet_type=PacketType.NODEINFO, meshcore_advert_position=True)
    coordinator._publish_mqtt(original)
    assert topics(primary) == [f"first/2/{'c/MeshCore' if meshcore else 'json/LongFast'}/!aabbccdd"]
    assert "latitude" not in json.loads(primary.publish.call_args.args[1]).get("payload", {})
    assert topics(secondary) == [
        "homeassistant/device_tracker/meshpoint_11223344/config",
        "meshpoint/11223344/position",
    ]
    state = secondary.publish.call_args
    assert state.kwargs == {"qos": 1, "retain": True}
    assert json.loads(state.args[1]) == {"latitude": 12.35, "longitude": -23.46}
    assert original.decoded_payload["latitude"] == 12.34567
    assert coordinator.mqtt_secondary_publisher.get_runtime_status()["last_publish_at"]
    secondary.reset_mock()
    if meshcore:
        coordinator._publish_mqtt(replace(original, meshcore_advert_position=False))
        secondary.publish.assert_not_called()
    coordinator._publish_mqtt(replace(original, decoded_payload={"longitude": 0}))
    secondary.publish.assert_called_once_with("meshpoint/11223344/position", b"", qos=1, retain=True)


def test_ha_only_counts_accepted_state_and_skips_text(config, clients):
    coordinator = start(config, clients)
    ha = coordinator.mqtt_secondary_publisher
    client = clients[1]
    assert not ha.publish(packet(packet_type=PacketType.TEXT, decoded_payload={"text": "fixture"}))
    client.publish.assert_not_called()
    reading = packet(packet_type=PacketType.TELEMETRY, decoded_payload={"battery_level": 0})
    client.publish.side_effect = [Mock(rc=0), Mock(rc=4), Mock(rc=0)]
    assert not ha.publish(reading)
    assert ha.publish_count == 0 and ha.get_runtime_status()["last_publish_at"] is None
    assert ha.publish(reading)
    assert ha.publish_count == 1
    assert topics(client) == [
        "homeassistant/sensor/meshpoint_11223344/battery/config",
        "meshpoint/11223344/telemetry", "meshpoint/11223344/telemetry",
    ]


def test_independent_channel_selection_and_packet_streams(config, clients):
    config.mqtt_secondary = replace(
        config.mqtt_secondary, publish_packets=True, publish_json=False,
        homeassistant_discovery=False, publish_channels=["LongTurbo"],
    )
    coordinator = start(config, clients)
    coordinator._publish_mqtt(packet(remote_channel_name="LongTurbo"))
    coordinator._publish_mqtt(packet())
    assert topics(clients[0]) == ["first/2/json/LongFast/!aabbccdd"]
    assert topics(clients[1]) == ["second/EU/2/e/LongTurbo/!aabbccdd"]


def test_privacy_gates_precede_all_outputs_including_ha_only(config, clients):
    coordinator = start(config, clients)
    for blocked in (
        packet(ok_to_mqtt=False), packet(ok_to_mqtt=None), packet(channel_unverified=True),
        packet(destination_id="55667788"), packet(remote_channel_name="private"),
        packet(decrypted=False, encrypted_payload=b"synthetic"),
        packet(capture_source="concentrator"),
        packet(capture_source="concentrator", receive_origin=ReceiveOrigin(
            "other", "receive_only", "v1", ReceiveEpoch())),
        packet(capture_source="concentrator", receive_origin=ReceiveOrigin(
            "main", "main", "v1", ReceiveEpoch(active=False))),
    ):
        coordinator._publish_mqtt(blocked)
    for client in clients:
        client.publish.assert_not_called()
    for pub in (coordinator.mqtt_publisher, coordinator.mqtt_secondary_publisher):
        assert pub.get_runtime_status()["blocked_opt_out_count"] == 2
        assert pub.get_runtime_status()["blocked_destination_count"] == 1


@pytest.mark.parametrize("failed", [0, 1])
@pytest.mark.parametrize("disable", [False, True])
def test_one_publisher_survives_other_disabled_or_tls_error(config, clients, failed, disable):
    slot = (config.mqtt, config.mqtt_secondary)[failed]
    slot.enabled = not disable
    slot.tls_enabled = True
    if not disable:
        clients[failed].tls_set.side_effect = OSError("bad CA")
    coordinator = start(config, clients)
    coordinator._publish_mqtt(packet(packet_type=PacketType.TELEMETRY, decoded_payload={"temperature": 0}))
    publishers = coordinator.mqtt_publisher, coordinator.mqtt_secondary_publisher
    assert publishers[failed] is None
    assert publishers[1 - failed].publish_count == 1
    if failed == 0:
        assert topics(clients[0 if disable else 1]) == [
            "homeassistant/sensor/meshpoint_11223344/temperature/config",
            "meshpoint/11223344/telemetry",
        ]


@pytest.mark.asyncio
async def test_publish_and_shutdown_errors_do_not_stop_other_broker(config, clients):
    coordinator = start(config, clients)
    clients[0].publish.side_effect = OSError("publish failed")
    clients[0].disconnect.side_effect = OSError("disconnect failed")
    coordinator._publish_mqtt(packet())
    assert coordinator.mqtt_secondary_publisher.publish_count == 1
    coordinator._capture.stop = AsyncMock()
    coordinator._location_source.stop = AsyncMock()
    coordinator._db.disconnect = AsyncMock()
    await coordinator.stop()
    for client in clients:
        client.disconnect.assert_called_once()
        client.loop_stop.assert_called_once()
    coordinator._db.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_pause_during_map_build_blocks_old_client_including_late_reconnect(config, clients):
    config.device.latitude, config.device.longitude = 1, 2
    config.transmit.node_id = 0x11111111
    config.mqtt.homeassistant_discovery = True
    coordinator = start(config, clients)
    first = coordinator.mqtt_publisher
    second = coordinator.mqtt_secondary_publisher
    coordinator._node_repo = Mock(get_active_count=AsyncMock(return_value=1))
    assert await coordinator._publish_map_report()
    assert topics(clients[0]) == ["first/2/map/"]
    clients[1].publish.assert_not_called()
    with patch.object(mqtt_publisher, "build_map_report_message") as build:
        assert not second.publish_map_report(Mock())
        build.assert_not_called()
    clients[0].reset_mock()

    def save_before_publish(**kwargs):
        first.pause_until_restart()
        config.mqtt = replace(config.mqtt, broker="replacement.invalid", location_precision="exact")
        return 1

    coordinator._node_repo.get_active_count.side_effect = save_before_publish
    assert not await coordinator._publish_map_report()
    clients[0].on_connect(clients[0], None, {}, 0)
    assert not first.connect()
    assert first.get_runtime_status()["restart_required"] and not first.connected
    assert not second.get_runtime_status()["restart_required"] and second.connected
    coordinator._publish_mqtt(packet())
    first.disconnect()
    first.disconnect()
    clients[0].loop_stop.assert_called_once()
    clients[0].on_connect(clients[0], None, {}, 0)
    coordinator._publish_mqtt(packet())
    clients[0].publish.assert_not_called()
    assert not first.connected
    assert second.publish_count == 2
