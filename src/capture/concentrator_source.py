"""Capture source for the RAK2287 SX1302 LoRa concentrator.

Requires a Raspberry Pi with the RAK2287 HAT connected via SPI,
and the patched libloragw.so compiled and installed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, AsyncIterator, Callable, Optional

from src.capture.base import CaptureSource
from src.hal.concentrator_config import ConcentratorChannelPlan
from src.hal.sx1302_access import wait_tx_idle
from src.hal.sx1302_wrapper import BW_MAP, SX1302Wrapper
from src.models.packet import Protocol, RawCapture
from src.models.signal import SignalMetrics
from src.radio.additional_receive import build_receive_plan, preview_receive
from src.radio.receive_policy import ReceiveEpoch, ReceiveOrigin

if TYPE_CHECKING:
    from src.config import RadioConfig

logger = logging.getLogger(__name__)

# Semtech HAL receive coding-rate enum, independent of the TX configuration.
_RX_CODING_RATES = {1: "4/5", 2: "4/6", 3: "4/7", 4: "4/8"}

# How long a survey waits for a transmission already on air (longest LoRa airtime plus the HAL's own limits).
SURVEY_TX_DRAIN_S = 25.0


@dataclass(frozen=True)
class _NormalReceive:
    """Receive state in force before a survey, to be put back unchanged."""

    plan: ConcentratorChannelPlan
    rows: list
    error: Optional[str]
    syncword: int


class ConcentratorCaptureSource(CaptureSource):
    """Captures LoRa packets via the RAK2287 SX1302 concentrator."""

    def __init__(
        self,
        spi_path: str = "/dev/spidev0.0",
        lib_path: Optional[str] = None,
        channel_plan: Optional[ConcentratorChannelPlan] = None,
        poll_interval_ms: int = 10,
        syncword: int = 0x2B,
        radio_config: Optional[RadioConfig] = None,
        sx1261_spi_path: str = "",
        additional_receive: dict | None = None,
    ):
        self._wrapper = SX1302Wrapper(
            lib_path=lib_path,
            spi_path=spi_path,
            sx1261_spi_path=sx1261_spi_path,
        )
        self._channel_plan = self._resolve_channel_plan(
            channel_plan, radio_config
        )
        self._tx_gain_lut: list[dict] | None = None
        self._receive_rows = []
        self._receive_revision = "legacy"
        self._receive_error = None
        self._receive_counts = {}
        self._main_counts = {"packets": 0, "last_received": None}
        self._receive_epoch = ReceiveEpoch(active=False)
        self._explicit_receive = bool(additional_receive and additional_receive.get("mode") == "explicit")
        self._fallback_plan = deepcopy(self._channel_plan)
        self._fallback_plan.multi_sf_channels = []
        if radio_config is not None:
            try:
                self._channel_plan, self._receive_rows = build_receive_plan(radio_config, additional_receive)
                self._receive_revision = preview_receive(radio_config, additional_receive)["revision"]
            except ValueError as exc:
                self._channel_plan = self._fallback_plan
                self._receive_error = str(exc)
        self._poll_interval = poll_interval_ms / 1000.0
        self._syncword = syncword
        self._running = False
        self._restart_lock = asyncio.Lock()
        self._restarting = False
        # With a sink set, a survey owns the radio: frames go to it and not to the normal pipeline.
        self._survey_normal: Optional[_NormalReceive] = None
        self._survey_sink: Optional[Callable[[list], None]] = None

    @staticmethod
    def _resolve_channel_plan(
        channel_plan: Optional[ConcentratorChannelPlan],
        radio_config: Optional[RadioConfig],
    ) -> ConcentratorChannelPlan:
        if radio_config is not None:
            return ConcentratorChannelPlan.from_radio_config(
                region=radio_config.region,
                frequency_mhz=radio_config.frequency_mhz,
                spreading_factor=radio_config.spreading_factor,
                bandwidth_khz=radio_config.bandwidth_khz,
            )
        if channel_plan is not None:
            return channel_plan
        return ConcentratorChannelPlan.meshtastic_us915_default()

    @property
    def name(self) -> str:
        return "concentrator"

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def rx_crc_stats(self) -> tuple[int, int]:
        """(crc_bad_total, no_crc_total) since concentrator start."""
        return self._wrapper.crc_bad_count, self._wrapper.no_crc_count

    def receive_status(self):
        return {"running": self._running, "revision": self._receive_revision,
                "error": self._receive_error,
                "listeners": [{**row, **self._receive_counts.get(row["id"], {"packets": 0, "last_received": None})}
                              for row in self._receive_rows],
                "main": self._channel_plan.to_hal_config().get("single_sf")}

    def receive_plan_state(self, radio, settings) -> str:
        """Compare the saved receive settings with the plan used at startup."""
        try:
            revision = preview_receive(radio, settings)["revision"]
        except ValueError:
            return "invalid"
        if self._receive_error or self._syncword != radio.sync_word or self._receive_revision != revision:
            return "pending"
        return "current"

    def channel_snapshot(self, *, include_labels=False):
        """Combine accepted IF settings with local receive counts, without I/O."""
        if not self._running:
            return {"started": False, "channels": []}
        snapshot = self._wrapper.channel_snapshot()
        listeners = {row["if_chain"]: row for row in self._receive_rows}
        for channel in snapshot["channels"]:
            if not channel["enabled"]:
                continue
            index = channel["if_chain"]
            if index == 8:
                channel.update(self._main_counts)
            elif index in listeners:
                row = listeners[index]
                counts = self._receive_counts.get(row["id"], {})
                channel.update(preset=row.get("preset"), packets=counts.get("packets", 0),
                               last_received=counts.get("last_received"))
                if include_labels:
                    channel["label"] = row.get("label", "")
        snapshot["fallback"] = bool(self._receive_error)
        return snapshot

    def _receive_origin(self, pkt, signal):
        role, network = "unknown", "unknown"
        main = self._channel_plan.single_sf_channel
        if (pkt.if_chain == 8 and main and main.enabled
                and pkt.frequency_hz == main.frequency_hz
                and signal.bandwidth_khz == main.bandwidth_khz
                and signal.spreading_factor == main.spreading_factor):
            role, network = "main", "main"
            self._main_counts["packets"] += 1
            self._main_counts["last_received"] = datetime.now(timezone.utc).isoformat()
        else:
            for row in self._receive_rows:
                if (pkt.if_chain == row["if_chain"] and pkt.frequency_hz == row["frequency_hz"]
                        and signal.bandwidth_khz == 125):
                    role, network = "receive_only", row["id"]
                    count = self._receive_counts.setdefault(network, {"packets": 0})
                    count["packets"] += 1
                    count["last_received"] = datetime.now(timezone.utc).isoformat()
                    break
        return ReceiveOrigin(network, role, self._receive_revision, self._receive_epoch,
                             (main.frequency_hz, main.bandwidth_khz, main.spreading_factor, self._syncword)
                             if main else None)

    def set_tx_gain_lut(self, entries: list[dict]) -> None:
        """Apply TX gain during normal startup, including restarts and fallback."""
        self._tx_gain_lut = deepcopy(entries)

    async def start(self) -> None:
        self._receive_epoch.active = False
        try:
            await self._start_plan()
        except Exception:
            if not self._explicit_receive:
                raise
            self._wrapper.stop()
            self._channel_plan = deepcopy(self._fallback_plan)
            self._receive_rows = []
            self._receive_error = "Additional receive startup failed; running main channel only"
            logger.exception(self._receive_error)
            await self._start_plan()
        self._receive_epoch = ReceiveEpoch()

    async def _start_plan(self) -> None:
        self._channel_plan.validate_rf_mapping()
        self._wrapper.load()

        late_reset = os.environ.get("CONCENTRATOR_LATE_RESET", "0") == "1"

        if not late_reset:
            self._wrapper.reset()

        self._wrapper.configure(self._channel_plan)
        if self._tx_gain_lut is not None:
            self._wrapper.configure_tx_gain(0, self._tx_gain_lut)
            logger.info(
                "TX gain LUT configured: %d entries on RF chain 0",
                len(self._tx_gain_lut),
            )

        if late_reset:
            # Perform reset as late as possible, right before lgw_start().
            # This is required on some sensitive RAK Hotspot V2 / RAK7248
            # carriers where an earlier reset (from the pre-script or early
            # Python call) can leave the chip in a bad state.
            self._wrapper.reset()

        self._wrapper.start()
        self._wrapper.set_syncword(self._syncword)
        self._running = True
        logger.info(
            "Concentrator capture started (syncword=0x%02X)",
            self._syncword,
        )

    async def stop(self) -> None:
        async with self._restart_lock:
            self._running = False
            self._receive_epoch.active = False
            self._wrapper.stop()
            logger.info("Concentrator capture stopped")

    async def restart_pipeline(self) -> None:
        """Stop RX, reset the SX1302, and restart without restarting meshpoint."""
        async with self._restart_lock:
            if self.survey_engaged:
                raise RuntimeError("A survey owns the radio; abort it before restarting the concentrator")
            self._receive_epoch.active = False
            self._restarting = True
            self._running = False
            try:
                # Keep the coordinator's existing iterator alive, but prevent
                # receive calls while the HAL is stopped/reconfigured.
                await asyncio.sleep(0.15)
                self._wrapper.stop()
                await self.start()
            except BaseException:
                self._running = False
                self._wrapper.stop()
                raise
            finally:
                self._restarting = False

    # -- survey controller interface ---------------------------------------------------

    @property
    def wrapper(self) -> SX1302Wrapper:
        return self._wrapper

    @property
    def survey_engaged(self) -> bool:
        return self._survey_sink is not None

    async def engage_survey(self, sink: Callable[[list], None]) -> None:
        """Isolate the radio: frames of every CRC state go to *sink*, and nothing is transmitted.

        Captures already queued lose TX permission, sends still waiting are refused, and a transmission
        already on air is allowed to finish before this returns. Only a restore lifts the isolation.
        """
        async with self._restart_lock:
            if not self._running:
                raise RuntimeError("concentrator capture is not running")
            if self._survey_normal is None:
                self._survey_normal = _NormalReceive(
                    self._channel_plan, self._receive_rows, self._receive_error, self._syncword,
                )
            self._receive_epoch.active = False
            self._survey_sink = sink
            self._wrapper.set_tx_blocked(True)
            if not await asyncio.to_thread(wait_tx_idle, SURVEY_TX_DRAIN_S):
                raise RuntimeError("a transmission did not finish; survey not started")

    async def apply_plan(self, plan: ConcentratorChannelPlan, syncword: int) -> None:
        """Restart the concentrator on a survey plan (about 2.9 s on the RAK, measured in E1).

        Fails rather than falling back, and leaves the additional receive networks' settings alone.
        """
        async with self._restart_lock:
            if not self.survey_engaged:
                raise RuntimeError("no survey owns the radio")
            await self._swap_plan(plan, syncword)

    async def restore_normal(self) -> None:
        """Put back exactly what was running before the survey, then lift the isolation.

        Raises, still isolated, if that plan does not start. It never falls back silently.
        """
        async with self._restart_lock:
            normal = self._survey_normal
            if normal is None:
                return
            await self._swap_plan(normal.plan, normal.syncword)
            self._receive_rows, self._receive_error = normal.rows, normal.error
            self._survey_normal = None
            self._release_survey()

    @property
    def can_restore_reduced(self) -> bool:
        """True when additional networks are configured, so main-only reception is a real alternative."""
        return self._explicit_receive and bool(self._survey_normal and self._survey_normal.rows)

    async def restore_reduced(self) -> None:
        """Last resort after restore_normal() keeps failing: main channel only, reported as an error.

        The full state is kept, so the next survey's restore tries it again.
        """
        async with self._restart_lock:
            if not self.can_restore_reduced:
                raise RuntimeError("no reduced plan to fall back to")
            await self._swap_plan(deepcopy(self._fallback_plan), self._survey_normal.syncword)
            self._receive_rows = []
            self._receive_error = "Additional receive failed to restart after a survey; running main channel only"
            self._release_survey()

    async def _swap_plan(self, plan: ConcentratorChannelPlan, syncword: int) -> None:
        """Restart on *plan*, keeping the coordinator's packet iterator alive. Caller holds the lock."""
        if not self._running:
            raise RuntimeError("concentrator capture is stopped")
        self._restarting = True
        try:
            await asyncio.sleep(0.05)
            self._wrapper.stop()
            await asyncio.sleep(0.1)
            self._channel_plan, self._syncword = plan, syncword
            try:
                await self._start_plan()
            except Exception:
                self._wrapper.stop()
                raise
        finally:
            self._restarting = False

    def _release_survey(self) -> None:
        self._receive_epoch = ReceiveEpoch()
        self._survey_sink = None
        self._wrapper.set_tx_blocked(False)

    def set_syncword_runtime(self, syncword: int) -> None:
        """Change the receive sync word without a restart (about 1 ms, E2). It is global to all channels (E3)."""
        self._syncword = syncword
        self._wrapper.set_syncword(syncword)

    async def packets(self) -> AsyncIterator[RawCapture]:
        poll_count = 0
        while self._running or self._restarting:
            if self._restarting:
                await asyncio.sleep(self._poll_interval)
                continue
            if self._survey_sink is not None:
                frames = self._wrapper.receive_raw()
                if frames:
                    self._survey_sink(frames)
                await asyncio.sleep(0.005)
                continue
            raw_packets = self._wrapper.receive()
            poll_count += 1
            if poll_count == 1 or poll_count % 50000 == 0:
                logger.info(
                    "Receive loop alive (poll #%d, %d pkt this cycle)",
                    poll_count, len(raw_packets),
                )

            for pkt in raw_packets:
                signal = SignalMetrics(
                    rssi=pkt.rssi,
                    snr=pkt.snr,
                    frequency_mhz=pkt.frequency_hz / 1_000_000.0,
                    spreading_factor=pkt.spreading_factor,
                    bandwidth_khz=BW_MAP.get(pkt.bandwidth, 125.0),
                    coding_rate=_RX_CODING_RATES.get(pkt.coderate, "Unknown"),
                    timestamp=datetime.now(timezone.utc),
                    frequency_offset_hz=(
                        None if pkt.freq_offset_hz is None else float(pkt.freq_offset_hz)
                    ),
                )

                yield RawCapture(
                    payload=pkt.payload,
                    signal=signal,
                    capture_source="concentrator",
                    timestamp=datetime.now(timezone.utc),
                    protocol_hint=Protocol.MESHTASTIC,
                    if_chain=pkt.if_chain,
                    receive_origin=self._receive_origin(pkt, signal),
                )

            await asyncio.sleep(self._poll_interval)
