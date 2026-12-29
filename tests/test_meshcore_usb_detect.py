"""Probe lifecycle regressions, using fake connections and no serial hardware."""
import asyncio
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.capture.meshcore_usb_detect import probe_meshcore_device
from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource


class TestProbeCleanup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = SimpleNamespace(
            commands=SimpleNamespace(send_device_query=AsyncMock(
                return_value=SimpleNamespace(type="OK"))),
            disconnect=AsyncMock(),
        )
        module = ModuleType("meshcore")
        module.MeshCore = SimpleNamespace(create_serial=AsyncMock(return_value=self.client))
        module.EventType = SimpleNamespace(ERROR="ERROR")
        self.module = module
        self.modules = patch.dict(sys.modules, {"meshcore": module})
        self.modules.start()
        self.addCleanup(self.modules.stop)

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
        self.assertFalse(await asyncio.wait_for(self.probe(), 1))
        self.client.disconnect.assert_awaited_once()

    async def test_failed_factory_does_not_disconnect_unowned_client(self):
        self.module.MeshCore.create_serial.side_effect = OSError("connect failure")
        self.assertFalse(await self.probe())
        self.client.disconnect.assert_not_awaited()

    async def test_pinned_port_bypasses_detection_with_auto_detect_enabled(self):
        source = MeshcoreUsbCaptureSource(serial_port="FAKE_PINNED_PORT", auto_detect=True)
        with patch("src.capture.meshcore_usb_detect.detect_meshcore_port", new_callable=AsyncMock) as detect:
            self.assertEqual(await source._resolve_port(), "FAKE_PINNED_PORT")
        detect.assert_not_awaited()
