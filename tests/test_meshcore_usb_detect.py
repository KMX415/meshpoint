"""Probe lifecycle regressions, using fake connections and no serial hardware."""
import asyncio
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.capture.meshcore_usb_detect import (
    detect_meshcore_port,
    find_serial_candidates,
    ports_used_by_other_services,
    probe_meshcore_device,
)
from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
from src.config import AppConfig, SerialDeviceConfig

_CONNECTION = "src.capture.meshcore_serial.create_serial_connection"


class TestProbeCleanup(unittest.IsolatedAsyncioTestCase):
    event_type = MagicMock(ERROR="ERROR")

    def self_info(self, key):
        return SimpleNamespace(
            type=self.event_type.SELF_INFO, payload={"public_key": key * 32},
        )

    def setUp(self):
        self.client = SimpleNamespace(
            commands=SimpleNamespace(send_device_query=AsyncMock(
                return_value=SimpleNamespace(type="OK"))),
            connect=AsyncMock(return_value=self.self_info("aa")),
            disconnect=AsyncMock(),
            stop=lambda: None,
        )
        module = ModuleType("meshcore")
        module.MeshCore = lambda connection, **_: self.client
        module.EventType = self.event_type
        self.module = module
        self.modules = patch.dict(sys.modules, {"meshcore": module})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        factory = patch(_CONNECTION, return_value=SimpleNamespace(disconnect=AsyncMock()))
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    async def probe(self):
        return await probe_meshcore_device("FAKE_PORT", timeout=0.02)

    async def test_success_and_error_response_disconnect(self):
        for response, expected in [("OK", True), ("ERROR", False)]:
            with self.subTest(response=response):
                self.client.disconnect.reset_mock()
                self.client.commands.send_device_query.return_value = SimpleNamespace(type=response)
                self.assertEqual(await self.probe(), expected)
                self.client.disconnect.assert_awaited_once()

    async def test_query_exception_disconnects(self):
        self.client.commands.send_device_query.side_effect = OSError("dummy failure")
        self.assertFalse(await self.probe())
        self.client.disconnect.assert_awaited_once()

    async def test_query_timeout_disconnects(self):
        async def blocked():
            await asyncio.Event().wait()
        self.client.commands.send_device_query.side_effect = blocked
        self.assertFalse(await self.probe())
        self.client.disconnect.assert_awaited_once()

    async def test_cancellation_disconnects_before_propagating(self):
        entered = asyncio.Event()
        released = asyncio.Event()

        async def query():
            entered.set()
            await asyncio.Event().wait()

        async def disconnect():
            await asyncio.sleep(0)
            released.set()

        self.client.commands.send_device_query.side_effect = query
        self.client.disconnect.side_effect = disconnect
        task = asyncio.create_task(probe_meshcore_device("FAKE_PORT"))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(released.is_set())
        self.client.disconnect.assert_awaited_once()

    async def test_cleanup_exception_does_not_mask_cancellation(self):
        self.client.commands.send_device_query.side_effect = asyncio.CancelledError
        self.client.disconnect.side_effect = OSError("cleanup failure")
        with self.assertRaises(asyncio.CancelledError):
            await self.probe()
        self.client.disconnect.assert_awaited_once()

    async def test_cleanup_failure_is_not_reported_as_success(self):
        self.client.disconnect.side_effect = OSError("cleanup failure")
        self.assertFalse(await self.probe())

    async def test_cleanup_timeout_is_bounded(self):
        async def blocked():
            await asyncio.Event().wait()
        self.client.disconnect.side_effect = blocked
        self.client.stop = MagicMock()
        self.assertFalse(await asyncio.wait_for(self.probe(), 1))
        self.client.disconnect.assert_awaited_once()
        self.client.stop.assert_called_once()

    async def test_failed_factory_does_not_disconnect_unowned_client(self):
        self.factory.side_effect = OSError("connect failure")
        self.assertFalse(await self.probe())
        self.client.disconnect.assert_not_awaited()

    async def test_pinned_port_bypasses_detection_with_auto_detect_enabled(self):
        source = MeshcoreUsbCaptureSource(serial_port="FAKE_PINNED_PORT", auto_detect=True)
        with patch("src.capture.meshcore_usb_detect.detect_meshcore_port", new_callable=AsyncMock) as detect:
            self.assertEqual(await source._resolve_port(), "FAKE_PINNED_PORT")
        detect.assert_not_awaited()

    async def test_failed_handshake_disconnects(self):
        self.client.connect.return_value = None
        self.assertFalse(await self.probe())
        self.client.disconnect.assert_awaited_once()

    async def test_detection_skips_a_different_companion(self):
        keys = {"/dev/ttyACM0": "bb", "/dev/ttyACM1": "aa"}

        def connect_to(port, _baud, *, compatibility):
            self.client.connect.return_value = self.self_info(keys[port])
            return SimpleNamespace(disconnect=AsyncMock())

        self.factory.side_effect = connect_to
        with patch(
            "src.capture.meshcore_usb_detect.find_serial_candidates", return_value=sorted(keys),
        ):
            self.assertEqual(await detect_meshcore_port(expected_key="aa" * 32), "/dev/ttyACM1")
            self.assertIsNone(await detect_meshcore_port(expected_key="cc" * 32))
            self.assertEqual(await detect_meshcore_port(), "/dev/ttyACM0")

    async def test_source_passes_its_settings_to_detection(self):
        source = MeshcoreUsbCaptureSource(
            baud_rate=57600, serial_compatibility="library_default",
            exclude_ports=frozenset({"/dev/ttyUSB7"}),
        )
        source._companion_key = "aa" * 32
        with patch(
            "src.capture.meshcore_usb_detect.find_serial_candidates", return_value=["/dev/ttyACM0"],
        ) as candidates:
            self.assertEqual(await source._resolve_port(), "/dev/ttyACM0")
            source._companion_key = "bb" * 32
            self.assertIsNone(await source._resolve_port())
        candidates.assert_called_with(frozenset({"/dev/ttyUSB7"}))
        self.factory.assert_called_with(
            "/dev/ttyACM0", 57600, compatibility="library_default",
        )


    async def test_connecting_remembers_the_companion(self):
        source = MeshcoreUsbCaptureSource()
        await source._connect("FAKE_PORT")
        self.assertEqual(source._companion_key, "aa" * 32)


class TestProbeLeavesNoTasks(unittest.IsolatedAsyncioTestCase):
    """Uses the real SDK: its dispatcher starts before the port is opened."""

    async def _probe(self, connect, cancel=False):
        connection = SimpleNamespace(
            connect=connect, disconnect=AsyncMock(), send=AsyncMock(),
            set_reader=lambda reader: None, set_disconnect_callback=lambda callback: None,
        )
        before = asyncio.all_tasks()
        with patch(_CONNECTION, return_value=connection):
            task = asyncio.create_task(probe_meshcore_device("FAKE_PORT", timeout=0.05))
            if cancel:
                await asyncio.sleep(0.01)
                task.cancel()
            result = (await asyncio.gather(task, return_exceptions=True))[0]
        self.assertEqual(asyncio.all_tasks() - before, set())
        connection.disconnect.assert_awaited()
        return result

    async def test_failed_timed_out_and_silent_connections(self):
        async def hang():
            await asyncio.Event().wait()

        for name, connect in (
            ("busy", AsyncMock(side_effect=OSError("busy"))),
            ("not opened", AsyncMock(return_value=None)),
            ("hangs while opening", hang),
            ("opens but never answers", AsyncMock(return_value="FAKE_PORT")),
        ):
            with self.subTest(name):
                self.assertIs(await self._probe(connect), False)

    async def test_cancelled_connection(self):
        async def hang():
            await asyncio.Event().wait()

        self.assertIsInstance(await self._probe(hang, cancel=True), asyncio.CancelledError)


class TestPortsUsedByOtherServices(unittest.TestCase):
    def test_only_active_services_reserve_ports(self):
        config = AppConfig()
        config.capture.serial_port = "/dev/ttyUSB0"
        config.relay.serial_port = "/dev/ttyUSB1"
        config.transmit.enabled = False
        self.assertEqual(ports_used_by_other_services(config), frozenset())

        config.capture.sources = ["serial", "meshcore_usb"]
        config.relay.enabled = True
        self.assertEqual(
            ports_used_by_other_services(config), {"/dev/ttyUSB0", "/dev/ttyUSB1"},
        )

        config.transmit.enabled = True
        config.capture.serial = [
            SerialDeviceConfig(serial_port="/dev/ttyUSB2"), SerialDeviceConfig(serial_port=" "),
        ]
        self.assertEqual(ports_used_by_other_services(config), {"/dev/ttyUSB2"})

    def test_stable_link_excludes_the_device_it_points_to(self):
        links = {"/dev/serial/by-id/radio": "/dev/ttyUSB0"}
        module = "src.capture.meshcore_usb_detect"
        with patch(f"{module}.glob.glob", side_effect=[["/dev/ttyUSB0"], ["/dev/ttyACM0"]]), patch(
            f"{module}.os.path.realpath", side_effect=lambda p: links.get(p, p),
        ), patch(f"{module}.UsbPortClassifier.list_ports", return_value=[]):
            self.assertEqual(
                find_serial_candidates(frozenset(links)), ["/dev/ttyACM0"],
            )

    def test_both_entry_points_reserve_the_ports(self):
        from src import main
        from src.api import server

        config = AppConfig()
        config.capture.sources = ["serial", "meshcore_usb"]
        config.capture.serial_port = "/dev/ttyUSB0"
        for entry in (main, server):
            coordinator = MagicMock()
            entry._add_meshcore_usb_source(coordinator, config)
            source = coordinator.capture_coordinator.add_source.call_args.args[0]
            self.assertEqual(source._exclude_ports, {"/dev/ttyUSB0"})
