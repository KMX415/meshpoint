"""Capture source for MeshCore USB nodes.

Connects to a MeshCore companion radio via USB serial using the
``meshcore`` Python library, subscribes to incoming events, and
yields them as RawCapture objects for the pipeline.

Includes auto-reconnect with exponential backoff and a periodic
health check so the source self-heals after serial disconnects.

Events are JSON-serialised and decoded downstream by
``meshcore_event_adapter.adapt_event``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import struct
import time
from contextlib import suppress
from dataclasses import replace
from typing import AsyncIterator, Optional
from weakref import WeakSet

from src.api.public_advert import candidate_after
from src.capture.base import CaptureSource
from src.capture.meshcore_serial import serial_identity
from src.models.packet import Protocol, RawCapture
from src.models.signal import SignalMetrics

logger = logging.getLogger(__name__)

_EMPTY_SIGNAL = SignalMetrics(
    rssi=-120.0, snr=0.0, frequency_mhz=0.0,
    spreading_factor=0, bandwidth_khz=0.0, coding_rate="N/A",
)

_HEALTH_CHECK_INTERVAL_SECONDS = 180
_HEALTH_CHECK_RETRY_DELAY_SECONDS = 20
_HEALTH_CHECK_MAX_FAILURES = 2
_RECENT_EVENT_HEALTHY_WINDOW_SECONDS = 120
_MESHCORE_COMMAND_TIMEOUT_SECONDS = 12.0
_HEALTH_CHECK_TIMEOUT_SECONDS = 15.0
_RECONNECT_BASE_DELAY_SECONDS = 5
_RECONNECT_MAX_DELAY_SECONDS = 60
# Cover the initial boot window with bounded attempts. Keep watching for
# new USB devices without repeatedly opening an unrelated, unchanged tty.
_DISCOVERY_ATTEMPTS = 5
_DISCOVERY_TIMEOUT_SECONDS = 5.0


def _public_serial_target(port: str) -> str | None:
    """Keep alias resolution local to reporting, independent of capture health."""
    try:
        target = os.path.realpath(port) if os.name == "posix" else port
        if re.fullmatch(r"/dev/tty(?:USB|ACM)[0-9]+|COM[0-9]+", target):
            return target
    except (OSError, TypeError, ValueError):
        pass
    return None


class _PublicLogSession:
    """Observe one clean SDK serial session before asynchronous event dispatch."""

    _used = WeakSet()

    def __init__(self, source):
        from meshcore import MeshCore
        from meshcore.serial_cx import SerialConnection

        self.source = source
        self.mc = source._meshcore
        self.cx = cx = self.mc.connection_manager.connection
        if (
            type(self.mc) is not MeshCore
            or not isinstance(cx, SerialConnection)  # includes our CP210x subclass
            or cx in self._used
            or cx.header or cx.inframe or cx.frame_expected_size
            or cx.reader is not self.mc._reader
            or not callable(cx.reader.handle_rx)
            or not callable(cx._disconnect_callback)
            or not callable(cx.set_reader)
            or not callable(cx.set_disconnect_callback)
        ):
            raise ValueError("No clean serial reader")
        # Compare against the pre-open target even when attaching the observer
        # later. A stable by-id alias can point elsewhere during a handshake.
        self.target = source._public_target
        if self.target is None:
            raise ValueError("Unsupported serial port")
        self.transport = cx.transport
        self.serial = self.transport.serial
        self.reader = cx.reader
        self.disconnect = cx._disconnect_callback
        self.loss_hook = self._loss
        self.started = int(time.time())
        if not self._live():
            raise ValueError("Inactive serial connection")
        self._used.add(cx)

    def attach(self):
        self.cx.set_reader(self)
        self.cx.set_disconnect_callback(self.loss_hook)

    def _live(self):
        s, c, t = self.source, self.cx, self.transport
        return (
            s.connection_type == "serial" and s.is_running and s.connected
            and s._meshcore is self.mc and self.mc.is_connected
            and self.mc.connection_manager.connection is c
            and self.mc.connection_manager.auto_reconnect is False
            and c.transport is t and not t.is_closing()
            and c._connected_event.is_set()
            and t.serial is self.serial and self.serial.is_open
            and s._resolved_port == c.port == self.serial.port
            and (s._configured_port == c.port
                 or (s._configured_port in (None, "") and s._auto_detect is True))
            and self.target == s._public_target == _public_serial_target(c.port)
        )

    def active(self) -> bool:
        if self.source._public_session is not self:
            return False
        try:
            if (self.cx.reader is self and self.cx._disconnect_callback is self.loss_hook
                    and self._live()):
                return True
        except Exception:
            pass
        self.detach()
        return False

    def detach(self):
        if self.source._public_session is self:
            self.source._public_session = None
        # Revoke before restoring SDK callbacks. Never replace someone else's hook.
        with suppress(Exception):
            if self.cx.reader is self:
                self.cx.set_reader(self.reader)
        with suppress(Exception):
            if self.cx._disconnect_callback is self.loss_hook:
                self.cx.set_disconnect_callback(self.disconnect)

    def _loss(self, *args, **kwargs):
        self.detach()
        return self.disconnect(*args, **kwargs)

    def handle_rx(self, data):
        # The SDK calls this synchronously and schedules the returned coroutine.
        # Always delegate exactly once, even when publication is unavailable.
        try:
            if (self.active() and self.cx.inframe is data
                    and self.cx.header == b">" + len(data).to_bytes(2, "little")
                    and self.cx.frame_expected_size == len(data)
                    and candidate_after(data, self.started)):
                self.source._public_log_callback(self, bytes(data))
        except Exception:
            self.detach()
        return self.reader.handle_rx(data)


class MeshcoreUsbCaptureSource(CaptureSource):
    """Receives packets from a MeshCore device connected via USB serial."""

    def __init__(
        self,
        serial_port: Optional[str] = None,
        baud_rate: int = 115200,
        auto_detect: bool = True,
        connection_type: str = "serial",
        tcp_host: str = "127.0.0.1",
        tcp_port: int = 5000,
        companion_boot_time: float = 2.0,
        serial_compatibility: str = "automatic",
        exclude_ports: frozenset[str] = frozenset(),
    ):
        if connection_type not in ("serial", "tcp"):
            raise ValueError("Unknown MeshCore transport")
        if connection_type == "tcp" and (not tcp_host or not 1 <= tcp_port <= 65535):
            raise ValueError("Invalid MeshCore TCP endpoint")
        if not isinstance(companion_boot_time, (int, float)) or not 2 <= companion_boot_time <= 60:
            raise ValueError("Invalid MeshCore companion boot time, must be 2-60 seconds.")
        self.connection_type = connection_type
        self._tcp_host, self._tcp_port = tcp_host, tcp_port
        self._configured_port = serial_port
        self._baud_rate = baud_rate
        self._auto_detect = auto_detect
        self._companion_boot_time = companion_boot_time
        self._serial_compatibility = serial_compatibility
        self._exclude_ports = exclude_ports
        self.discovery_lock = asyncio.Lock()
        self.late_attach = False
        self._probe_counts: dict[str, tuple[int | None, int]] = {}
        self._meshcore = None
        self._serial_identity: str | None = None
        # The first companion identified since start(). Kept across failed
        # connections and retries, so another radio cannot take its place.
        self._companion_key: str | None = None
        self._wrong_companion = False
        # Only Set Radio binds recovery to a specific companion. Keep this
        # across failed retries until the original is fully attached again.
        self._radio_recovery_key: str | None = None
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._running = False
        self._connected = False
        self._subscriptions: list = []
        self._resolved_port: Optional[str] = None
        self._health_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        # Two triggers can race (health-check inline _reconnect vs
        # command-timeout _trigger_reconnect). Guard serializes them.
        # Credit: javastraat/meshpoint c1bc3b8
        self._reconnect_in_progress: bool = False
        self._last_rf_signal: Optional[SignalMetrics] = None
        self._last_event_at: float = 0.0
        self._last_device_info: Optional[dict] = None
        self._on_connected_callback = None
        self._connected_task: Optional[asyncio.Task] = None
        self._rx_log_callback = None
        self._public_log_callback = None
        self._public_session = None
        self._public_target = None
        self._recent_raw_adverts = {}
        self._ack_callback = None
        self._command_lock = asyncio.Lock()
        self._auto_fetch_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return "meshcore_usb"

    @property
    def connected(self) -> bool:
        """True while the MeshCore companion serial session is live."""
        return self._connected

    @property
    def last_device_info(self) -> Optional[dict]:
        """Cached DEVICE_INFO (version / model / build), if queried."""
        return self._last_device_info

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self) -> None:
        if self._running:
            return
        self._retire_public_session()
        if self.connection_type == "serial" and not (self._configured_port or self._auto_detect):
            return

        # The coordinator creates one reader. Keep it alive while waiting
        # for the USB bus or for a companion that boots after the service.
        self._running = True
        self._resolved_port = None
        self._companion_key = None
        self._wrong_companion = False
        self.late_attach = False
        self._probe_counts.clear()
        try:
            self._resolved_port = await self._resolve_port() or self._resolved_port
            if self._resolved_port and not self._connected:
                await self._connect(self._resolved_port)
        except (Exception, asyncio.CancelledError):
            self._running = False
            raise

        if self._connected:
            self._health_task = asyncio.create_task(
                self._health_check_loop(), name="meshcore-health"
            )
            return

        if not self._running:
            return
        self.late_attach = True
        logger.info("Waiting for MeshCore companion in the background")
        self._reconnect_task = asyncio.create_task(
            self._reconnect_until_connected(),
            name="meshcore-initial-reconnect",
        )

    async def stop(self) -> None:
        self._retire_public_session()
        self._running = False
        if self._reconnect_task:
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
            self._reconnect_task = None
        if self._health_task:
            self._health_task.cancel()
            try:
                await self._health_task
            except asyncio.CancelledError:
                pass
            self._health_task = None
        await self._disconnect()
        logger.info("MeshCore USB source stopped")

    async def _reconnect_until_connected(self) -> None:
        """Background reconnect after a failed initial handshake.

        Promotes itself to the standard health-check loop once connected
        so subsequent disconnects are handled normally.
        """
        try:
            await self._reconnect()
            if self._running and self._connected:
                self._health_task = asyncio.create_task(
                    self._health_check_loop(), name="meshcore-health"
                )
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("MeshCore USB initial reconnect loop error")

    async def packets(self) -> AsyncIterator[RawCapture]:
        if not self._running:
            return
        while self._running:
            try:
                event = await asyncio.wait_for(
                    self._queue.get(), timeout=1.0
                )
                if getattr(getattr(event, "type", None), "value", None) == "rx_log_data" and self._rx_log_callback:
                    try:
                        await self._rx_log_callback(event.payload)
                    except Exception:
                        logger.exception("MeshCore repeat observation failed")
                raw = self._wrap_event(event)
                if getattr(getattr(event, "type", None), "value", None) == "acknowledgement" and self._ack_callback:
                    try:
                        await self._ack_callback(event.payload)
                    except Exception:
                        logger.exception("MeshCore delivery observation failed")
                if raw is not None:
                    yield raw
            except asyncio.TimeoutError:
                self._check_usb_presence()
                continue

    def _check_usb_presence(self) -> None:
        """Detect removed Linux USB nodes without probing or resetting the radio."""
        if (self._connected and self._resolved_port
                and self._resolved_port.startswith("/dev/")
                and os.name == "posix" and not os.path.exists(self._resolved_port)):
            self._trigger_reconnect("USB device removed")

    def port_available(self, port: str) -> bool:
        from src.capture.meshcore_usb_detect import serial_port_available

        return serial_port_available(port, self._exclude_ports)

    def _reset_if_available(self, port: str, baud: int) -> None:
        # A queued reset can outlive a USB reassignment or a capture stop.
        from src.capture.meshcore_dtr import pulse_dtr_reset

        if (self._running and self._resolved_port == port
                and self._radio_recovery_key is None and self.port_available(port)):
            pulse_dtr_reset(port, baud)

    async def _connect(self, port: str, *, discovering: bool = False) -> None:
        self._retire_public_session()
        connection = None
        try:
            from meshcore import MeshCore, EventType
            from src.capture.meshcore_serial import create_serial_connection

            # Retain ownership before connecting: create_serial() can raise
            # after starting its dispatcher without returning the instance.
            if self.connection_type == "tcp":
                from meshcore.tcp_cx import TCPConnection
                connection = TCPConnection(self._tcp_host, self._tcp_port)
            else:
                if not self.port_available(port):
                    return
                self._public_target = _public_serial_target(port)
                connection = create_serial_connection(
                    port, self._baud_rate, compatibility=self._serial_compatibility,
                )
            self._meshcore = MeshCore(
                connection,
                default_timeout=_MESHCORE_COMMAND_TIMEOUT_SECONDS,
            )
            if discovering:
                response = await asyncio.wait_for(self._meshcore.connect(), _DISCOVERY_TIMEOUT_SECONDS)
            else:
                response = await self._meshcore.connect()
            if response is None:
                await self._disconnect()
                logger.error(
                    "MeshCore companion handshake failed on %s. "
                    "Verify the device is running Companion USB firmware "
                    "and that no other process is holding the port.",
                    port,
                )
                return

            identity = serial_identity(response) if self.connection_type == "serial" else None
            if self._radio_recovery_key is not None and identity != self._radio_recovery_key:
                await self._disconnect()
                logger.warning("Set Radio recovery waiting for the original MeshCore companion")
                return

            if self._companion_key and identity != self._companion_key:
                if port == self._resolved_port:
                    self._wrong_companion = True
                await self._disconnect()
                logger.warning(
                    "MeshCore device on %s is not the companion used before; "
                    "not using it. Restart Meshpoint if you replaced the "
                    "radio on purpose.", port,
                )
                return

            if discovering and not identity:
                await self._disconnect()
                return
            if identity:
                # Remember it now: a later step can still fail.
                self._companion_key = identity
                self._resolved_port = port
                self._wrong_companion = False
            verified = await self._cache_device_info_on_connect()
            if ((discovering and (not verified or not self._running))
                    or (self.connection_type == "serial" and not self.port_available(port))):
                await self._disconnect()
                return

            for event_type in (
                EventType.RX_LOG_DATA,
                EventType.ACK,
                EventType.RAW_DATA,
                EventType.CONTACT_MSG_RECV,
                EventType.CHANNEL_MSG_RECV,
                EventType.ADVERTISEMENT,                
                EventType.NEW_CONTACT,
                EventType.DISCONNECTED,
            ):
                sub = self._meshcore.subscribe(event_type, self._on_event)
                self._subscriptions.append(sub)

            await self._meshcore.start_auto_message_fetching()
            self._resolved_port = port
            self._serial_identity = identity
            self._radio_recovery_key = None
            self._connected = True
            self._attach_public_session()
            logger.info(
                "MeshCore USB source started on %s @ %d baud",
                port, self._baud_rate,
            )
            if self._on_connected_callback:
                self._connected_task = asyncio.create_task(
                    self._on_connected_callback(),
                    name="meshcore-on-connected",
                )
        except asyncio.CancelledError:
            await self._disconnect()
            raise
        except OSError as exc:
            await self._disconnect()
            if discovering:
                logger.debug("No MeshCore response during USB discovery")
                return
            logger.warning(
                "MeshCore USB unavailable on %s (%s); waiting for reconnect",
                port, exc,
            )
        except Exception:
            await self._disconnect()
            logger.exception(
                "Failed to start MeshCore USB source on %s", port
            )
        finally:
            # The SDK can skip transport teardown on an incomplete handshake.
            if discovering and not self._connected and connection is not None:
                try:
                    await asyncio.wait_for(connection.disconnect(), timeout=5)
                except Exception:
                    logger.debug("MeshCore discovery transport cleanup failed", exc_info=True)

    async def _disconnect(self) -> None:
        self._retire_public_session()
        self._public_target = None
        self._connected = False
        task, self._connected_task = self._connected_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._serial_identity = None
        self._last_rf_signal = None
        self._recent_raw_adverts.clear()
        if self._meshcore:
            for sub in self._subscriptions:
                self._meshcore.unsubscribe(sub)
            self._subscriptions.clear()
            try:
                await self._meshcore.stop_auto_message_fetching()
            except Exception:
                pass
            try:
                await self._meshcore.disconnect()
            except Exception:
                pass
            self._meshcore = None

    async def _reconnect(self) -> None:
        """Disconnect, wait with backoff, and reconnect.

        Retries pulse DTR for ESP32 soft-reset. Re-entrancy guarded so
        health-check and command-timeout paths cannot race on the port.
        Credit: javastraat/meshpoint c1bc3b8
        """
        if self._reconnect_in_progress:
            logger.debug(
                "MeshCore USB reconnect already in progress, skipping"
            )
            return
        self._reconnect_in_progress = True
        try:
            await self._disconnect()
            delay = _RECONNECT_BASE_DELAY_SECONDS
            attempt = 0

            while self._running:
                logger.debug("MeshCore USB retry in %ds", delay)
                await asyncio.sleep(delay)
                if not self._running:
                    return

                delay = min(delay * 2, _RECONNECT_MAX_DELAY_SECONDS)
                if self._resolved_port is None:
                    # No companion yet. Never pulse an unidentified candidate.
                    self._resolved_port = await self._resolve_port() or self._resolved_port
                    if self._connected:
                        return
                    continue

                # A replugged companion can come back under another name
                # (ttyACM0 -> ttyACM1), and another device can take the old
                # one. Try the old port once before searching the others.
                if self._companion_key and (
                    attempt or not self.port_available(self._resolved_port)
                ):
                    await self._resolve_port()
                    if self._connected:
                        logger.info("MeshCore USB reconnected successfully")
                        return

                if self.connection_type == "serial" and not self.port_available(self._resolved_port):
                    attempt = 0
                    continue
                attempt += 1
                # The port may now belong to a different companion. During
                # Set Radio recovery only a handshake can identify it safely.
                if (
                    attempt >= 2
                    and self._resolved_port
                    and self.connection_type == "serial"
                    and self._radio_recovery_key is None
                    and not self._wrong_companion
                ):
                    await asyncio.to_thread(
                        self._reset_if_available,
                        self._resolved_port,
                        self._baud_rate,
                    )
                    await asyncio.sleep(self._companion_boot_time)

                await self._connect(self._resolved_port)
                if self._connected:
                    logger.info("MeshCore USB reconnected successfully")
                    return

        finally:
            self._reconnect_in_progress = False

    def _trigger_reconnect(self, reason: str) -> None:
        """Kick recovery now after a command-channel timeout.

        Passive RX can mask a wedged command channel from the health loop;
        timeouts must not leave the source marked connected for minutes.
        Credit: javastraat/meshpoint b04e91c / c1bc3b8
        """
        self._retire_public_session()
        if self._reconnect_in_progress or (self._reconnect_task and not self._reconnect_task.done()):
            logger.debug(
                "MeshCore USB: %s -- reconnect already in progress, skipping",
                reason,
            )
            return
        logger.warning(
            "MeshCore USB: %s -- reconnecting now", reason,
        )
        if self._health_task:
            self._health_task.cancel()
            self._health_task = None
        self._connected = False
        self._reconnect_task = asyncio.create_task(
            self._reconnect_until_connected(),
            name="meshcore-command-timeout-reconnect",
        )

    async def _health_check_loop(self) -> None:
        """Periodically verify the serial companion is still responding.

        Two defenses against false positives that used to trigger
        spurious reconnects (which themselves cost ~15-20s of RX
        downtime because they DTR-reboot the companion):

        1. Skip the active probe entirely if any event arrived from
           the device within the last RECENT_EVENT_HEALTHY_WINDOW
           seconds. Inbound events ARE proof of life: no point asking.
        2. Tolerate transient probe failures. A single missed response
           can happen when the device is busy processing an inbound
           RF frame or fetching queued messages. We retry once after
           a short delay and only reconnect if the second probe also
           fails.
        """
        consecutive_failures = 0
        try:
            while self._running and self._connected:
                await asyncio.sleep(_HEALTH_CHECK_INTERVAL_SECONDS)
                if not self._running:
                    return

                if self._has_recent_event_activity():
                    consecutive_failures = 0
                    continue

                if await self._check_health():
                    consecutive_failures = 0
                    continue

                consecutive_failures += 1
                logger.info(
                    "MeshCore USB health probe missed (%d/%d)",
                    consecutive_failures, _HEALTH_CHECK_MAX_FAILURES,
                )

                if consecutive_failures < _HEALTH_CHECK_MAX_FAILURES:
                    await asyncio.sleep(_HEALTH_CHECK_RETRY_DELAY_SECONDS)
                    continue

                logger.warning(
                    "MeshCore USB health check failed %d times -- "
                    "reconnecting",
                    _HEALTH_CHECK_MAX_FAILURES,
                )
                consecutive_failures = 0
                await self._reconnect()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("MeshCore USB health check loop error")

    def _has_recent_event_activity(self) -> bool:
        if self._last_event_at == 0.0:
            return False
        now = asyncio.get_event_loop().time()
        return (now - self._last_event_at) < _RECENT_EVENT_HEALTHY_WINDOW_SECONDS

    async def _cache_device_info_on_connect(self) -> bool:
        """Query DEVICE_INFO once before auto-fetch starts (clean window)."""
        if not self._meshcore:
            return False
        try:
            from meshcore import EventType
            from src.transmit.meshcore_device_info import MeshcoreDeviceInfoQuery

            result = await asyncio.wait_for(
                self._meshcore.commands.send_device_query(),
                timeout=_MESHCORE_COMMAND_TIMEOUT_SECONDS,
            )
            if result is None or result.type == EventType.ERROR:
                return False
            payload = getattr(result, "payload", None)
            if isinstance(payload, dict):
                self._last_device_info = MeshcoreDeviceInfoQuery.normalize(payload)
                logger.info(
                    "MeshCore DEVICE_INFO cached: version=%s model=%s",
                    self._last_device_info.get("version"),
                    self._last_device_info.get("model"),
                )
                return result.type == EventType.DEVICE_INFO
        except Exception:
            logger.debug("MeshCore DEVICE_INFO cache on connect failed", exc_info=True)
        return False

    def _remember_device_info_event(self, result) -> None:
        try:
            from meshcore import EventType
            from src.transmit.meshcore_device_info import MeshcoreDeviceInfoQuery

            if result is None or result.type != EventType.DEVICE_INFO:
                return
            payload = getattr(result, "payload", None)
            if isinstance(payload, dict):
                self._last_device_info = MeshcoreDeviceInfoQuery.normalize(payload)
        except Exception:
            logger.debug("Could not cache MeshCore DEVICE_INFO", exc_info=True)

    async def _check_health(self) -> bool:
        """Send a device query and verify we get a response."""
        if not self._meshcore:
            return False
        try:
            from meshcore import EventType

            async with self._command_lock:
                mc = self._meshcore
                if mc is None or not self._connected:
                    return False
                await mc.stop_auto_message_fetching()
                try:
                    result = await asyncio.wait_for(
                        mc.commands.send_device_query(),
                        timeout=_HEALTH_CHECK_TIMEOUT_SECONDS,
                    )
                finally:
                    if self._meshcore is mc and self._connected:
                        await self.restart_auto_fetching()
            if result is not None and result.type != EventType.ERROR:
                self._remember_device_info_event(result)
                logger.info("MeshCore USB health probe responded")
                return True
            return False
        except Exception:
            return False

    async def _on_event(self, event) -> None:
        if not self._running:
            return
        event_type = getattr(event, "type", None)
        if (getattr(event_type, "name", "") == "DISCONNECTED"
                or getattr(event_type, "value", event_type) == "disconnected"):
            if self._connected:
                self._trigger_reconnect("serial transport disconnected")
            return
        # Any event from the device is proof the connection is alive.
        # The health check loop uses this to skip its active probe.
        self._last_event_at = asyncio.get_event_loop().time()
        try:
            # Snapshot the receiver configuration when the event enters capture,
            # not when a queued packet is later decoded or displayed.
            event._meshpoint_receiver = _receiver_settings(
                getattr(self._meshcore, "self_info", {}) or {}
            )
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            logger.warning("MeshCore USB queue full, dropping event")

    def _wrap_event(self, event) -> Optional[RawCapture]:
        """Serialise a meshcore Event into a RawCapture envelope."""
        payload_dict = (
            event.payload if isinstance(event.payload, dict) else {}
        )
        etype = (
            event.type.value
            if hasattr(event.type, "value")
            else str(event.type)
        )

        receiver = getattr(event, "_meshpoint_receiver", _receiver_settings(
            getattr(self._meshcore, "self_info", {}) or {}))
        signal = _extract_signal(payload_dict)
        now = time.monotonic()
        self._recent_raw_adverts = {
            key: entries for key, entries in self._recent_raw_adverts.items()
            if now - entries[-1][0] < 2
        }

        advert_position = False
        if etype == "rx_log_data":
            if signal.rssi > -119.0:
                self._last_rf_signal = signal
            advert = _raw_advertisement(payload_dict)
            if advert is None:
                return None
            key = advert["public_key"]
            entries = self._recent_raw_adverts.setdefault(key, [])
            entries.append((now, advert, signal, receiver))
            # Two is enough to mark ambiguous; do not guess which repeat won.
            self._recent_raw_adverts[key] = entries[-2:]
            if len(self._recent_raw_adverts) > 128:
                self._recent_raw_adverts.pop(next(iter(self._recent_raw_adverts)))
            return None
        elif etype == "advertisement":
            matches = self._recent_raw_adverts.pop(payload_dict.get("public_key"), [])
            matches = [item for item in matches if now - item[0] < 2]
            if len(matches) == 1:
                _, advert, signal, receiver = matches[0]
                payload_dict = {**payload_dict, **advert}
                advert_position = "adv_lat" in advert and "adv_lon" in advert
            # Without one unambiguous full-key match, keep the key-only event
            # and never infer its path from the last unrelated RF frame.

        safe_payload = _make_json_safe(payload_dict)

        if etype in ("channel_message", "contact_message", "advertisement"):
            if self._last_rf_signal and signal.rssi <= -119.0:
                safe_payload["RSSI"] = self._last_rf_signal.rssi
                safe_payload["SNR"] = self._last_rf_signal.snr
                signal = self._last_rf_signal
            self._last_rf_signal = None

        if receiver:
            signal = replace(signal, frequency_mhz=receiver["frequency_mhz"],
                             spreading_factor=receiver["spreading_factor"],
                             bandwidth_khz=receiver["bandwidth_khz"],
                             coding_rate=receiver["coding_rate"])
        envelope = {
            "receiver_settings": receiver,
            "event_type": etype,
            "payload": safe_payload,
        }
        if advert_position:
            envelope["advert_position"] = True
        return RawCapture(
            payload=json.dumps(envelope).encode("utf-8"),
            signal=signal,
            capture_source=self.name,
            protocol_hint=Protocol.MESHCORE,
        )

    def set_connected_callback(self, callback) -> None:
        """Register a coroutine called after every successful connection."""
        self._on_connected_callback = callback

    def set_public_log_callback(self, callback) -> None:
        """Observe original serial records synchronously, independent of feedback."""
        if callback is self._public_log_callback:
            return
        self._retire_public_session()
        self._public_log_callback = callback
        self._attach_public_session()

    def _retire_public_session(self) -> None:
        if self._public_session is not None:
            self._public_session.detach()

    def _attach_public_session(self) -> None:
        if not (self._public_log_callback and self.connected and self.connection_type == "serial"):
            return
        try:
            self._public_session = _PublicLogSession(self)
            self._public_session.attach()
        except Exception:
            # Unsupported SDKs and partial startup frames remain local. Don't
            # probe, reset or reconnect a working radio to enable uploads.
            self._retire_public_session()

    def set_rx_log_callback(self, callback) -> None:
        """Observe RF logs without replacing normal packet capture."""
        self._rx_log_callback = callback

    def set_ack_callback(self, callback) -> None:
        """Observe recipient confirmations on both serial and TCP sources."""
        self._ack_callback = callback

    def set_command_lock(self, lock: asyncio.Lock) -> None:
        """Share command serialization with the attached transmit client."""
        self._command_lock = lock

    async def restart_auto_fetching(self) -> None:
        """Re-enable auto message fetching after TX operations."""
        async with self._auto_fetch_lock:
            mc = self._meshcore
            if mc and self._connected:
                try:
                    # The library's start method is not idempotent: each call
                    # creates another subscription and loses the old handle.
                    await mc.stop_auto_message_fetching()
                    if self._meshcore is mc and self._connected:
                        await mc.start_auto_message_fetching()
                    logger.debug("MeshCore auto message fetching restarted")
                except Exception:
                    logger.debug("Failed to restart auto fetching", exc_info=True)

    async def _resolve_port(self) -> Optional[str]:
        if self.connection_type == "tcp":
            return f"tcp://{self._tcp_host}:{self._tcp_port}"
        if self._configured_port:
            return self._configured_port
        if not self._auto_detect:
            return None
        async with self.discovery_lock:
            return await self._discover_once()

    async def _discover_once(self) -> Optional[str]:
        from src.capture.meshcore_usb_detect import detect_meshcore_port, find_serial_candidates

        # Retain the verified session instead of closing the probe and then
        # trusting whichever radio inherits its port.
        try:
            candidates = find_serial_candidates(self._exclude_ports)
            self._probe_counts = {
                p: v for p, v in self._probe_counts.items() if p in candidates
            }
            pending = []
            for port in candidates:
                try:
                    inode = os.stat(port).st_ino
                except OSError:
                    inode = None
                previous, count = self._probe_counts.get(port, (inode, 0))
                if previous != inode:
                    count = 0
                if count < _DISCOVERY_ATTEMPTS:
                    self._probe_counts[port] = (inode, count)
                    pending.append(port)
            # Do not pick an arbitrary new radio after unattended startup.
            if self.late_attach and not self._companion_key and len(pending) > 1:
                return None
            return await detect_meshcore_port(
                self._exclude_ports, self._baud_rate, candidates=pending,
                probe=self._try_candidate,
            )
        except Exception:
            logger.warning("MeshCore discovery failed, will retry", exc_info=True)
            return None

    async def _try_candidate(self, port: str) -> bool:
        if not self._running:
            return False
        inode, count = self._probe_counts[port]
        self._probe_counts[port] = (inode, count + 1)
        await self._connect(port, discovering=True)
        return self._connected


def _extract_signal(payload: dict) -> SignalMetrics:
    rssi = payload.get("rssi", payload.get("RSSI"))
    snr = payload.get("snr", payload.get("SNR"))
    if rssi is None and snr is None:
        return _EMPTY_SIGNAL
    return SignalMetrics(
        rssi=float(rssi) if rssi is not None else -120.0,
        snr=float(snr) if snr is not None else 0.0,
        frequency_mhz=0.0,
        spreading_factor=0,
        bandwidth_khz=0.0,
        coding_rate="N/A",
    )


def _make_json_safe(payload: dict) -> dict:
    """Convert bytes values to hex strings for JSON serialisation."""
    safe: dict = {}
    for key, val in payload.items():
        if isinstance(val, bytes):
            safe[key] = val.hex()
        elif isinstance(val, dict):
            safe[key] = _make_json_safe(val)
        else:
            safe[key] = val
    return safe


def _receiver_settings(info):
    """Validated cached SELF_INFO, provenance is configuration not RF measurement."""
    try:
        freq, bw = float(info["radio_freq"]), float(info["radio_bw"])
        sf, cr = int(info["radio_sf"]), int(info["radio_cr"])
        if not (0 < freq < 10000 and 0 < bw <= 2000 and 5 <= sf <= 12 and 5 <= cr <= 8):
            return None
        return {"frequency_mhz": freq, "bandwidth_khz": bw,
                "spreading_factor": sf, "coding_rate": f"4/{cr}",
                "source": "receiver_self_info_at_capture"}
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _raw_advertisement(payload):
    """Use a complete public advert frame itself; no last-packet correlation."""
    try:
        raw = bytes.fromhex(payload.get("payload", ""))
        if len(raw) < 2 or len(raw) > 512:
            return None
        header = raw[0]
        if (header >> 2) & 15 != 4 or header >> 6 != 0:
            return None
        route = header & 3
        offset = 5 if route in (0, 3) else 1
        path_byte = raw[offset]
        count, size = path_byte & 63, (path_byte >> 6) + 1
        body = raw[offset + 1 + count * size:]
        if len(body) < 101:  # public key, timestamp, signature, flags
            return None
        key = body[:32].hex()
        if payload.get("adv_key") != key:
            return None
        result = {"public_key": key, "timestamp": payload.get("recv_time"),
                  "rf_metadata_source": "raw_advertisement",
                  "rssi": payload.get("rssi"), "snr": payload.get("snr")}
        # A flood advert path records traversed repeaters. A direct-route path
        # may describe routing instructions and is not a received hop count.
        if route in (0, 1):
            result["path_len"] = count
        if payload.get("adv_name") is not None:
            result["adv_name"] = payload["adv_name"]
        # The SDK can decode a short GPS field as zero. Require both signed
        # millionths in this frame before treating it as a position report.
        if body[100] & 0x10 and len(body) >= 109:
            lat, lon = struct.unpack_from("<ii", body, 101)
            result.update(adv_lat=lat / 1e6, adv_lon=lon / 1e6)
        return result
    except (TypeError, ValueError, IndexError):
        return None
