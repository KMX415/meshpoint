"""MQTT startup regressions for #137. No broker or external network required."""

import socket
from threading import Event
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from src.config import AppConfig, MqttConfig
from src.coordinator import PipelineCoordinator
from src.relay import mqtt_publisher


def coordinator():
    config = AppConfig()
    config.mqtt = MqttConfig(
        enabled=True, broker="startup.invalid", username="", password="",
        map_reporting_enabled=True,
    )
    return PipelineCoordinator(config)


def test_first_dns_failure_retries_without_restarting_pipeline(monkeypatch):
    # Exercise Paho's real retry loop. Never resolve or connect to a real host.
    retried = Event()
    attempts = 0

    def offline(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            retried.set()
        raise socket.gaierror(socket.EAI_AGAIN, "DNS not ready")

    monkeypatch.setattr(socket, "create_connection", offline)
    pipeline = coordinator()
    pipeline._setup_mqtt()
    publisher = pipeline.mqtt_publisher
    assert publisher is not None
    try:
        assert retried.wait(timeout=8)
        assert not publisher.connected
        assert not publisher.publish_map_report(Mock())
    finally:
        publisher.disconnect()


@pytest.fixture
def client():
    with patch.object(mqtt_publisher.paho_mqtt, "Client") as factory:
        instance = factory.return_value
        instance.loop_start.return_value = 0
        yield instance


def test_connection_state_follows_broker_callbacks(client):
    pipeline = coordinator()
    pipeline._setup_mqtt()
    publisher = pipeline.mqtt_publisher
    assert publisher is not None
    client.connect.assert_not_called()
    client.reconnect_delay_set.assert_called_once_with(min_delay=1, max_delay=120)
    client.connect_async.assert_called_once_with("startup.invalid", 1883, keepalive=60)
    assert not publisher.connected

    client.on_connect(client, None, {}, 5)
    assert not publisher.connected
    client.on_connect(client, None, {}, 0)
    assert publisher.connected
    client.on_disconnect(client, None, 7)
    assert not publisher.connected
    assert not publisher.publish(Mock())
    client.on_connect(client, None, {}, 0)
    assert publisher.connected
    assert publisher.get_runtime_status()["disconnect_count"] == 1
    client.loop_start.assert_called_once()

    publisher.disconnect()
    assert client.method_calls[-2:] == [call.disconnect(), call.loop_stop()]
    assert not publisher.connected
    assert publisher.get_runtime_status()["connected_since"] is None


def test_retry_warning_once_per_outage(client, caplog):
    pipeline = coordinator()
    pipeline._setup_mqtt()
    client.on_connect_fail(client, None)
    client.on_connect_fail(client, None)
    assert caplog.text.count("MQTT broker unreachable") == 1

    client.on_connect(client, None, {}, 0)
    client.on_disconnect(client, None, 7)
    client.on_connect_fail(client, None)
    assert caplog.text.count("MQTT broker unreachable") == 2


@pytest.mark.asyncio
async def test_map_reporting_waits_for_the_first_successful_connection(client):
    pipeline = coordinator()
    pipeline._setup_mqtt()
    pipeline._running = True
    pipeline._publish_map_report = AsyncMock(return_value=True)

    async def advance(_delay):
        if not pipeline.mqtt_publisher.connected:
            pipeline._publish_map_report.assert_not_awaited()
            client.on_connect(client, None, {}, 0)
        else:
            pipeline._running = False

    with patch("src.coordinator.asyncio.sleep", new=advance):
        await pipeline._map_report_loop()
    pipeline._publish_map_report.assert_awaited_once_with()


def test_network_loop_failure_does_not_leave_a_dead_publisher(client):
    client.loop_start.return_value = 3
    pipeline = coordinator()
    pipeline._setup_mqtt()
    assert pipeline.mqtt_publisher is None


def test_tls_setup_failure_does_not_start_plaintext_retry(client):
    pipeline = coordinator()
    pipeline._config.mqtt.tls_enabled = True
    client.tls_set.side_effect = OSError("bad CA file")
    pipeline._setup_mqtt()
    assert pipeline.mqtt_publisher is None
    client.connect_async.assert_not_called()
    client.loop_start.assert_not_called()


def test_disabled_mqtt_does_not_start_a_network_loop(client):
    pipeline = PipelineCoordinator(AppConfig())
    pipeline._setup_mqtt()
    assert pipeline.mqtt_publisher is None
    client.loop_start.assert_not_called()
