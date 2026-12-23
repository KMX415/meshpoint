"""ctypes wrapper for the Semtech SX1302 HAL (libloragw).

Provides Python bindings to the C library functions needed for
concentrator-based packet capture and LoRa transmission via the
SX1261 companion radio. Only functional on a Raspberry Pi with
the patched libloragw.so compiled and installed.
"""

from __future__ import annotations

import ctypes
import logging
import os
from copy import deepcopy
from dataclasses import dataclass
from typing import Optional

from src.hal.sx1302_access import TX_REFUSED_SURVEY, serialized_hal, send_immediate
from src.hal.concentrator_config import ConcentratorChannelPlan
from src.hal.sx1302_signatures import apply_signatures
from src.hal.sx1302_preamble import (
    MESHTASTIC_PREAMBLE, configure_multi_sf_preamble, configure_service_preamble,
)
from src.hal.sx1302_spectral_scan import (
    SpectralScanResult,
    SX1302SpectralScan,
)
from src.hal.sx1302_types import (
    LgwConfBoardS,
    LgwConfRxifS,
    LgwConfRxrfS,
    LgwConfSx1261S,
    LgwPktRxS,
    LgwPktTxS,
    LgwTxGainLutS,
)

logger = logging.getLogger(__name__)

LGW_HAL_SUCCESS = 0
LGW_HAL_ERROR = -1
LGW_PKT_MAX = 16
LGW_IF_CHAIN_NB = 10
LGW_MULTI_NB = 8

LGW_COM_SPI = 0
LGW_RADIO_TYPE_SX1250 = 5

BW_125KHZ = 0x04
BW_250KHZ = 0x05
BW_500KHZ = 0x06
BW_MAP = {BW_125KHZ: 125.0, BW_250KHZ: 250.0, BW_500KHZ: 500.0}

BW_KHZ_TO_HAL = {125: BW_125KHZ, 250: BW_250KHZ, 500: BW_500KHZ}

STAT_CRC_OK = 0x10
STAT_CRC_BAD = 0x11
STAT_NO_CRC = 0x01

_STATUS_NAMES = {
    STAT_CRC_OK: "CRC_OK",
    STAT_CRC_BAD: "CRC_BAD",
    STAT_NO_CRC: "NO_CRC",
}

MOD_LORA = 0x10
TX_MODE_IMMEDIATE = 0
TX_STATUS = 1
TX_STATUS_FREE = 2
TX_STATUS_EMITTING = 4


@dataclass
class ConcentratorPacket:
    """Decoded packet from the concentrator hardware."""

    payload: bytes
    frequency_hz: int
    rssi: float
    snr: float
    spreading_factor: int
    bandwidth: int
    coderate: int
    crc_ok: bool
    timestamp_us: int
    if_chain: int = -1
    freq_offset_hz: Optional[int] = None


@dataclass
class RawFrame:
    """Every field the HAL reports for one received frame, whatever its CRC status.

    ``receive()`` keeps returning only CRC_OK packets for the normal pipeline; the survey
    controller uses ``receive_raw()`` to see CRC_BAD / NO_CRC frames and the demodulator context.
    The HAL does not report the preamble length and does not expose raw IQ.
    """

    status: int
    freq_hz: int
    freq_offset_hz: int
    if_chain: int
    rf_chain: int
    modem_id: int
    bandwidth_code: int
    spreading_factor: int
    coderate: int
    rssi_channel: float
    rssi_signal: float
    snr: float
    snr_min: float
    snr_max: float
    count_us: int
    fine_timestamp_ns: Optional[int]
    size: int
    payload: bytes

    @property
    def status_name(self) -> str:
        return _STATUS_NAMES.get(self.status, "0x%02X" % self.status)

    @property
    def bandwidth_khz(self) -> float:
        return BW_MAP.get(self.bandwidth_code, 0.0)


class SX1302Wrapper:
    """Python interface to the SX1302 concentrator via libloragw.

    Usage:
        wrapper = SX1302Wrapper(spi_path="/dev/spidev0.0")
        wrapper.load()
        wrapper.configure(channel_plan)
        wrapper.set_syncword(0x2B)
        wrapper.start()
        packets = wrapper.receive()
        wrapper.stop()
    """

    def __init__(
        self,
        lib_path: Optional[str] = None,
        spi_path: str = "/dev/spidev0.0",
        sx1261_spi_path: str = "",
    ):
        self._lib: Optional[ctypes.CDLL] = None
        self._lib_path = lib_path or self._find_library()
        self._spi_path = spi_path
        self._sx1261_spi_path = sx1261_spi_path
        self._started = False
        self._generation = 0
        self._channel_snapshot = None
        self._configured_syncword = None
        self._service_modem_enabled = False
        self._multi_sf_enabled = False
        self._debug_rx = os.getenv("MESHPOINT_DEBUG_RX") == "1"
        self._crc_bad_count = 0
        self._no_crc_count = 0
        self._unknown_status_count = 0
        self._spectral_scan: Optional[SX1302SpectralScan] = None
        self._sx1261_configured = False
        # True while a survey owns the radio; see set_tx_blocked().
        self.tx_blocked = False

    @serialized_hal
    def load(self) -> None:
        if not self._lib_path or not os.path.exists(self._lib_path):
            raise FileNotFoundError(
                f"libloragw not found at {self._lib_path}. "
                "Build the patched SX1302 HAL first."
            )
        self._lib = ctypes.CDLL(self._lib_path)
        self._setup_function_signatures()
        logger.info("Loaded libloragw from %s", self._lib_path)

    @serialized_hal
    def reset(self, gpio_pins: list[int] | None = None) -> None:
        """Toggle the concentrator reset pins (required before lgw_start).

        Different carrier boards route SX1302 reset to different GPIOs
        (17/25 by default; 22 on the community-tested COTX X3).
        RESET_GPIO selects space-separated pins, matching the systemd reset
        script. Explicit gpio_pins take precedence. An invalid nonempty
        override skips this fallback rather than toggling other pins.
        Delegated to systemd ExecStartPre for root access;
        this method is a best-effort fallback via pinctrl subprocess.

        On some RAK Hotspot V2 / RAK7248 carriers the reset timing is
        sensitive. You can increase the hold time with the environment
        variable CONCENTRATOR_RESET_HOLD_SEC (default: 0.1).
        """
        import subprocess
        import time

        if gpio_pins is None:
            override = os.environ.get("RESET_GPIO")
            if override:
                tokens = override.split()
                if not tokens or any(not token.isascii() or not token.isdecimal() for token in tokens):
                    logger.warning("Invalid RESET_GPIO; skipping in-app reset")
                    return
                try:
                    gpio_pins = [int(token) for token in tokens]
                except ValueError:
                    logger.warning("Invalid RESET_GPIO; skipping in-app reset")
                    return
            else:
                gpio_pins = [17, 25]

        hold = float(os.environ.get("CONCENTRATOR_RESET_HOLD_SEC", "0.1"))

        try:
            for pin in gpio_pins:
                subprocess.run(
                    ["pinctrl", "set", str(pin), "op", "dh"],
                    check=True, capture_output=True,
                )
            time.sleep(hold)
            for pin in gpio_pins:
                subprocess.run(
                    ["pinctrl", "set", str(pin), "op", "dl"],
                    check=True, capture_output=True,
                )
            time.sleep(hold)
            logger.info("Concentrator reset via pinctrl GPIO %s (hold=%.1fs)", gpio_pins, hold)
        except (OSError, subprocess.CalledProcessError):
            logger.warning(
                "In-app GPIO reset failed (pins %s) -- relying on systemd ExecStartPre",
                gpio_pins,
            )

    @serialized_hal
    def configure(self, plan: ConcentratorChannelPlan) -> None:
        """Apply board, RF, and IF channel configuration before start."""
        self._channel_snapshot = None
        self._configured_syncword = None
        plan.validate_rf_mapping()
        if self._lib is None:
            self.load()

        self._configure_board()
        self._configure_rf_chains(plan)
        channels = self._configure_if_channels(plan)
        self._multi_sf_enabled = any(ch.enabled for ch in plan.multi_sf_channels)
        self._service_modem_enabled = bool(
            plan.single_sf_channel and plan.single_sf_channel.enabled
        )
        self._configure_sx1261_for_spectral_scan()
        self._channel_snapshot = {
            "rf_centers_hz": [plan.radio_0_freq_hz, plan.radio_1_freq_hz],
            "channels": channels,
        }
        logger.info("Concentrator configured with %d IF channels",
                     len(plan.multi_sf_channels) + (1 if plan.single_sf_channel else 0))

    @serialized_hal
    def start(self) -> None:
        if self._lib is None:
            self.load()
        self._configured_syncword = None
        result = self._lib.lgw_start()
        if result != LGW_HAL_SUCCESS:
            raise RuntimeError("lgw_start() failed")
        try:
            if self._multi_sf_enabled:
                configure_multi_sf_preamble(self._lib)
            if self._service_modem_enabled:
                configure_service_preamble(self._lib)
        except Exception:
            self._lib.lgw_stop()
            self._started = False
            raise
        self._started = True
        self._generation += 1
        logger.info("SX1302 concentrator started")

    @serialized_hal
    def stop(self) -> None:
        if self._started and self._lib:
            self._lib.lgw_stop()
            self._started = False
            self._generation += 1
            logger.info("SX1302 concentrator stopped")

    @serialized_hal
    def receive(self) -> list[ConcentratorPacket]:
        """Poll for received packets. Non-blocking.

        lgw_receive returns the number of packets fetched (>= 0)
        or LGW_HAL_ERROR (-1) on failure. There is no third out-parameter.
        """
        if not self._started:
            return []

        pkt_array = (LgwPktRxS * LGW_PKT_MAX)()

        count = self._lib.lgw_receive(LGW_PKT_MAX, pkt_array)

        if count < 0:
            logger.warning("lgw_receive returned error (%d)", count)
            return []

        if count > 0:
            logger.info("lgw_receive returned %d packet(s)", count)

        packets = []
        for i in range(count):
            pkt = pkt_array[i]
            if pkt.size == 0:
                continue

            if pkt.status == STAT_CRC_BAD:
                self._crc_bad_count += 1
                logger.warning(
                    "RX CRC_BAD if=%d sf%d bw=%g rssi=%.1f snr=%.1f size=%d "
                    "(total CRC_BAD: %d)",
                    pkt.if_chain, pkt.datarate,
                    BW_MAP.get(pkt.bandwidth, pkt.bandwidth),
                    pkt.rssic, pkt.snr, pkt.size, self._crc_bad_count,
                )
                continue
            elif pkt.status == STAT_NO_CRC:
                self._no_crc_count += 1
                logger.warning(
                    "RX NO_CRC if=%d sf%d bw=%g rssi=%.1f snr=%.1f size=%d "
                    "(total NO_CRC: %d)",
                    pkt.if_chain, pkt.datarate,
                    BW_MAP.get(pkt.bandwidth, pkt.bandwidth),
                    pkt.rssic, pkt.snr, pkt.size, self._no_crc_count,
                )
                continue
            elif pkt.status != STAT_CRC_OK:
                self._unknown_status_count += 1
                logger.warning(
                    "RX unknown status=0x%02X if=%d sf%d bw=%g rssi=%.1f "
                    "snr=%.1f size=%d (total unknown: %d)",
                    pkt.status, pkt.if_chain, pkt.datarate,
                    BW_MAP.get(pkt.bandwidth, pkt.bandwidth),
                    pkt.rssic, pkt.snr, pkt.size, self._unknown_status_count,
                )
                continue
            elif self._debug_rx:
                logger.info(
                    "RX if=%d sf%d bw=%g status=CRC_OK rssi=%.1f snr=%.1f size=%d",
                    pkt.if_chain, pkt.datarate,
                    BW_MAP.get(pkt.bandwidth, pkt.bandwidth),
                    pkt.rssic, pkt.snr, pkt.size,
                )

            packets.append(
                ConcentratorPacket(
                    payload=bytes(pkt.payload[: pkt.size]),
                    frequency_hz=pkt.freq_hz,
                    rssi=pkt.rssic,
                    snr=pkt.snr,
                    spreading_factor=pkt.datarate,
                    bandwidth=pkt.bandwidth,
                    coderate=pkt.coderate,
                    crc_ok=(pkt.status == STAT_CRC_OK),
                    timestamp_us=pkt.count_us,
                    if_chain=int(pkt.if_chain),
                    freq_offset_hz=pkt.freq_offset,
                )
            )

        return packets

    @serialized_hal
    def receive_raw(self) -> list[RawFrame]:
        """Poll for received frames of every CRC status, with all HAL fields. Non-blocking, never filters."""
        if not self._started:
            return []
        pkt_array = (LgwPktRxS * LGW_PKT_MAX)()
        count = self._lib.lgw_receive(LGW_PKT_MAX, pkt_array)
        if count < 0:
            logger.warning("lgw_receive returned error (%d)", count)
            return []
        frames = []
        for i in range(count):
            pkt = pkt_array[i]
            if pkt.size == 0:
                continue
            frames.append(
                RawFrame(
                    status=pkt.status,
                    freq_hz=pkt.freq_hz,
                    freq_offset_hz=pkt.freq_offset,
                    if_chain=pkt.if_chain,
                    rf_chain=pkt.rf_chain,
                    modem_id=pkt.modem_id,
                    bandwidth_code=pkt.bandwidth,
                    spreading_factor=pkt.datarate,
                    coderate=pkt.coderate,
                    rssi_channel=pkt.rssic,
                    rssi_signal=pkt.rssis,
                    snr=pkt.snr,
                    snr_min=pkt.snr_min,
                    snr_max=pkt.snr_max,
                    count_us=pkt.count_us,
                    fine_timestamp_ns=pkt.ftime if pkt.ftime_received else None,
                    size=pkt.size,
                    payload=bytes(pkt.payload[: pkt.size]),
                )
            )
        return frames

    @property
    def crc_bad_count(self) -> int:
        """Total CRC_BAD packets seen since process start.

        CRC failures are typically caused by overlapping LoRa transmissions
        on the same demodulator (capture effect failure) or weak signals.
        """
        return self._crc_bad_count

    @property
    def no_crc_count(self) -> int:
        """Total NO_CRC packets dropped since process start.

        NO_CRC indicates the chip received a packet but the LoRa header
        CRC bit was off, or the CRC could not be validated. On a
        Meshtastic-configured concentrator (CRC always enabled in the
        outbound LoRa header by spec), NO_CRC at the noise floor is the
        primary source of phantom node rows in the local SQLite.
        """
        return self._no_crc_count

    @property
    def unknown_status_count(self) -> int:
        """Total packets dropped due to a chip status code that is neither
        CRC_OK, CRC_BAD, nor NO_CRC.

        Catches any future HAL or chip-firmware quirk that introduces a new
        status code rather than silently treating it as valid.
        """
        return self._unknown_status_count

    @serialized_hal
    def set_syncword(self, syncword: int) -> None:
        """Configure custom sync word (requires patched HAL)."""
        if self._lib is None:
            self.load()
        self._configured_syncword = None
        result = self._lib.sx1302_lora_syncword(False, syncword)
        if result != LGW_HAL_SUCCESS:
            logger.warning("Failed to set sync word 0x%02X", syncword)
        else:
            self._configured_syncword = syncword
            logger.info("Sync word set to 0x%02X", syncword)

    def channel_snapshot(self) -> dict:
        """Copy the accepted software configuration without touching the radio."""
        if not self._started or not self._channel_snapshot:
            return {"started": False, "channels": []}
        return {
            **deepcopy(self._channel_snapshot),
            "started": True,
            "syncword": self._configured_syncword,
            "service_preamble": MESHTASTIC_PREAMBLE if self._service_modem_enabled else None,
            "multisf_preamble": MESHTASTIC_PREAMBLE if self._multi_sf_enabled else None,
        }

    # ── TX operations ───────────────────────────────────────────────

    @serialized_hal
    def configure_tx_gain(
        self, rf_chain: int, lut_entries: list[dict]
    ) -> None:
        """Configure the TX gain look-up table (call before start).

        Each entry: {"rf_power": int, "pa_gain": int, "pwr_idx": int}
        """
        if self._lib is None:
            self.load()

        lut = LgwTxGainLutS()
        lut.size = min(len(lut_entries), 16)
        for i, entry in enumerate(lut_entries[: lut.size]):
            lut.lut[i].rf_power = entry["rf_power"]
            lut.lut[i].pa_gain = entry.get("pa_gain", 0)
            lut.lut[i].pwr_idx = entry.get("pwr_idx", 0)
            lut.lut[i].dig_gain = entry.get("dig_gain", 0)
            lut.lut[i].dac_gain = entry.get("dac_gain", 3)
            lut.lut[i].mix_gain = entry.get("mix_gain", 5)

        result = self._lib.lgw_txgain_setconf(rf_chain, ctypes.byref(lut))
        if result != LGW_HAL_SUCCESS:
            raise RuntimeError(
                f"lgw_txgain_setconf(rf_chain={rf_chain}) failed"
            )
        logger.info(
            "TX gain LUT configured: %d entries on RF chain %d",
            lut.size, rf_chain,
        )

    def send(self, tx_pkt: LgwPktTxS) -> int:
        """Send without overlapping another native packet; wait for completion.

        Returns LGW_HAL_SUCCESS (0) on success, negative on error.
        """
        if self.tx_blocked:
            logger.warning("TX refused: a survey owns the radio")
            return TX_REFUSED_SURVEY
        if not self._started:
            raise RuntimeError("Concentrator not started, cannot transmit")

        result = send_immediate(self, tx_pkt)
        if result == TX_REFUSED_SURVEY:
            logger.warning("TX refused: a survey took the radio while this packet was queued")
        elif result != LGW_HAL_SUCCESS:
            logger.error("lgw_send failed (code %d)", result)
        else:
            logger.info(
                "TX completed: %d Hz, SF%d, %d bytes",
                tx_pkt.freq_hz, tx_pkt.datarate, tx_pkt.size,
            )
        return result

    @serialized_hal
    def set_tx_blocked(self, blocked: bool) -> None:
        """Refuse (or allow) sends. Under HAL_LOCK, so once this returns no later lgw_send can start."""
        self.tx_blocked = blocked

    @serialized_hal
    def get_tx_status(self, rf_chain: int = 0) -> int:
        """Check TX status: TX_STATUS_FREE=2, TX_STATUS_EMITTING=4."""
        if self._lib is None:
            raise RuntimeError("Library not loaded")

        status = ctypes.c_uint8(0)
        result = self._lib.lgw_status(rf_chain, TX_STATUS, ctypes.byref(status))
        if result != LGW_HAL_SUCCESS:
            raise RuntimeError("lgw_status failed")
        return status.value

    @serialized_hal
    def abort_tx(self, rf_chain: int = 0) -> int:
        """Cancel a scheduled transmission."""
        if self._lib is None:
            raise RuntimeError("Library not loaded")
        return self._lib.lgw_abort_tx(rf_chain)

    @serialized_hal
    def get_time_on_air(self, tx_pkt: LgwPktTxS) -> int:
        """Compute airtime in milliseconds for a TX packet."""
        if self._lib is None:
            raise RuntimeError("Library not loaded")
        return self._lib.lgw_time_on_air(ctypes.byref(tx_pkt))

    @serialized_hal
    def run_spectral_scan(
        self,
        frequency_hz: int,
        nb_scan: int = 1024,
    ) -> Optional[SpectralScanResult]:
        """Run one spectral scan at the given frequency.

        Returns None if the HAL build does not expose spectral scan
        or if the scan failed for any reason. Caller is responsible
        for serialising scans (no concurrent calls on this wrapper).
        """
        if self._lib is None:
            self.load()
        if self._spectral_scan is None:
            self._spectral_scan = SX1302SpectralScan(self._lib)
        if not self._spectral_scan.supported:
            return None
        if not self._started:
            logger.debug("Skipping spectral scan: concentrator not started")
            return None
        if self.get_tx_status() != TX_STATUS_FREE:
            return None
        return self._spectral_scan.run(frequency_hz, nb_scan=nb_scan)

    @property
    @serialized_hal
    def spectral_scan_supported(self) -> bool:
        """True if the HAL supports spectral scan AND the SX1261 was
        successfully configured for it during ``configure()``."""
        if self._lib is None:
            try:
                self.load()
            except Exception:
                return False
        if self._spectral_scan is None:
            self._spectral_scan = SX1302SpectralScan(self._lib)
        return self._spectral_scan.supported and self._sx1261_configured

    # ── Private: HAL configuration ──────────────────────────────────

    def _configure_board(self) -> None:
        conf = LgwConfBoardS()
        conf.lorawan_public = False
        conf.clksrc = 0
        conf.full_duplex = False
        conf.com_type = LGW_COM_SPI
        conf.com_path = self._spi_path.encode("ascii")

        result = self._lib.lgw_board_setconf(ctypes.byref(conf))
        if result != LGW_HAL_SUCCESS:
            raise RuntimeError("lgw_board_setconf() failed")
        logger.debug("Board configured (SPI=%s)", self._spi_path)

    def _configure_rf_chains(self, plan: ConcentratorChannelPlan) -> None:
        for rf_chain, freq_hz in enumerate([
            plan.radio_0_freq_hz,
            plan.radio_1_freq_hz,
        ]):
            conf = LgwConfRxrfS()
            conf.enable = True
            conf.freq_hz = freq_hz
            conf.rssi_offset = -215.4
            conf.type = LGW_RADIO_TYPE_SX1250
            conf.tx_enable = (rf_chain == 0)
            conf.single_input_mode = False

            result = self._lib.lgw_rxrf_setconf(rf_chain, ctypes.byref(conf))
            if result != LGW_HAL_SUCCESS:
                raise RuntimeError(f"lgw_rxrf_setconf({rf_chain}) failed")
            logger.debug("RF chain %d: %d Hz", rf_chain, freq_hz)

    def _configure_if_channels(self, plan: ConcentratorChannelPlan) -> list[dict]:
        # Record the actual resolved RF assignment, including legacy defaults.
        channels = [{"if_chain": i, "enabled": False} for i in range(LGW_MULTI_NB + 1)]

        def record(index, conf, center):
            if conf.enable:
                multi = index < LGW_MULTI_NB
                channels[index].update(
                    enabled=True, rf_chain=conf.rf_chain, if_offset_hz=conf.freq_hz,
                    frequency_hz=center + conf.freq_hz,
                    bandwidth_khz=125 if multi else BW_MAP.get(conf.bandwidth),
                    spreading_factor=None if multi else conf.datarate,
                )

        plan.validate_rf_mapping()
        radio_0_freq = plan.radio_0_freq_hz

        for i, ch in enumerate(plan.multi_sf_channels[:LGW_MULTI_NB]):
            conf = LgwConfRxifS()
            conf.enable = ch.enabled
            conf.rf_chain = (
                ch.rf_chain if ch.rf_chain is not None
                else (0 if ch.frequency_hz <= radio_0_freq + 500_000 else 1)
            )
            if ch.enabled:
                logger.info("RX IF%d: %.4f MHz RF%d BW125", i, ch.frequency_hz / 1e6, conf.rf_chain)
            center = radio_0_freq if conf.rf_chain == 0 else plan.radio_1_freq_hz
            conf.freq_hz = ch.frequency_hz - center

            result = self._lib.lgw_rxif_setconf(i, ctypes.byref(conf))
            if result != LGW_HAL_SUCCESS:
                raise RuntimeError(f"lgw_rxif_setconf({i}) failed")
            record(i, conf, center)

        if plan.single_sf_channel:
            ch = plan.single_sf_channel
            conf = LgwConfRxifS()
            conf.enable = ch.enabled
            conf.rf_chain = ch.rf_chain if ch.rf_chain is not None else 0
            center = radio_0_freq if conf.rf_chain == 0 else plan.radio_1_freq_hz
            conf.freq_hz = ch.frequency_hz - center
            if ch.enabled:
                logger.info("RX IF8: %.4f MHz RF%d BW%d",
                            ch.frequency_hz / 1e6, conf.rf_chain, ch.bandwidth_khz)
            conf.bandwidth = BW_KHZ_TO_HAL.get(ch.bandwidth_khz, BW_250KHZ)
            conf.datarate = ch.spreading_factor

            result = self._lib.lgw_rxif_setconf(LGW_MULTI_NB, ctypes.byref(conf))
            if result != LGW_HAL_SUCCESS:
                raise RuntimeError(f"lgw_rxif_setconf({LGW_MULTI_NB}) failed")
            record(LGW_MULTI_NB, conf, center)
        return channels

    def _configure_sx1261_for_spectral_scan(self) -> None:
        """Enable the SX1261 companion radio so spectral scan works.

        The Semtech HAL gates ``lgw_spectral_scan_*`` on the SX1261
        being explicitly enabled via ``lgw_sx1261_setconf``. Without
        this, every scan attempt returns -1 with the HAL stderr line
        ``ERROR: sx1261 is not enabled, no spectral scan``.

        Best-effort and safety-first: if anything in this routine
        fails — missing symbol, wrong SPI path, struct-layout
        mismatch in our patched HAL, or the call itself returning
        non-zero — we log loudly and return without raising. Every
        other concentrator path (RX, TX, native relay) must keep
        working even if spectral scan is unavailable.
        """
        if self._sx1261_spi_path is None or self._sx1261_spi_path == "":
            logger.info(
                "SX1261 spi_path empty; spectral scan disabled, "
                "falling back to packet-derived noise floor",
            )
            return
        if not hasattr(self._lib, "lgw_sx1261_setconf"):
            logger.info(
                "libloragw lacks lgw_sx1261_setconf; "
                "spectral scan unavailable",
            )
            return

        try:
            conf = LgwConfSx1261S()
            conf.enable = True
            conf.spi_path = self._sx1261_spi_path.encode("ascii")
            conf.rssi_offset = 0
            conf.lbt_conf.enable = False
            conf.lbt_conf.rssi_target = 0
            conf.lbt_conf.nb_channel = 0
            rc = self._lib.lgw_sx1261_setconf(ctypes.byref(conf))
        except BaseException as exc:
            logger.warning(
                "lgw_sx1261_setconf raised (%s: %s); "
                "spectral scan disabled, falling back to packet-derived noise floor",
                type(exc).__name__, exc,
            )
            return

        if rc != LGW_HAL_SUCCESS:
            logger.warning(
                "lgw_sx1261_setconf(spi=%s) failed (rc=%d); "
                "spectral scan disabled, falling back to packet-derived noise floor",
                self._sx1261_spi_path, rc,
            )
            return

        self._sx1261_configured = True
        logger.info(
            "SX1261 companion configured for spectral scan (spi=%s)",
            self._sx1261_spi_path,
        )

    def _setup_function_signatures(self) -> None:
        apply_signatures(self._lib)

    @staticmethod
    def _find_library() -> str:
        candidates = [
            "/usr/local/lib/libloragw.so",
            "/usr/lib/libloragw.so",
            "./libloragw.so",
            "../sx1302_hal/libloragw/libloragw.so",
        ]
        for path in candidates:
            if os.path.exists(path):
                return path
        return candidates[0]
