"""Stable USB serial path enumeration helpers.

Credit: javastraat/meshpoint ``d6adb1e``.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.hal.usb_classifier import (
    PortClass,
    PortInfo,
    StablePortInfo,
    list_serial_ports_with_stable_paths,
)


class ListSerialPortsStablePathsTest(unittest.TestCase):
    @patch("src.hal.usb_classifier._resolve_symlinks")
    @patch("src.hal.usb_classifier.UsbPortClassifier.list_ports")
    def test_prefers_by_path_over_by_id(self, list_ports, resolve):
        list_ports.return_value = [
            PortInfo(
                device="/dev/ttyUSB0",
                vid=0x10C4,
                pid=0xEA60,
                manufacturer="Silicon Labs",
                product="CP210x",
                port_class=PortClass.UNKNOWN,
            )
        ]

        def _resolve(directory):
            name = str(directory)
            if name.endswith("by-path"):
                return {"/dev/ttyUSB0": "/dev/serial/by-path/platform-usb-0"}
            if name.endswith("by-id"):
                return {"/dev/ttyUSB0": "/dev/serial/by-id/usb-Silicon_Labs"}
            return {}

        resolve.side_effect = _resolve

        with patch("src.hal.usb_classifier.os.path.realpath", side_effect=lambda p: p):
            ports = list_serial_ports_with_stable_paths()

        self.assertEqual(len(ports), 1)
        self.assertIsInstance(ports[0], StablePortInfo)
        self.assertEqual(
            ports[0].stable_path, "/dev/serial/by-path/platform-usb-0"
        )
        self.assertEqual(ports[0].port_class, PortClass.UNKNOWN)

    @patch("src.hal.usb_classifier._resolve_symlinks")
    @patch("serial.tools.list_ports.comports")
    def test_duplicate_usb_identity_with_one_by_id_link(self, comports, resolve):
        # Two identical bridges may claim the same udev link. Only its
        # current target appears in the by-id directory.
        comports.return_value = [
            SimpleNamespace(device=f"/dev/ttyUSB{i}", vid=0x10C4, pid=0xEA60,
                            serial_number=sn, manufacturer="Example", product="Bridge")
            for i, sn in enumerate(("shared", "shared", "unique"))
        ]
        resolve.side_effect = [
            {"/dev/ttyUSB0": "/dev/serial/by-id/shared", "/dev/ttyUSB2": "/dev/serial/by-id/unique"},
            {f"/dev/ttyUSB{i}": f"/dev/serial/by-path/socket{i}" for i in range(3)},
        ]
        with patch("src.hal.usb_classifier.os.path.realpath", side_effect=lambda p: p):
            ports = list_serial_ports_with_stable_paths()
        self.assertTrue(ports[0].by_id_ambiguous)
        self.assertEqual(ports[0].by_id, "/dev/serial/by-id/shared")
        self.assertEqual(ports[0].stable_path, "/dev/serial/by-path/socket0")
        self.assertIsNone(ports[1].by_id)
        self.assertFalse(ports[2].by_id_ambiguous)

    @patch("src.hal.usb_classifier._resolve_symlinks")
    @patch("src.hal.usb_classifier.UsbPortClassifier.list_ports")
    def test_gps_port_class_propagates(self, list_ports, resolve):
        list_ports.return_value = [
            PortInfo(
                device="/dev/ttyACM1",
                vid=0x1546,
                pid=0x01A8,
                manufacturer="u-blox",
                product="u-blox GNSS",
                port_class=PortClass.GPS_KNOWN,
            )
        ]
        resolve.return_value = {}
        with patch("src.hal.usb_classifier.os.path.realpath", side_effect=lambda p: p):
            ports = list_serial_ports_with_stable_paths()
        self.assertEqual(ports[0].port_class, PortClass.GPS_KNOWN)
        from src.hal.usb_classifier import serial_port_held_hint

        hint = serial_port_held_hint(ports[0].port_class)
        self.assertIsNotNone(hint)
        self.assertIn("GPS", hint)


if __name__ == "__main__":
    unittest.main()
