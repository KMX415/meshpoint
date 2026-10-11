"""Capture source for the RAK2287 SX1302 LoRa concentrator.

Requires a Raspberry Pi with the RAK2287 HAT connected via SPI,
and the patched libloragw.so compiled and installed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from copy import deepcopy
from datetime import datetime, timezone
from typing import TYPE_CHECKING, AsyncIterator, Callable, Optional

from src.capture.base import CaptureSource
from src.hal.concentrator_config import ConcentratorChannelPlan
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
        # Survey controller hooks: with a sink set, received frames go to it and not to the normal pipeline.
        self._normal_plan = self._channel_plan
        self._normal_syncword = syncword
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
    def normal_plan(self) -> ConcentratorChannelPlan:
        return self._normal_plan

    @property
    def normal_syncword(self) -> int:
        return self._normal_syncword

    def set_survey_sink(self, sink: Optional[Callable[[list], None]]) -> None:
        """Route every received frame (all CRC states) to *sink* instead of the decode pipeline; None restores normal."""
        self._survey_sink = sink
        self._wrapper.tx_blocked = sink is not None

    async def apply_plan(self, plan: ConcentratorChannelPlan, syncword: int) -> None:
        """Stop the concentrator and restart it on *plan* with *syncword* (about 2.9 s on the RAK, measured in E1).

        Goes through ``start()`` so a patched start (TX gain table) still applies. The receive loop stays alive
        and is only paused, so the normal pipeline resumes without a new generator."""
        async with self._restart_lock:
            self._restarting = True
            try:
                await asyncio.sleep(0.05)
                self._wrapper.stop()
                await asyncio.sleep(0.1)
                self._channel_plan = plan
                self._syncword = syncword
                await self.start()
            finally:
                self._restarting = False

    async def restore_normal(self) -> None:
        """Put back the plan and sync word the service started with."""
        await self.apply_plan(self._normal_plan, self._normal_syncword)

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
