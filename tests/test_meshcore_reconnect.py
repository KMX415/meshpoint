"""MeshCore USB reconnect on command timeout (javastraat port).

Credit: javastraat/meshpoint b04e91c / c1bc3b8
"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.transmit.meshcore_tx_client import MeshCoreTxClient, SendResult


class TestReconnectReentrancyGuard(unittest.IsolatedAsyncioTestCase):
    """_reconnect_in_progress serializes health vs timeout reconnects."""

    def test_serial_open_releases_boot_line_without_global_library_patch(self):
        from types import SimpleNamespace
        from src.capture.meshcore_serial import create_serial_connection

        class BaseConnection:
            def __init__(self, port, baudrate, cx_dly):
                self.port, self.baudrate, self.cx_dly = port, baudrate, cx_dly

            class MCSerialClientProtocol:
                def connection_made(self, transport):
                    transport.serial.rts = False
                    transport.base_called = True

        with patch.dict("sys.modules", {
            "meshcore.serial_cx": SimpleNamespace(SerialConnection=BaseConnection),
        }):
            for port in ["/dev/ttyACM7", "/dev/serial/by-id/selected-node", "COM12"]:
                with patch("serial.tools.list_ports.comports", return_value=[
                    SimpleNamespace(device=port, vid=0x10C4, pid=0xEA60),
                ]):
                    connection = create_serial_connection(port, 115200)
                transport = SimpleNamespace(serial=SimpleNamespace(rts=True, dtr=True))
                connection.MCSerialClientProtocol().connection_made(transport)
                self.assertTrue(transport.base_called)
                self.assertFalse(transport.serial.rts)
                self.assertFalse(transport.serial.dtr)
                self.assertEqual(connection.port, port)
            original = SimpleNamespace(serial=SimpleNamespace(rts=True, dtr=True))
            BaseConnection.MCSerialClientProtocol().connection_made(original)
            self.assertTrue(original.serial.dtr)
            with patch("serial.tools.list_ports.comports", return_value=[
                SimpleNamespace(device="COM12", vid=0x303A, pid=0x1001),
            ]):
                native = create_serial_connection("COM12", 115200)
            self.assertIs(type(native), BaseConnection)

    async def test_repeated_fetch_restarts_keep_one_subscription(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
        source = MeshcoreUsbCaptureSource()
        source._connected = True
        subscriptions = 1

        async def stop():
            nonlocal subscriptions
            subscriptions = 0
            await asyncio.sleep(0)

        async def start():
            nonlocal subscriptions
            subscriptions += 1
            self.assertEqual(subscriptions, 1)

        source._meshcore = MagicMock()
        source._meshcore.stop_auto_message_fetching = AsyncMock(side_effect=stop)
        source._meshcore.start_auto_message_fetching = AsyncMock(side_effect=start)
        await asyncio.gather(*(source.restart_auto_fetching() for _ in range(4)))
        self.assertEqual(subscriptions, 1)

    async def test_health_waits_for_tx_and_pauses_fetching(self):
        from types import SimpleNamespace
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
        source = MeshcoreUsbCaptureSource()
        source._connected = True
        source._meshcore = MagicMock()
        mc = source._meshcore
        order = []

        async def stop():
            order.append("stop")

        async def query():
            self.assertTrue(source._command_lock.locked())
            self.assertEqual(order[-1], "stop")
            order.append("query")
            return SimpleNamespace(type="info")

        async def start():
            order.append("start")

        mc.stop_auto_message_fetching = AsyncMock(side_effect=stop)
        mc.start_auto_message_fetching = AsyncMock(side_effect=start)
        mc.commands.send_device_query = AsyncMock(side_effect=query)
        client = MeshCoreTxClient()
        client.set_source(source)
        self.assertIs(source._command_lock, client._cmd_lock)
        with patch.dict("sys.modules", {"meshcore": SimpleNamespace(
            EventType=SimpleNamespace(ERROR="error", DEVICE_INFO="info"),
        )}):
            async with client._cmd_lock:
                task = asyncio.create_task(source._check_health())
                await asyncio.sleep(0)
                mc.commands.send_device_query.assert_not_awaited()
            self.assertTrue(await task)
        self.assertEqual(order, ["stop", "query", "stop", "start"])

    async def test_failed_connects_clean_up_owned_dispatcher_tasks(self):
        from types import SimpleNamespace
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        tasks = []
        instances = []

        class FailedConnection:
            def __init__(self, *args, **kwargs):
                self.task = None
                self.stop_auto_message_fetching = AsyncMock()
                instances.append(self)

            async def connect(self):
                self.task = asyncio.create_task(asyncio.Event().wait())
                tasks.append(self.task)
                await asyncio.sleep(0)
                raise OSError(5, "Input/output error")

            async def disconnect(self):
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass

        source = MeshcoreUsbCaptureSource()
        with patch.dict("sys.modules", {
            "meshcore": SimpleNamespace(MeshCore=FailedConnection, EventType=MagicMock()),
            "src.capture.meshcore_serial": SimpleNamespace(create_serial_connection=MagicMock()),
        }):
            for port in ["/dev/ttyACM7", "/dev/serial/by-id/another-radio", "COM12"]:
                with self.assertLogs("src.capture.meshcore_usb_source", level="WARNING") as logs:
                    await source._connect(port)
                self.assertFalse(source.connected)
                self.assertIsNone(source._meshcore)
                self.assertTrue(tasks[-1].done())
                self.assertIsNone(logs.records[-1].exc_info)
        self.assertEqual(len(instances), 3)

    async def test_cancelled_handshake_cleans_up_and_propagates_cancellation(self):
        from types import SimpleNamespace
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        instance = MagicMock()
        instance.connect = AsyncMock(side_effect=asyncio.CancelledError)
        instance.stop_auto_message_fetching = AsyncMock()
        instance.disconnect = AsyncMock()
        source = MeshcoreUsbCaptureSource()
        with patch.dict("sys.modules", {
            "meshcore": SimpleNamespace(MeshCore=MagicMock(return_value=instance), EventType=MagicMock()),
            "src.capture.meshcore_serial": SimpleNamespace(create_serial_connection=MagicMock()),
        }):
            with self.assertRaises(asyncio.CancelledError):
                await source._connect("/dev/serial/by-path/selected-radio")
        instance.disconnect.assert_awaited_once()
        self.assertFalse(source.connected)
        self.assertIsNone(source._meshcore)

    async def test_disconnect_event_marks_offline_without_counting_as_activity(self):
        from types import SimpleNamespace
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
        source = MeshcoreUsbCaptureSource()
        source._running = source._connected = True
        source._last_event_at = 123.0
        source._reconnect_until_connected = AsyncMock()
        event = SimpleNamespace(type=SimpleNamespace(name="DISCONNECTED", value="disconnected"))
        await source._on_event(event)
        await source._on_event(event)
        self.assertFalse(source.connected)
        self.assertEqual(source._last_event_at, 123.0)
        self.assertTrue(source._queue.empty())
        await source._reconnect_task
        source._reconnect_until_connected.assert_awaited_once()

    async def test_missing_usb_node_starts_recovery_without_active_probe(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
        source = MeshcoreUsbCaptureSource()
        source._running = source._connected = True
        source._resolved_port = "/dev/serial/by-path/test-companion"
        source._reconnect_until_connected = AsyncMock()
        source._check_health = AsyncMock()
        with patch("src.capture.meshcore_usb_source.os.name", "posix"), patch(
            "src.capture.meshcore_usb_source.os.path.exists", return_value=False,
        ):
            source._check_usb_presence()
            source._check_usb_presence()
        self.assertFalse(source.connected)
        await source._reconnect_task
        source._reconnect_until_connected.assert_awaited_once()
        source._check_health.assert_not_awaited()

    async def test_existing_device_is_not_reset_by_presence_check(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource
        source = MeshcoreUsbCaptureSource()
        source._connected = True
        source._resolved_port = "/dev/test-companion"
        source._trigger_reconnect = MagicMock()
        with patch("src.capture.meshcore_usb_source.os.name", "posix"), patch(
            "src.capture.meshcore_usb_source.os.path.exists", return_value=True,
        ):
            source._check_usb_presence()
        self.assertTrue(source.connected)
        source._trigger_reconnect.assert_not_called()

    async def _reconnect_with_ports(self, source, present, detected):
        """Run _reconnect() from ttyACM0; only ports in *present* exist.

        *detected* holds the auto-detect result of each search. Returns the
        ports passed to _connect() and to the DTR reset, and the detect mock.
        """
        source._running = True
        source._resolved_port = "/dev/ttyACM0"
        connects, resets = [], []

        async def fake_connect(port):
            connects.append(port)
            source._connected = port in present or len(connects) == 3

        async def fake_to_thread(_func, port, _baud):
            resets.append(port)

        source._connect = fake_connect  # type: ignore[assignment]
        module = "src.capture.meshcore_usb_source"
        with patch(f"{module}.asyncio.sleep", AsyncMock()), patch(
            f"{module}.asyncio.to_thread", fake_to_thread,
        ), patch(f"{module}.os.name", "posix"), patch(
            f"{module}.os.path.exists", side_effect=lambda p: p in present,
        ), patch(
            "src.capture.meshcore_usb_detect.detect_meshcore_port",
            AsyncMock(side_effect=detected),
        ) as detect:
            await source._reconnect()
        return connects, resets, detect

    async def test_reconnect_follows_companion_to_new_port_name(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource()
        connects, resets, _ = await self._reconnect_with_ports(
            source, {"/dev/ttyACM1"}, [None, "/dev/ttyACM1"],
        )
        self.assertEqual(connects, ["/dev/ttyACM0", "/dev/ttyACM1"])
        self.assertEqual(source._resolved_port, "/dev/ttyACM1")
        # The search just got an answer from it, so it needs no DTR reset.
        self.assertEqual(resets, [])

    async def test_reconnect_survives_a_failed_port_search(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource()
        connects, _, _ = await self._reconnect_with_ports(
            source, {"/dev/ttyACM1"}, [OSError("USB enumeration failed"), "/dev/ttyACM1"],
        )
        self.assertEqual(connects, ["/dev/ttyACM0", "/dev/ttyACM1"])
        self.assertTrue(source.connected)

    async def test_reconnect_keeps_pinned_port_when_it_is_missing(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource(serial_port="/dev/ttyACM0")
        connects, resets, detect = await self._reconnect_with_ports(
            source, {"/dev/ttyACM1"}, ["/dev/ttyACM1"],
        )
        self.assertEqual(connects, ["/dev/ttyACM0"] * 3)
        self.assertEqual(resets, ["/dev/ttyACM0"] * 2)
        detect.assert_not_awaited()

    async def test_reconnect_does_not_probe_while_port_exists(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource()
        connects, _, detect = await self._reconnect_with_ports(
            source, {"/dev/ttyACM0", "/dev/ttyACM1"}, ["/dev/ttyACM1"],
        )
        self.assertEqual(connects, ["/dev/ttyACM0"])
        detect.assert_not_awaited()

    async def test_reconnect_no_ops_while_already_in_progress(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource(
            serial_port="/dev/ttyFAKE", auto_detect=False
        )
        source._reconnect_in_progress = True
        source._disconnect = AsyncMock()  # type: ignore[method-assign]

        await source._reconnect()

        source._disconnect.assert_not_called()

    async def test_flag_is_set_during_and_cleared_after_a_real_run(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource(
            serial_port="/dev/ttyFAKE", auto_detect=False
        )
        source._running = True
        source._resolved_port = "/dev/ttyFAKE"
        flag_during_connect = None

        async def fake_disconnect():
            return None

        async def fake_connect(port):
            nonlocal flag_during_connect
            flag_during_connect = source._reconnect_in_progress
            source._connected = True

        source._disconnect = fake_disconnect  # type: ignore[method-assign]
        source._connect = fake_connect  # type: ignore[assignment]

        self.assertFalse(source._reconnect_in_progress)
        with patch(
            "src.capture.meshcore_usb_source.asyncio.sleep", AsyncMock()
        ):
            await source._reconnect()

        self.assertTrue(flag_during_connect)
        self.assertFalse(source._reconnect_in_progress)

    async def test_flag_clears_even_if_reconnect_raises(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource(
            serial_port="/dev/ttyFAKE", auto_detect=False
        )

        async def raise_disconnect():
            raise RuntimeError("boom")

        source._disconnect = raise_disconnect  # type: ignore[method-assign]

        with self.assertRaises(RuntimeError):
            await source._reconnect()

        self.assertFalse(source._reconnect_in_progress)

    async def test_trigger_reconnect_skips_when_already_in_progress(self):
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource(
            serial_port="/dev/ttyFAKE", auto_detect=False
        )
        source._connected = True
        source._reconnect_in_progress = True

        async def fake_health_loop():
            await asyncio.sleep(60)

        source._health_task = asyncio.create_task(fake_health_loop())

        try:
            source._trigger_reconnect("some command timed out")
            self.assertIsNotNone(source._health_task)
            self.assertFalse(source._health_task.done())
            self.assertIsNone(source._reconnect_task)
            self.assertTrue(source._connected)
        finally:
            source._health_task.cancel()
            try:
                await source._health_task
            except asyncio.CancelledError:
                pass


class TestReconnectChecksCompanionIdentity(unittest.IsolatedAsyncioTestCase):
    """The real connect, search and reconnect code against simulated ports."""

    OLD, NEW = "/dev/ttyACM0", "/dev/ttyACM1"
    OURS, OTHER = "aa" * 32, "bb" * 32

    async def _reconnect(self, payloads, *, attempts=3, on_reset=None, **options):
        """Reconnect a source that used companion OURS on OLD.

        *payloads* maps each existing port to its SELF_INFO, or to None for a
        device that does not answer. Records every opened and reset port, and
        the ports on which the synchronization callback ran.
        """
        from types import SimpleNamespace
        from src.capture.meshcore_usb_source import MeshcoreUsbCaptureSource

        source = MeshcoreUsbCaptureSource(**options)
        source._running = True
        source._resolved_port = self.OLD
        source._companion_key = self.OURS
        self.opened, self.reset, self.synced = [], [], []

        event_type = MagicMock()

        class FakeMeshCore:
            def __init__(self, connection, **_kwargs):
                self.port = connection.port
                self.stop = MagicMock()
                self.subscribe = MagicMock()
                self.unsubscribe = MagicMock()
                self.disconnect = AsyncMock()
                self.start_auto_message_fetching = AsyncMock()
                self.stop_auto_message_fetching = AsyncMock()
                self.commands = SimpleNamespace(send_device_query=AsyncMock(
                    return_value=SimpleNamespace(type="info", payload={}),
                ))

            async def connect(self):
                payload = payloads.get(self.port)
                return None if payload is None else SimpleNamespace(
                    type=event_type.SELF_INFO, payload=payload,
                )

        def open_port(port, *_args, **_kwargs):
            self.opened.append(port)
            return SimpleNamespace(port=port, disconnect=AsyncMock())

        async def synchronize():
            self.synced.append(source._resolved_port)

        async def fake_to_thread(_func, port, _baud):
            self.reset.append(port)
            if on_reset:
                on_reset()

        delays = 0

        async def fake_backoff(_delay):
            nonlocal delays
            delays += 1
            source._running = delays <= attempts

        source.set_connected_callback(synchronize)
        # The boot wait after a reset is not a retry, so do not count it.
        source._companion_boot_time = 0
        module = "src.capture.meshcore_usb_source"

        async def fake_sleep(delay):
            if delay:
                await fake_backoff(delay)

        with patch.dict("sys.modules", {
            "meshcore": SimpleNamespace(MeshCore=FakeMeshCore, EventType=event_type),
        }), patch(
            "src.capture.meshcore_serial.create_serial_connection", open_port,
        ), patch(f"{module}.asyncio.sleep", fake_sleep), patch(
            f"{module}.asyncio.to_thread", fake_to_thread,
        ), patch(f"{module}.os.name", "posix"), patch(
            f"{module}.os.path.exists", side_effect=lambda p: p in payloads,
        ), patch(
            "src.capture.meshcore_usb_detect.glob.glob",
            side_effect=lambda pattern: (
                sorted(payloads) if "ACM" in pattern else []
            ),
        ), patch(
            "src.capture.meshcore_usb_detect.UsbPortClassifier",
        ):
            await source._reconnect()
        pending = [
            t for t in asyncio.all_tasks() if t.get_name() == "meshcore-on-connected"
        ]
        await asyncio.gather(*pending)
        return source

    async def test_swapped_companions_follow_the_original(self):
        source = await self._reconnect({
            self.OLD: {"public_key": self.OTHER}, self.NEW: {"public_key": self.OURS},
        })
        self.assertTrue(source.connected)
        self.assertEqual(source._resolved_port, self.NEW)
        self.assertEqual(self.synced, [self.NEW])
        self.assertEqual(self.reset, [])

    async def test_original_is_found_while_another_device_holds_its_port(self):
        source = await self._reconnect({
            self.OLD: None, self.NEW: {"public_key": self.OURS},
        })
        self.assertEqual(source._resolved_port, self.NEW)
        self.assertEqual(self.synced, [self.NEW])
        self.assertEqual(self.reset, [])

    async def test_wrong_or_missing_identity_is_never_accepted(self):
        for payload in ({"public_key": self.OTHER}, {"public_key": None}, {}):
            for options in ({}, {"serial_port": self.OLD}):
                with self.subTest(payload=payload, options=options):
                    source = await self._reconnect({self.OLD: payload}, **options)
                    self.assertFalse(source.connected)
                    self.assertIsNone(source._meshcore)
                    self.assertEqual(source._companion_key, self.OURS)
                    self.assertEqual(self.synced, [])
                    self.assertEqual(self.reset, [])

    async def test_companion_changed_between_search_and_connection(self):
        payloads = {self.NEW: {"public_key": self.OURS}}
        from src.capture import meshcore_usb_detect
        probe = meshcore_usb_detect.probe_meshcore_device

        async def probe_then_swap(*args, **kwargs):
            found = await probe(*args, **kwargs)
            payloads[self.NEW] = {"public_key": self.OTHER}
            return found

        with patch.object(
            meshcore_usb_detect, "probe_meshcore_device", probe_then_swap,
        ):
            source = await self._reconnect(payloads, attempts=1)
        self.assertEqual(self.opened, [self.NEW, self.NEW])
        self.assertFalse(source.connected)
        self.assertEqual(source._companion_key, self.OURS)
        self.assertEqual(self.synced, [])

    async def test_pinned_port_does_not_search_for_a_moved_companion(self):
        source = await self._reconnect(
            {self.OLD: {"public_key": self.OTHER}, self.NEW: {"public_key": self.OURS}},
            serial_port=self.OLD,
        )
        self.assertFalse(source.connected)
        self.assertEqual(self.opened, [self.OLD] * 3)

    async def test_silent_companion_is_still_reset_on_its_own_port(self):
        payloads = {self.OLD: None}
        source = await self._reconnect(
            payloads,
            on_reset=lambda: payloads.update({self.OLD: {"public_key": self.OURS}}),
        )
        self.assertTrue(source.connected)
        self.assertEqual(self.reset, [self.OLD])

    async def test_port_now_reserved_is_not_opened_or_reset(self):
        for options in ({}, {"serial_port": self.OLD}):
            with self.subTest(options=options):
                source = await self._reconnect(
                    {self.OLD: {"public_key": self.OURS}},
                    exclude_ports=frozenset({self.OLD}), **options,
                )
                self.assertFalse(source.connected)
                self.assertEqual(self.opened, [])
                self.assertEqual(self.reset, [])

    async def test_original_is_found_at_once_when_its_old_port_is_reserved(self):
        source = await self._reconnect(
            {self.OLD: None, self.NEW: {"public_key": self.OURS}},
            attempts=1, exclude_ports=frozenset({self.OLD}),
        )
        self.assertTrue(source.connected)
        self.assertNotIn(self.OLD, self.opened)

    async def test_network_companion_may_be_replaced(self):
        from types import SimpleNamespace

        with patch.dict("sys.modules", {"meshcore.tcp_cx": SimpleNamespace(
            TCPConnection=lambda *_a: SimpleNamespace(port="tcp"),
        )}):
            source = await self._reconnect(
                {"tcp": {"public_key": self.OTHER}}, connection_type="tcp",
            )
        self.assertTrue(source.connected)

    async def test_port_that_becomes_reserved_during_the_reset_is_not_opened(self):
        link = "/dev/serial/by-id/another-service"
        links = {}
        with patch(
            "src.capture.meshcore_usb_detect.os.path.realpath",
            side_effect=lambda p: links.get(p, p),
        ):
            await self._reconnect(
                {self.OLD: None}, attempts=2, serial_port=self.OLD,
                exclude_ports=frozenset({link}),
                on_reset=lambda: links.update({link: self.OLD}),
            )
        self.assertEqual(self.reset, [self.OLD])
        self.assertEqual(self.opened, [self.OLD])

    async def test_other_companion_that_answers_the_search_is_not_reset(self):
        # Silent on the first try, then it answers the search with its own key.
        payloads = {self.OLD: None}
        from src.capture import meshcore_usb_detect
        detect = meshcore_usb_detect.detect_meshcore_port

        async def answer_search_only(*args, **kwargs):
            payloads[self.OLD] = {"public_key": self.OTHER}
            try:
                return await detect(*args, **kwargs)
            finally:
                payloads[self.OLD] = None

        with patch.object(
            meshcore_usb_detect, "detect_meshcore_port", answer_search_only,
        ):
            source = await self._reconnect(payloads)
        self.assertFalse(source.connected)
        self.assertEqual(self.reset, [])
        self.assertEqual(self.synced, [])

    async def test_silent_companion_is_reset_while_another_one_answers_elsewhere(self):
        payloads = {self.OLD: None, self.NEW: {"public_key": self.OTHER}}
        source = await self._reconnect(
            payloads,
            on_reset=lambda: payloads.update({self.OLD: {"public_key": self.OURS}}),
        )
        self.assertTrue(source.connected)
        self.assertEqual(self.reset, [self.OLD])

    async def test_moved_companion_that_goes_silent_is_still_reset(self):
        payloads = {
            self.OLD: {"public_key": self.OTHER}, self.NEW: {"public_key": self.OURS},
        }
        from src.capture import meshcore_usb_detect
        probe = meshcore_usb_detect.probe_meshcore_device

        async def probe_then_go_silent(port, *args, **kwargs):
            found = await probe(port, *args, **kwargs)
            if found:
                payloads[port] = None
            return found

        with patch.object(
            meshcore_usb_detect, "probe_meshcore_device", probe_then_go_silent,
        ):
            await self._reconnect(payloads)
        self.assertEqual(self.reset, [self.NEW])

    async def test_port_reserved_during_the_search_is_not_probed(self):
        link = "/dev/serial/by-id/another-service"
        links = {link: "/dev/ttyUSB5"}
        from src.capture import meshcore_usb_detect
        probe = meshcore_usb_detect.probe_meshcore_device

        async def move_link_after_probe(*args, **kwargs):
            found = await probe(*args, **kwargs)
            links[link] = self.NEW
            return found

        with patch(
            "src.capture.meshcore_usb_detect.os.path.realpath",
            side_effect=lambda p: links.get(p, p),
        ), patch.object(
            meshcore_usb_detect, "probe_meshcore_device", move_link_after_probe,
        ):
            await self._reconnect(
                {self.OLD: None, self.NEW: {"public_key": self.OURS}},
                exclude_ports=frozenset({link}),
            )
        self.assertIn(self.OLD, self.opened)
        self.assertNotIn(self.NEW, self.opened)


class TestTxClientTimeoutTriggersReconnect(unittest.IsolatedAsyncioTestCase):
    """TxClient command timeouts kick the bound USB source."""

    async def test_set_name_timeout_sets_timed_out_and_triggers(self):
        client = MeshCoreTxClient()
        source = MagicMock()
        source._connected = True
        source._meshcore = MagicMock()
        source._meshcore.commands.set_name = AsyncMock()
        source._meshcore.self_info = {"name": "old-name"}
        source._trigger_reconnect = MagicMock()
        client.set_source(source)

        meshcore_mod = MagicMock()
        meshcore_mod.EventType = MagicMock()

        async def raise_timeout(coro, *_args, **_kwargs):
            if hasattr(coro, "close"):
                coro.close()
            raise asyncio.TimeoutError()

        with patch.dict("sys.modules", {"meshcore": meshcore_mod}):
            with patch(
                "src.transmit.meshcore_tx_client.asyncio.wait_for",
                side_effect=raise_timeout,
            ):
                result = await client.set_companion_name("Mesh Lab East")

        self.assertFalse(result.success)
        self.assertTrue(result.timed_out)
        source._trigger_reconnect.assert_called_once_with("set_name timed out")
        self.assertEqual(source._meshcore.self_info["name"], "old-name")

    async def test_channel_send_timeout_triggers(self):
        client = MeshCoreTxClient()
        source = MagicMock()
        source._connected = True
        source._meshcore = MagicMock()
        source._meshcore.commands.send_chan_msg = AsyncMock()
        source._trigger_reconnect = MagicMock()
        client.set_source(source)

        async def raise_timeout(coro, *_args, **_kwargs):
            if hasattr(coro, "close"):
                coro.close()
            raise asyncio.TimeoutError()

        with patch(
            "src.transmit.meshcore_tx_client.asyncio.wait_for",
            side_effect=raise_timeout,
        ):
            result = await client.send_channel_message(0, "hi")

        self.assertTrue(result.timed_out)
        source._trigger_reconnect.assert_called_once_with("Send timed out")

    async def test_firmware_error_does_not_set_timed_out(self):
        result = SendResult(success=False, error="rejected", timed_out=False)
        self.assertFalse(result.timed_out)

    async def test_set_radio_success_triggers_reconnect(self):
        from src.transmit.meshcore_exclusive_radio import (
            MeshcoreExclusiveRadioApply,
        )

        client = MeshCoreTxClient()
        source = MagicMock()
        source._connected = True
        source._meshcore = MagicMock()
        client.set_source(source)

        with patch.object(
            MeshcoreExclusiveRadioApply,
            "apply_via_source",
            new=AsyncMock(
                return_value=SendResult(success=True, event_type="set_radio")
            ),
        ) as apply:
            result = await client.set_radio_params(910.525, 62.5, 7, 5)

        self.assertTrue(result.success)
        apply.assert_awaited_once()



if __name__ == "__main__":
    unittest.main()
