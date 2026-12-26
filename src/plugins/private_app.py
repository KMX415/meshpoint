"""App-scoped PRIVATE_APP transport. No plugin code runs in the RF capture path."""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
import inspect
import logging
import time

from src.platform_guards import is_node_platform
from src.transmit.private_app import private_app_slot
from src.transmit.tx_service import SendResult

logger = logging.getLogger(__name__)


def check_prefix(prefix, existing):
    if type(prefix) is not bytes or not 1 <= len(prefix) <= 200:
        raise ValueError("Expected a nonempty PRIVATE_APP byte prefix")
    if any(prefix.startswith(other) or other.startswith(prefix) for other in existing):
        raise ValueError("Overlapping PRIVATE_APP prefixes on the same channel")


def _radio_profile(radio):
    return (radio.region, radio.frequency_mhz, radio.bandwidth_khz,
            radio.spreading_factor, radio.coding_rate, radio.sync_word)


class PrivateApp:
    """One service registration, one local RF identity, one configured key slot."""

    @classmethod
    def bind(cls, state, config, pipeline, tx):
        if pipeline is None or is_node_platform(config):
            return None
        sources = [s for s in pipeline.capture_coordinator._sources if s.name == "concentrator"]
        if len(sources) != 1 or not sources[0]._receive_epoch.active:
            return None
        conf = config.plugins[state.name]
        channel = conf.get("channel", 0)
        slot = private_app_slot(pipeline._crypto, channel)
        # Secondary slots are compacted when another channel is removed.
        # The operator must explicitly bind the name as well as its number.
        if (not slot or not pipeline.local_meshtastic_id()
                or conf.get("channel_name", slot[0] if channel == 0 else None) != slot[0]):
            return None
        return cls(state, config, pipeline, sources[0], tx, channel, slot)

    def __init__(self, state, config, pipeline, source, tx, channel, slot):
        self._state = state
        self._config = config
        self._pipeline = pipeline
        self._source = source
        self._epoch = source._receive_epoch
        self._profile = _radio_profile(config.radio)
        self._tx = tx
        self._local = pipeline.local_meshtastic_id()
        self._channel = channel
        self._slot = slot
        self._handlers = dict(state.registration.payload_handlers)
        self._pending = deque()
        self._seen = OrderedDict()
        self._worker = None
        self._active = False

    @property
    def node_id(self) -> str:
        return self._local

    def activate(self):
        self._active = True

    def close(self):
        self._active = False
        self._pending.clear()
        self._seen.clear()
        if self._worker and not self._worker.done() and self._worker is not asyncio.current_task():
            self._worker.cancel()
            return self._worker

    def current(self):
        # Called again on the radio worker. No disk I/O, callbacks or awaits here.
        conf = self._config.plugins.get(self._state.name, {})
        channel = conf.get("channel", 0)
        return (self._active and self._state.status == "loaded"
                and conf.get("enabled") is True
                and type(channel) is int and channel == self._channel
                and conf.get("channel_name", self._slot[0] if self._channel == 0 else None) == self._slot[0]
                and self._epoch.active and self._source._receive_epoch is self._epoch
                and _radio_profile(self._config.radio) == self._profile
                and self._pipeline.local_meshtastic_id() == self._local
                and private_app_slot(self._pipeline._crypto, self._channel) == self._slot)

    def _can_send(self):
        return (self.current() and self._tx is not None
                and self._tx.source_node_id == int(self._local, 16)
                and self._tx._wrapper is self._source._wrapper)

    def remaining_budget_ms(self) -> int:
        """Instantaneous allowance shared with other TX users, never a reservation."""
        return self._tx.private_app_budget_ms() if self._can_send() else 0

    async def send(self, payload: bytes, dest, channel: int = 0, hop_limit: int | None = None):
        if (not self._can_send() or type(channel) is not int or channel != self._channel
                or type(payload) is not bytes or not payload.startswith(tuple(self._handlers))):
            return SendResult(False, protocol="meshtastic", status="rejected",
                              error="Private application unavailable or frame outside registration")
        return await self._tx.send_private_app(
            payload, dest, channel, hop_limit, permitted=self._can_send,
        )

    def receive(self, packet):
        """Queue only the bytes and metadata needed by the registered service."""
        payload = packet.raw_app_payload
        if (packet.matched_channel_index != self._channel or not packet.private_app_slot_verified
                or packet.receive_origin.epoch is not self._epoch or not self.current()
                or not payload or len(payload) > 200 or len(self._pending) >= 32):
            return
        handler = next((fn for prefix, fn in self._handlers.items() if payload.startswith(prefix)), None)
        if handler is None:
            return
        # RF repeats keep their source + packet ID. Application retries with a
        # fresh packet ID must still reach the plugin.
        now = time.monotonic()
        while self._seen and next(iter(self._seen.values())) <= now:
            self._seen.popitem(last=False)
        key = (packet.source_id, packet.packet_id)
        if key in self._seen:
            return
        if len(self._seen) >= 256:
            self._seen.popitem(last=False)
        self._seen[key] = now + 120
        self._pending.append((handler, bytes(payload), dict(
            from_id=packet.source_id, to_id=self._local, channel=self._channel,
            packet_id=packet.packet_id, rssi=getattr(packet.signal, "rssi", None),
            snr=getattr(packet.signal, "snr", None),
        )))
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._drain())

    async def _drain(self):
        while self._pending:
            handler, payload, metadata = self._pending.popleft()
            if not self.current():
                self._pending.clear()
                return
            try:
                result = handler(payload, **metadata)
                if inspect.isawaitable(result):
                    # A handler can await a queued, slow RF transmission. The
                    # radio owns completion timing. Shutdown cancels this task.
                    await result
            except Exception:
                logger.warning("Private application handler failed for %s", self._state.name)
