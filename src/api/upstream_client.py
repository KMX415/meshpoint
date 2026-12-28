"""Public-only Meshradar uplink. No decoded payload, roster or command tunnel."""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from time import time
from urllib.parse import urlsplit

from websockets.exceptions import WebSocketException

from src.analytics.stats_reporter import StatsReporter
from src.api import public_native
from src.api.public_advert import eligible_log
from src.config import AppConfig, UpstreamConfig
from src.models.device_identity import DeviceIdentity
from src.models.packet import Packet
from src.relay.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)
# A websocket debug trace can contain the Authorization header and raw frames.
_wire = logging.Logger("meshpoint.private_transport")
_wire.disabled = True

try:
    from websockets.asyncio.client import connect as _Connect
except ImportError:  # websockets 12
    from websockets.legacy.client import Connect as _Connect

    _HEADERS = "extra_headers"
else:
    _HEADERS = "additional_headers"


class _DirectConnection(_Connect):
    """Never repeat the bearer on a redirect, even for custom destinations."""

    def process_redirect(self, exc):
        return exc

    def handle_redirect(self, *args, **kwargs):
        raise WebSocketException("Redirect refused")


@dataclass(frozen=True, repr=False)
class _Pending:
    observed: float
    data: object
    session: object | None = None  # only serial LOG_DATA has a session


def _stamp(when):
    return datetime.fromtimestamp(when, timezone.utc).isoformat()


class UpstreamClient:
    """Only previously enabled, authenticated installations may contribute."""

    HEARTBEAT_INTERVAL_SECONDS = 540
    UPSTREAM_MAX_PACKETS_PER_MINUTE = 120
    UPSTREAM_BURST_SIZE = 20

    def __init__(
        self,
        config: UpstreamConfig,
        identity: DeviceIdentity,
        stats_reporter: StatsReporter | None = None,
        *,
        settings: AppConfig | None = None,
        crypto=None,
    ):
        self._config = config
        self._settings = settings
        self._crypto = crypto
        self._identity = identity
        self._device = identity.device_id
        self._target = config.url
        self._token = config.auth_token
        self._stats_reporter = stats_reporter
        self._connection = None
        self._buffer: deque[_Pending] = deque(maxlen=config.buffer_max_size)
        self._running = self._connected = False
        self._task = None
        self._reconnect_delay = config.reconnect_interval_seconds
        self._send_lock = asyncio.Lock()
        self._rate_limiter = RateLimiter(
            max_per_minute=self.UPSTREAM_MAX_PACKETS_PER_MINUTE,
            burst_size=self.UPSTREAM_BURST_SIZE,
        )
        self._eligible = config.enabled is True and self._valid_settings()

    def _valid_settings(self):
        try:
            url = urlsplit(self._target)
            settings = self._settings
            return (
                self._config.enabled is True
                and url.scheme == "wss"
                and bool(url.hostname)
                and url.username is None
                and not url.fragment
                and self._config.url == self._target
                and isinstance(self._token, str)
                and bool(self._token.strip())
                and self._config.auth_token == self._token
                and bool(self._device)
                and self._identity.device_id == self._device
                and (
                    settings is None
                    or (
                        settings.upstream is self._config
                        and settings.reporting_device_id == self._device
                    )
                )
            )
        except (ValueError, TypeError, AttributeError):
            return False

    def _active(self):
        # Config routes edit in place and require a restart. Retire this
        # connection permanently if its authority changes while running.
        if not self._eligible or not self._valid_settings():
            self._eligible = False
            self._buffer.clear()
            return False
        return self._running

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def buffer_size(self) -> int:
        # Drop entries from lost or replaced radios, including during a send.
        self._discard_retired()
        return len(self._buffer)

    def _discard_retired(self, *, all_serial=False):
        self._buffer = deque(
            (
                item
                for item in self._buffer
                if isinstance(item, _Pending)
                and (item.session is None or (not all_serial and item.session.active()))
            ),
            maxlen=self._buffer.maxlen,
        )

    async def start(self):
        if self._running or not self._eligible or not self._valid_settings():
            return
        self._running = True
        self._task = asyncio.create_task(self._connection_loop(), name="upstream-ws")

    async def stop(self):
        self._running = False
        self._buffer.clear()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._connected = False

    def send_packet(self, packet: Packet):
        """The decoded packet callback can only nominate native radio frames."""
        if not self._active() or self._settings is None:
            return
        candidate = public_native.prepare(packet, self._crypto, self._settings.radio)
        if candidate is not None and self._rate_limiter.allow():
            self._buffer.append(_Pending(time(), candidate))

    def offer_log(self, session, record: bytes):
        """Separate connection-bound path. Never reassemble from contacts."""
        if not (
            self._active()
            and self._connected
            and self._settings is not None
            and session.active()
            and type(record) is bytes
        ):
            return
        now = time()
        if len(self._buffer) >= min(32, self._buffer.maxlen):
            return
        if eligible_log(record, int(now)) and self._rate_limiter.allow():
            self._buffer.append(_Pending(now, record, session))

    def _evidence(self, item):
        if not isinstance(item, _Pending) or self._settings is None:
            return None
        now = time()
        if item.session is not None:
            if not (
                item.session.active()
                and 0 <= now - item.observed < 15
                and eligible_log(item.data, int(now))
            ):
                return None
            return dict(
                schema=3,
                protocol="meshcore",
                receive_log=base64.b64encode(item.data).decode("ascii"),
            )
        frame = public_native.validated_frame(
            item.data, self._crypto, self._settings.radio
        )
        if frame is None:
            return None
        evidence = dict(
            schema=1,
            protocol="meshtastic",
            radio_frame=base64.b64encode(frame).decode("ascii"),
        )
        readings = item.data.readings()
        if readings:
            evidence.update(schema=4, signal=readings)
        return evidence

    async def _flush_buffer(self):
        while self._buffer and self._connected:
            async with self._send_lock:
                if not self._active() or not self._connected or not self._buffer:
                    return
                item = self._buffer[0]
                evidence = self._evidence(item)
                if evidence is not None:
                    await self._connection.send(
                        json.dumps(
                            dict(
                                type="packet",
                                device_id=self._device,
                                timestamp=_stamp(item.observed),
                                public_evidence=evidence,
                            )
                        )
                    )
                # A full deque or a stop may have displaced the head during send.
                if self._buffer and self._buffer[0] is item:
                    self._buffer.popleft()

    def _build_auth_headers(self):
        return {"X-Device-Id": self._device, "Authorization": f"Bearer {self._token}"}

    def _build_registration(self):
        return dict(
            type="register",
            device={"device_id": self._device},
            timestamp=_stamp(time()),
        )

    def _build_heartbeat(self):
        return dict(type="heartbeat", device_id=self._device, timestamp=_stamp(time()))

    async def _heartbeat_loop(self):
        while self._active() and self._connected:
            await asyncio.sleep(self.HEARTBEAT_INTERVAL_SECONDS)
            async with self._send_lock:
                if not self._active() or not self._connected:
                    return
                await self._connection.send(json.dumps(self._build_heartbeat()))
                if self._stats_reporter is not None:
                    self._stats_reporter.reset()

    async def _connection_loop(self):
        backoff = self._reconnect_delay
        while self._active():
            try:
                await self._connect_and_run()
                backoff = self._reconnect_delay
            except (OSError, WebSocketException) as exc:
                logger.warning("Upstream connection failed (%s)", type(exc).__name__)
            except Exception as exc:
                logger.error("Upstream connection error (%s)", type(exc).__name__)
            finally:
                self._connection = None
                self._connected = False
                self._discard_retired(all_serial=True)
            if self._active():
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.5, 60)

    async def _connect_and_run(self):
        async with _DirectConnection(
            self._target,
            **{_HEADERS: self._build_auth_headers()},
            logger=_wire,
            open_timeout=30,
            ping_interval=30,
            ping_timeout=10,
        ) as ws:
            if not self._active():
                return
            self._connection = ws
            await ws.send(json.dumps(self._build_registration()))
            self._connected = True
            heartbeat = asyncio.create_task(self._heartbeat_loop())
            # Drain inbound frames only to detect idle loss. No remote commands.
            inbound = asyncio.create_task(ws.recv())
            try:
                while self._active():
                    await self._flush_buffer()
                    done, _ = await asyncio.wait(
                        (heartbeat, inbound),
                        timeout=0.25,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if heartbeat in done:
                        await heartbeat
                        return
                    if inbound in done:
                        await inbound
                        inbound = asyncio.create_task(ws.recv())
            finally:
                self._connected = False
                for task in (heartbeat, inbound):
                    task.cancel()
                await asyncio.gather(heartbeat, inbound, return_exceptions=True)
