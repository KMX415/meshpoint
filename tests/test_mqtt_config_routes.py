"""Tests for Configuration → MQTT API routes."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.auth.dependencies import require_admin
from src.api.auth.jwt_session import ROLE_ADMIN, SessionClaims
from src.api.routes import mqtt_config_routes as mqtt_module
from src.config import AppConfig, MqttConfig, load_config
from src.models.packet import Packet, PacketType, Protocol
from src.relay.mqtt_publisher import MqttPublisher, _resolve_gateway_id


def _admin_claims() -> SessionClaims:
    return SessionClaims(subject="admin", role=ROLE_ADMIN, session_version=1)


def _build_app() -> FastAPI:
    app = FastAPI()
    app.dependency_overrides[require_admin] = _admin_claims
    app.include_router(mqtt_module.router)
    return app


def _fake_app_config(*, device_name: str = "meshpoint-test"):
    cfg = MagicMock()
    cfg.mqtt = MqttConfig(
        enabled=False,
        broker="mqtt.meshtastic.org",
        port=1883,
        topic_root="msh",
        region="US",
    )
    cfg.device.device_name = device_name
    return cfg


class TestBuildMqttStatus(unittest.TestCase):
    def test_maps_yaml_fields_to_dashboard_shape(self) -> None:
        mqtt = MqttConfig(
            enabled=True,
            broker="broker.example.com",
            port=8883,
            topic_root="msh",
            region="EU_868",
            publish_json=True,
            publish_channels=["LongFast", "MyPrivate"],
            location_precision="approximate",
            homeassistant_discovery=True,
            map_reporting_enabled=True,
            map_report_interval_seconds=7200,
            map_report_position_precision=13,
        )
        status = mqtt_module.build_mqtt_status(mqtt, "My Meshpoint")
        self.assertTrue(status["enabled"])
        self.assertEqual(status["broker_host"], "broker.example.com")
        self.assertEqual(status["broker_port"], 8883)
        self.assertEqual(status["region_segment"], "EU_868")
        self.assertTrue(status["publish_json"])
        self.assertEqual(status["publish_channels"], ["LongFast", "MyPrivate"])
        self.assertEqual(status["location_precision"], "approximate")
        self.assertTrue(status["homeassistant_discovery"])
        self.assertTrue(status["map_reporting_enabled"])
        self.assertEqual(status["map_report_interval_seconds"], 7200)
        self.assertEqual(status["map_report_position_precision"], 13)
        self.assertTrue(status["gateway_id"].startswith("!"))
        self.assertIn("/2/e/", status["topic_preview_meshtastic"])

    def test_previews_follow_allowed_channels(self) -> None:
        mqtt = MqttConfig(publish_channels=["LongTurbo", "MeshCore"])
        status = mqtt_module.build_mqtt_status(mqtt, "My Meshpoint")
        self.assertIn("/2/e/LongTurbo/", status["topic_preview_meshtastic"])
        self.assertIn("/2/json/LongTurbo/", status["topic_preview_json"])
        self.assertIn("/2/c/MeshCore/", status["topic_preview_meshcore"])

    def test_meshcore_only_has_no_meshtastic_preview(self) -> None:
        mqtt = MqttConfig(publish_channels=["MeshCore"])
        status = mqtt_module.build_mqtt_status(mqtt, "My Meshpoint")
        self.assertEqual(status["topic_preview_meshtastic"], "")
        self.assertEqual(status["topic_preview_json"], "")


class TestUpdateMqttRoute(unittest.TestCase):
    def setUp(self) -> None:
        mqtt_module._config = _fake_app_config()
        self.client = TestClient(_build_app())

    def tearDown(self) -> None:
        mqtt_module.reset_routes()

    def test_clear_region_survives_reload_and_matches_topic_previews(self) -> None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "local.yaml"
            path.write_text("mqtt:\n  region: EU_868\nradio:\n  region: EU_868\n")
            with patch.dict(os.environ, {"CONCENTRATOR_CONFIG": str(path)}):
                mqtt_module.init_routes(load_config())
                resp = self.client.put("/api/config/mqtt", json={
                    "region_segment": "",
                    "publish_channels": ["LongFast", "MeshCore"],
                    "gateway_id": "12345678",
                })
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(resp.json()["restart_required"])
                self.assertEqual(yaml.safe_load(path.read_text())["mqtt"]["region"], "")
                cfg = load_config()
                self.assertEqual(cfg.radio.region, "EU_868")
                status = mqtt_module.build_mqtt_status(cfg.mqtt, "lab")
                self.assertEqual(status["region_segment"], "")
                for kind, suffix in (
                    ("meshtastic", "e/LongFast"), ("json", "json/LongFast"), ("meshcore", "c/MeshCore"),
                ):
                    key = f"topic_preview_{kind}"
                    self.assertEqual(status[key], f"msh/2/{suffix}/!12345678")
                    self.assertEqual(resp.json()["mqtt"][key], status[key])

    def test_omitted_region_keeps_default_or_saved_value(self) -> None:
        self.assertEqual(MqttConfig().region, "US")
        with patch.object(mqtt_module, "save_section_to_yaml") as save:
            for region in ("US", "EU_868", ""):
                mqtt_module._config.mqtt.region = region
                resp = self.client.put("/api/config/mqtt", json={})
                self.assertEqual(resp.json()["mqtt"]["region_segment"], region)
                self.assertEqual(save.call_args.args[1]["region"], region)

    def test_round_trip_persists_yaml(self) -> None:
        with patch("src.api.routes.mqtt_config_routes.save_section_to_yaml") as mock_save:
            resp = self.client.put(
                "/api/config/mqtt",
                json={
                    "enabled": True,
                    "broker_host": "mqtt.example.com",
                    "broker_port": 1883,
                    "username": "user1",
                    "password": "secret",
                    "password_unchanged": False,
                    "topic_root": "msh",
                    "region_segment": "ANZ",
                    "gateway_id": "",
                    "publish_channels": ["LongFast", "MeshCore"],
                    "publish_json": False,
                    "location_precision": "none",
                    "homeassistant_discovery": False,
                    "map_reporting_enabled": True,
                    "map_report_interval_seconds": 7200,
                    "map_report_position_precision": 14,
                },
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["saved"])
        self.assertTrue(body["restart_required"])
        self.assertEqual(body["mqtt"]["broker_host"], "mqtt.example.com")
        self.assertEqual(body["mqtt"]["region_segment"], "ANZ")
        mock_save.assert_called_once()
        saved = mock_save.call_args[0][1]
        self.assertEqual(saved["broker"], "mqtt.example.com")
        self.assertEqual(saved["region"], "ANZ")
        self.assertFalse(saved["publish_json"])
        self.assertTrue(saved["map_reporting_enabled"])
        self.assertEqual(saved["map_report_interval_seconds"], 7200)
        self.assertEqual(saved["map_report_position_precision"], 14)
        self.assertEqual(saved["password"], "secret")

    def test_map_report_interval_below_one_hour_returns_422(self) -> None:
        resp = self.client.put(
            "/api/config/mqtt",
            json={
                "enabled": True,
                "broker_host": "mqtt.example.com",
                "broker_port": 1883,
                "topic_root": "msh",
                "region_segment": "US",
                "publish_channels": ["LongFast"],
                "map_reporting_enabled": True,
                "map_report_interval_seconds": 3599,
                "map_report_position_precision": 14,
            },
        )
        self.assertEqual(resp.status_code, 422)

    def test_map_report_requires_mqtt_enabled_returns_422(self) -> None:
        resp = self.client.put(
            "/api/config/mqtt",
            json={
                "enabled": False,
                "broker_host": "mqtt.example.com",
                "broker_port": 1883,
                "topic_root": "msh",
                "region_segment": "US",
                "publish_channels": ["LongFast"],
                "map_reporting_enabled": True,
                "map_report_interval_seconds": 3600,
                "map_report_position_precision": 14,
            },
        )
        self.assertEqual(resp.status_code, 422)
        detail = resp.json().get("detail", "")
        self.assertIn("mqtt.enabled", detail)

    def test_invalid_gateway_id_returns_400(self) -> None:
        resp = self.client.put(
            "/api/config/mqtt",
            json={
                "enabled": False,
                "broker_host": "mqtt.example.com",
                "broker_port": 1883,
                "topic_root": "msh",
                "region_segment": "US",
                "publish_channels": ["LongFast"],
                "gateway_id": "not-valid",
            },
        )
        self.assertEqual(resp.status_code, 400)

    def test_empty_publish_channels_returns_422(self) -> None:
        resp = self.client.put(
            "/api/config/mqtt",
            json={
                "enabled": True,
                "broker_host": "mqtt.example.com",
                "broker_port": 1883,
                "topic_root": "msh",
                "region_segment": "US",
                "publish_channels": ["", "  "],
            },
        )
        self.assertEqual(resp.status_code, 422)


class TestMqttRuntimeRoute(unittest.TestCase):
    def tearDown(self) -> None:
        mqtt_module.reset_routes()

    def test_runtime_disabled_when_mqtt_off(self) -> None:
        mqtt_module.init_routes(_fake_app_config())
        client = TestClient(_build_app())
        resp = client.get("/api/config/mqtt/runtime")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertFalse(body["config_enabled"])
        self.assertFalse(body["publisher_active"])
        self.assertFalse(body["connected"])

    def test_runtime_reflects_live_publisher(self) -> None:
        publisher = MagicMock()
        publisher.get_runtime_status.return_value = {
            "connected": True,
            "publish_count": 42,
            "disconnect_count": 1,
            "last_connect_rc": 0,
            "last_disconnect_rc": None,
            "last_publish_at": "2026-06-11T12:00:00+00:00",
            "connected_since": "2026-06-11T11:00:00+00:00",
            "topic_prefix": "msh/US",
            "gateway_id": "!aabbccdd",
            "broker_host": "broker.example.com",
            "broker_port": 1883,
        }
        cfg = _fake_app_config()
        cfg.mqtt.enabled = True
        mqtt_module.init_routes(cfg, mqtt_publisher=publisher)
        client = TestClient(_build_app())
        resp = client.get("/api/config/mqtt/runtime")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["config_enabled"])
        self.assertTrue(body["publisher_active"])
        self.assertTrue(body["connected"])
        self.assertEqual(body["publish_count"], 42)
        self.assertEqual(body["topic_prefix"], "msh/US")


@pytest.fixture
def dual_api(tmp_path, monkeypatch):
    path = tmp_path / "local.yaml"
    monkeypatch.setenv("CONCENTRATOR_CONFIG", str(path))
    cfg = AppConfig()
    mqtt_module.init_routes(cfg)
    try:
        with TestClient(_build_app()) as client:
            yield cfg, client
    finally:
        mqtt_module.reset_routes()


def test_two_slot_save_reload_and_independent_restart_state(dual_api):
    cfg, client = dual_api
    primary = {
        "enabled": True, "broker_host": "public.test", "username": "first",
        "password": "first-secret", "password_unchanged": False, "publish_channels": ["LongFast"],
        "region_segment": "", "tls_enabled": True, "tls_ca_cert": "test-ca.pem",
    }
    secondary = {
        "enabled": True, "broker_host": "lan.test", "username": "second",
        "password": "second-secret", "password_unchanged": False, "publish_channels": ["MeshCore"],
        "homeassistant_discovery": True, "topic_root": "private", "region_segment": "",
    }
    url = "/api/config/mqtt"
    second = url + "/secondary"
    response = client.put(second, json=secondary)
    assert response.status_code == 200
    data = response.json()["mqtt_secondary"]
    assert not data["publish_packets"] and not data["topic_preview_meshcore"]
    assert data["password_set"] and data["location_precision"] == "none"
    assert "second-secret" not in response.text
    assert client.get(second + "/runtime").json()["restart_required"]
    assert not client.get(url + "/runtime").json()["restart_required"]
    response = client.put(url, json=primary)
    assert response.status_code == 200
    assert "first-secret" not in response.text
    assert client.put(url, json={"publish_json": True}).status_code == 200
    assert client.put(second, json={"broker_port": 1883}).status_code == 200
    fresh = load_config()
    assert fresh.mqtt == cfg.mqtt and fresh.mqtt_secondary == cfg.mqtt_secondary
    assert fresh.mqtt.tls_ca_cert == "test-ca.pem" and fresh.mqtt.password == "first-secret"
    assert fresh.mqtt_secondary.password == "second-secret" and not fresh.mqtt_secondary.tls_enabled
    assert fresh.mqtt.region == fresh.mqtt_secondary.region == ""
    mqtt_module.init_routes(fresh)
    assert not client.get(second + "/runtime").json()["restart_required"]
    assert not client.put(second, json={}).json()["restart_required"]


@pytest.mark.parametrize("suffix,slot", [("", "mqtt"), ("/secondary", "mqtt_secondary")])
@pytest.mark.parametrize("fails", [False, True])
def test_broker_switch_never_applies_new_location_policy_to_old_socket(dual_api, slot, suffix, fails):
    cfg, client = dual_api
    cfg.mqtt = MqttConfig(enabled=True, broker="first.test", username="", password="",
                          publish_json=True, location_precision="none")
    cfg.mqtt_secondary = MqttConfig(enabled=True, broker="second.test", username="", password="",
                                    publish_json=True, location_precision="none")
    original = getattr(cfg, slot)
    publishers = {}
    sockets = {}
    for key in ("mqtt", "mqtt_secondary"):
        pub = MqttPublisher(getattr(cfg, key), "fixture", secondary=key == "mqtt_secondary")
        publishers[key] = pub
        sockets[key] = pub._client = MagicMock()
        sockets[key].publish.return_value.rc = 0
        pub._on_connect(sockets[key], None, None, 0)
    mqtt_module.init_routes(cfg, *publishers.values())
    path = "/api/config/mqtt" + suffix
    failure = PermissionError("read-only") if fails else None
    with patch.object(mqtt_module, "save_section_to_yaml", side_effect=failure):
        response = client.put(path, json={
            "broker_host": "changed.test", "location_precision": "exact", "topic_root": "new",
        })
    assert response.status_code == (403 if fails else 200)
    assert original.location_precision == "none"
    runtime = client.get(path + "/runtime").json()
    assert runtime["broker_host"] == original.broker
    assert runtime["restart_required"] is not fails
    assert runtime["connected"] is fails
    assert (getattr(cfg, slot) is original) is fails
    if not fails:
        assert getattr(cfg, slot).location_precision == "exact"
        publishers[slot]._on_connect(sockets[slot], None, None, 0)  # Late callback.
        assert not publishers[slot].publish_map_report(MagicMock())
    for key, publisher in publishers.items():
        publisher.publish(Packet(
            packet_id="12345678", source_id="11223344", destination_id="ffffffff",
            protocol=Protocol.MESHTASTIC, packet_type=PacketType.POSITION,
            decrypted=True, ok_to_mqtt=True, decoded_payload={"latitude": 1.234567, "longitude": 2.345678},
        ))
        if key == slot and not fails:
            sockets[key].publish.assert_not_called()
        else:
            sockets[key].disconnect.assert_not_called()
            body = next(c.args[1] for c in sockets[key].publish.call_args_list if "/json/" in c.args[0])
            assert "latitude" not in json.loads(body).get("payload", {})


@pytest.mark.parametrize("change", [
    {"broker_host": "other.test"}, {"broker_port": 1884}, {"tls_enabled": False},
])
def test_endpoint_change_requires_explicit_password_choice(dual_api, change):
    cfg, client = dual_api
    cfg.mqtt_secondary = MqttConfig(broker="private.test", tls_enabled=True, password="saved-secret")
    path = "/api/config/mqtt/secondary"
    with patch.object(mqtt_module, "save_section_to_yaml") as save:
        for fields in ({}, {"password_unchanged": False, "password": None}):
            response = client.put(path, json={**change, **fields})
            assert response.status_code == 422 and "saved-secret" not in response.text
        save.assert_not_called()
    assert client.put(path, json={
        **change, "username": "", "password_unchanged": False, "password": "",
    }).status_code == 200
    saved = load_config().mqtt_secondary
    assert saved.password == saved.username == ""


def test_secondary_requires_explicit_permission_and_rejects_ha_collisions(dual_api):
    cfg, client = dual_api
    cfg.mqtt = MqttConfig(enabled=True, broker="lan.test", homeassistant_discovery=True)
    path = "/api/config/mqtt/secondary"
    with patch.object(mqtt_module, "save_section_to_yaml") as save:
        for extra in (
            {}, {"broker_host": "lan.test"}, {"broker_host": "other.test", "publish_channels": ["LongFast"]},
            {"broker_host": "other.test", "publish_packets": True},
            {"broker_host": "other.test", "publish_channels": ["MeshCore"], "map_reporting_enabled": True},
            {"broker_host": "LAN.TEST.", "publish_channels": ["MeshCore"],
             "topic_root": "other", "homeassistant_discovery": True},
        ):
            assert client.put(path, json={"enabled": True, **extra}).status_code == 422
        save.assert_not_called()
    assert not cfg.mqtt_secondary.enabled
    assert client.put(path, json={
        "enabled": True, "broker_host": "lan.test", "publish_channels": ["MeshCore"],
        "publish_packets": True, "topic_root": "other",
    }).status_code == 200


class TestResolveGatewayId(unittest.TestCase):
    def test_override_wins_over_device_name(self) -> None:
        self.assertEqual(
            _resolve_gateway_id("aabbccdd", "anything"),
            "!aabbccdd",
        )

    def test_auto_derived_when_override_blank(self) -> None:
        gid = _resolve_gateway_id(None, "meshpoint-alpha")
        self.assertTrue(gid.startswith("!"))
        self.assertEqual(len(gid), 9)
