"""Two MQTT outputs must never share settings or opt each other in."""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import yaml

from src.api.audit.audit_log import _redact
from src.backup.archive_builder import BackupArchiveBuilder
from src.cli.setup_wizard import _deep_merge
from src.config import (
    AppConfig,
    MqttConfig,
    load_config,
    save_section_to_yaml,
    secondary_mqtt_defaults,
)
from src.config_export import build_quick_deploy_export


class DualMqttConfigTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "local.yaml"
        env = patch.dict(os.environ, CONCENTRATOR_CONFIG=str(self.path))
        env.start()
        self.addCleanup(env.stop)
        self.primary = dict(enabled=True, broker="public.test", password="first-secret")
        self.secondary = dict(
            enabled=True, broker="private.test", password="second-secret",
            publish_channels=["MeshCore"], homeassistant_discovery=True,
        )

    def _load(self, **sections):
        self.path.write_text(yaml.safe_dump(sections, sort_keys=False), encoding="utf-8")
        return load_config()

    def test_legacy_file_keeps_packet_stream_and_does_not_enable_secondary(self):
        with self.assertNoLogs("src.config", "WARNING"):
            cfg = self._load(mqtt=self.primary)
        self.assertEqual(cfg.mqtt, MqttConfig(**self.primary))
        self.assertTrue(cfg.mqtt.publish_packets)
        self.assertEqual(cfg.mqtt_secondary, AppConfig().mqtt_secondary)
        other = cfg.mqtt_secondary
        self.assertFalse(other.enabled or other.homeassistant_discovery or other.map_reporting_enabled)
        self.assertFalse(other.publish_packets or other.publish_json)
        self.assertEqual((other.broker, other.username, other.password), ("", "", ""))
        self.assertEqual(other.publish_channels, [])
        self.assertEqual(other.location_precision, "none")
        other.publish_channels.append("MeshCore")
        self.assertEqual(secondary_mqtt_defaults().publish_channels, [])

    def test_ha_only_secondary_uses_own_defaults_and_both_allow_blank_region(self):
        cfg = self._load(
            mqtt=dict(self.primary, region="", username="primary", tls_enabled=True),
            mqtt_secondary=dict(self.secondary, region="", topic_root="local", port=1884),
        )
        self.assertEqual((cfg.mqtt.region, cfg.mqtt_secondary.region), ("", ""))
        self.assertTrue(cfg.mqtt_secondary.enabled)
        self.assertFalse(cfg.mqtt_secondary.publish_packets or cfg.mqtt_secondary.tls_enabled)
        self.assertEqual(cfg.mqtt_secondary.username, "")
        self.assertEqual(cfg.mqtt_secondary.location_precision, "none")
        self.assertEqual(cfg.mqtt_secondary.topic_root, "local")
        self.assertEqual(cfg.mqtt_secondary.port, 1884)

    def test_secondary_packet_stream_works_alone(self):
        cfg = self._load(mqtt_secondary={
            "enabled": True, "broker": "lan.test", "publish_packets": True,
            "publish_channels": ["LongFast"], "location_precision": "approximate",
        })
        self.assertFalse(cfg.mqtt.enabled)
        self.assertTrue(cfg.mqtt_secondary.enabled and cfg.mqtt_secondary.publish_packets)
        self.assertFalse(cfg.mqtt_secondary.homeassistant_discovery)

    def test_primary_packet_switch_requires_a_true_boolean(self):
        cfg = self._load(mqtt=dict(self.primary, publish_packets="false"))
        self.assertIs(cfg.mqtt.publish_packets, False)

    def test_malformed_secondary_disables_only_that_slot_and_never_logs_credentials(self):
        invalid = [
            {"broker": ""}, {"broker": "mqtt://user:pass@lan.test"}, {"port": True},
            {"port": 65536}, {"publish_channels": []}, {"publish_channels": [""]},
            {"publish_channels": [12]}, {"publish_channels": "LongFast"},
            {"homeassistant_discovery": False, "publish_json": True},
            {"map_reporting_enabled": True}, {"location_precision": "hidden"},
            {"gateway_id": 1234}, {"region": None}, {"topic_root": "root/#"},
            {"password": ["second-secret"]}, {"username": 12}, {"tls_ca_cert": {}},
            {"publish_packet": True}, {1: True},
        ]
        for name in ("enabled", "publish_packets", "publish_json", "tls_enabled",
                     "homeassistant_discovery", "map_reporting_enabled"):
            invalid.append({name: "false"})
        values = [None, True, [], "invalid"]
        values.extend({**self.secondary, **bad} for bad in invalid)
        for value in values:
            with self.subTest(value=value), self.assertLogs("src.config", "WARNING") as logs:
                cfg = self._load(mqtt_secondary=value, mqtt=self.primary)
                self.assertEqual(cfg.mqtt, MqttConfig(**self.primary))
                self.assertEqual(cfg.mqtt_secondary, secondary_mqtt_defaults())
                self.assertNotIn("second-secret", str(logs.output))

    def test_duplicate_ha_prioritizes_primary_regardless_of_yaml_order_or_topic_root(self):
        primary = dict(self.primary, broker="PRIVATE.test.", homeassistant_discovery=True)
        second = dict(self.secondary, topic_root="different")
        with self.assertLogs("src.config", "WARNING"):
            cfg = self._load(mqtt_secondary=second, mqtt=primary)
        self.assertTrue(cfg.mqtt.enabled)
        self.assertFalse(cfg.mqtt_secondary.enabled)
        self.assertEqual(cfg.mqtt_secondary.password, second["password"])
        other_port = self._load(mqtt=primary, mqtt_secondary=dict(second, port=1884))
        self.assertTrue(other_port.mqtt_secondary.enabled)
        primary["homeassistant_discovery"] = False
        self.assertTrue(self._load(mqtt=primary, mqtt_secondary=second).mqtt_secondary.enabled)

    def test_yaml_aliases_do_not_link_mutable_channels_or_password_edits(self):
        cfg = self._load(mqtt=self.secondary, mqtt_secondary=self.secondary)
        cfg.mqtt_secondary.publish_channels.clear()
        self.assertEqual(cfg.mqtt.publish_channels, ["MeshCore"])
        save_section_to_yaml("mqtt", {"password": "changed"})
        cfg = load_config()
        self.assertEqual(cfg.mqtt.password, "changed")
        self.assertEqual(cfg.mqtt_secondary.password, "second-secret")

    def test_full_secondary_save_replaces_invalid_fields_without_touching_primary(self):
        with self.assertLogs("src.config", "WARNING"):
            cfg = self._load(mqtt=self.primary, mqtt_secondary=dict(self.secondary, unknown=True))
        save_section_to_yaml("mqtt_secondary", asdict(cfg.mqtt_secondary), replace_section=True)
        save_section_to_yaml("mqtt", {"region": ""})
        saved = yaml.safe_load(self.path.read_text())
        self.assertEqual(saved["mqtt"], dict(self.primary, region=""))
        self.assertEqual(saved["mqtt_secondary"], asdict(secondary_mqtt_defaults()))

    def test_setup_and_admin_backup_keep_both_secrets_but_public_export_and_audit_do_not(self):
        original = {"mqtt": self.primary, "mqtt_secondary": self.secondary}
        merged = _deep_merge(original, {"device": {"device_name": "test"}})
        cfg = self._load(**merged)
        bundle = self.path.parent / "bundle"
        backup = BackupArchiveBuilder(local_config_path=self.path)
        backup._add_local_config(bundle, [])
        saved = yaml.safe_load((bundle / "config/local.yaml").read_text())
        public = build_quick_deploy_export(cfg)
        for key, section in original.items():
            self.assertEqual(saved[key], section)
            self.assertNotIn(section["password"], repr(cfg))
            self.assertNotIn(section["password"], repr(public))
            self.assertNotIn(section["password"], repr(_redact(merged)))
