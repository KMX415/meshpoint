"""Tests for GET /api/config enrichment (platform + meshtasticd)."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.api.routes.config_enrichment import enrich_config_payload
from src.api.routes import device_config_routes
from src.config import AppConfig, DeviceConfig, CaptureConfig, MeshtasticdConfig, load_config


class TestConfigEnrichment(unittest.TestCase):
    def _node_config(self) -> AppConfig:
        cfg = AppConfig()
        cfg.device = DeviceConfig(platform="node")
        cfg.capture = CaptureConfig(
            sources=["meshtasticd"],
            meshtasticd=MeshtasticdConfig(
                host="127.0.0.1",
                port=4403,
                preset="rak13302-1w.yaml",
            ),
        )
        return cfg

    def test_gateway_has_platform_gateway(self):
        cfg = AppConfig()
        cfg.device.platform = "gateway"
        out = enrich_config_payload(cfg, {})
        self.assertEqual(out["device"]["platform"], "gateway")
        self.assertNotIn("platform_ui", out)

    def test_only_concentrator_gateway_exposes_advertised_model(self):
        cfg = AppConfig()
        for sources in (["serial"], ["meshtasticd"], ["mock"], []):
            cfg.capture.sources = sources
            self.assertNotIn("meshtastic_hw_model", enrich_config_payload(cfg, {})["device"])
        cfg.capture.sources = ["concentrator", "serial"]
        for description in ("RAK2287", "RAK6421", "Custom gateway", ""):
            cfg.device.hardware_description = description
            device = enrich_config_payload(cfg, {})["device"]
            self.assertEqual(device["hardware_description"], description)
            self.assertEqual(device["meshtastic_hw_model"], 37)

    def test_node_exposes_meshtasticd_and_variant(self):
        cfg = self._node_config()
        out = enrich_config_payload(cfg, {})
        self.assertEqual(out["device"]["platform"], "node")
        self.assertNotIn("meshtastic_hw_model", out["device"])
        self.assertEqual(out["platform_ui"]["variant"], "wismesh_node")
        self.assertEqual(out["capture"]["meshtasticd"]["port"], 4403)
        self.assertEqual(out["capture"]["meshtasticd"]["module_badge"], "RAK13302")
        self.assertTrue(out["capture"]["meshcore_usb_auto_detect_suppressed"])

    def test_node_runtime_from_bridge_provider(self):
        cfg = self._node_config()
        source = MagicMock()
        source.is_running = True
        source.request_read_radio_state.return_value = (
            True,
            {"long_name": "Pi Node", "short_name": "PN", "bridge_connected": True},
        )
        out = enrich_config_payload(
            cfg,
            {},
            bridge_status_provider=lambda: source,
        )
        self.assertTrue(out["meshtasticd_runtime"]["bridge_connected"])
        self.assertEqual(out["meshtasticd_runtime"]["long_name"], "Pi Node")


class TestGatewayDescription(unittest.IsolatedAsyncioTestCase):
    async def test_description_save_preserves_radio_and_model_after_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "local.yaml"
            path.write_text("capture: {sources: [concentrator]}\ndevice: {platform: gateway}\n")
            cfg = load_config(str(path))
            with (patch.object(device_config_routes, "_config", cfg),
                  patch.object(device_config_routes, "_identity", None),
                  patch.dict("os.environ", CONCENTRATOR_CONFIG=str(path))):
                await device_config_routes.update_device(
                    device_config_routes.DeviceUpdate(hardware_description="Custom gateway"),
                    _claims=MagicMock(), audit=MagicMock(),
                )
            reloaded = load_config(str(path))
            device = enrich_config_payload(reloaded, {})["device"]
            self.assertEqual(device["hardware_description"], "Custom gateway")
            self.assertEqual(device["meshtastic_hw_model"], 37)
            self.assertNotIn("meshtastic_hw_model", path.read_text())
            self.assertEqual(reloaded.capture, cfg.capture)
            self.assertEqual(reloaded.radio, cfg.radio)


if __name__ == "__main__":
    unittest.main()
