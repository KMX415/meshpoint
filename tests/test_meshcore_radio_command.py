"""Tests for the meshpoint meshcore-radio CLI helpers."""

from __future__ import annotations

import os
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import yaml

from src.cli import meshcore_radio_command as mrc


class TestEnableAutoDetect(unittest.TestCase):
    """The post-reconfig path should never pin a transient ACM number."""

    def setUp(self) -> None:
        import tempfile

        self._tmpdir = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self._tmpdir.name) / "local.yaml"
        self._patcher = patch.dict(os.environ, CONCENTRATOR_CONFIG=str(self.cfg_path))
        self._patcher.start()

    def tearDown(self) -> None:
        self._patcher.stop()
        self._tmpdir.cleanup()

    def _read(self) -> dict:
        with open(self.cfg_path) as fh:
            return yaml.safe_load(fh) or {}

    def _write_pin(self, port: str) -> bytes:
        self.cfg_path.write_text(yaml.safe_dump({
            "capture": {"meshcore_usb": {
                "auto_detect": True, "serial_port": port, "baud_rate": 57600,
            }},
        }))
        return self.cfg_path.read_bytes()

    def _run(self, override=None, *, abort=False):
        with patch.object(mrc, "_stop_service") as stop, \
                patch.object(mrc, "_show_current") as current, \
                patch.object(mrc, "_configure_preset") as configure, \
                patch.object(mrc, "_prompt_reboot_or_restart"), \
                patch("src.hal.usb_classifier.UsbPortClassifier.list_ports", return_value=[]), \
                patch.object(mrc.time, "sleep"), \
                patch.object(mrc, "_auto_detect_port", return_value="/dev/ttyACM1") as detect, \
                patch.object(mrc.os.path, "exists", return_value=not abort):
            if abort:
                with self.assertRaises(SystemExit):
                    mrc.run_meshcore_radio(Namespace(port=override, region="US"))
                stop.assert_not_called()
                current.assert_not_called()
                configure.assert_not_called()
            else:
                mrc.run_meshcore_radio(Namespace(port=override, region="US"))
                current.assert_called_once_with(configure.call_args.args[0])
        return configure, detect

    def test_stable_pin_beats_auto_detection_and_survives_reboot(self):
        for alias in ("by-id", "by-path"):
            with self.subTest(alias=alias):
                pin = f"/dev/serial/{alias}/example"
                original = self._write_pin(pin)
                configure, detect = self._run()
                configure.assert_called_once_with(pin, "USA_CANADA")
                detect.assert_not_called()
                self.assertEqual(self.cfg_path.read_bytes(), original)

    def test_unavailable_pin_never_switches_to_another_radio(self):
        original = self._write_pin("/dev/serial/by-id/missing")
        _, detect = self._run(abort=True)
        detect.assert_not_called()
        self.assertEqual(self.cfg_path.read_bytes(), original)

    def test_unreadable_settings_do_not_trigger_discovery(self):
        self.cfg_path.write_text("capture: [")
        _, detect = self._run(abort=True)
        detect.assert_not_called()

    def test_explicit_port_overrides_saved_pin_without_unpinning_on_renumber(self):
        original = self._write_pin("/dev/serial/by-path/example")
        configure, _ = self._run(override="/dev/ttyACM0")
        configure.assert_called_once_with("/dev/ttyACM0", "USA_CANADA")
        self.assertEqual(self.cfg_path.read_bytes(), original)

    def test_tcp_does_not_select_or_rewrite_a_dormant_usb_pin(self):
        self._write_pin("/dev/serial/by-id/dormant")
        cfg = self._read()
        cfg["capture"]["meshcore_usb"]["connection_type"] = "tcp"
        self.cfg_path.write_text(yaml.safe_dump(cfg))
        original = self.cfg_path.read_bytes()
        configure, _ = self._run()
        configure.assert_called_once_with("/dev/ttyACM1", "USA_CANADA")
        self._run(override="/dev/ttyACM0")
        self.assertEqual(self.cfg_path.read_bytes(), original)

    def test_transient_port_still_switches_to_discovery_after_renumber(self):
        self._write_pin("/dev/ttyACM0")
        self._run(override="/dev/ttyACM0")
        settings = self._read()["capture"]["meshcore_usb"]
        self.assertNotIn("serial_port", settings)
        self.assertTrue(settings["auto_detect"])

    def test_pinned_port_gets_unpinned_and_auto_detect_enabled(self):
        self.cfg_path.write_text(yaml.safe_dump({
            "capture": {
                "meshcore_usb": {
                    "auto_detect": False,
                    "serial_port": "/dev/ttyACM0",
                },
            },
        }))

        mrc._enable_auto_detect()

        result = self._read()
        mc = result["capture"]["meshcore_usb"]
        self.assertTrue(mc["auto_detect"])
        self.assertNotIn("serial_port", mc)

    def test_already_auto_detect_no_pinned_port_is_noop(self):
        original = {
            "capture": {
                "meshcore_usb": {
                    "auto_detect": True,
                },
            },
        }
        self.cfg_path.write_text(yaml.safe_dump(original))
        mtime_before = self.cfg_path.stat().st_mtime

        mrc._enable_auto_detect()

        # File should not have been rewritten when nothing needs to change.
        self.assertEqual(self.cfg_path.stat().st_mtime, mtime_before)

    def test_missing_config_file_is_safe(self):
        self.assertFalse(self.cfg_path.exists())
        mrc._enable_auto_detect()
        self.assertFalse(self.cfg_path.exists())

    def test_other_config_keys_preserved(self):
        self.cfg_path.write_text(yaml.safe_dump({
            "device": {"name": "RAK-test"},
            "capture": {
                "sources": ["concentrator", "meshcore_usb"],
                "meshcore_usb": {
                    "auto_detect": False,
                    "serial_port": "/dev/ttyACM5",
                    "baud_rate": 115200,
                },
            },
        }))

        mrc._enable_auto_detect()

        result = self._read()
        self.assertEqual(result["device"]["name"], "RAK-test")
        self.assertIn("concentrator", result["capture"]["sources"])
        self.assertIn("meshcore_usb", result["capture"]["sources"])
        mc = result["capture"]["meshcore_usb"]
        self.assertTrue(mc["auto_detect"])
        self.assertEqual(mc["baud_rate"], 115200)
        self.assertNotIn("serial_port", mc)


if __name__ == "__main__":
    unittest.main()
