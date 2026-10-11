"""The concentrator's per-packet frequency-offset measurement reaches SignalMetrics.

Plugins use it to separate a transmitter's own crystal error from a second receiver's (for
example an RTL-SDR dongle's). It is read-only and must not change any serialized output.
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from src.capture.concentrator_source import ConcentratorCaptureSource
from src.hal.sx1302_types import LgwPktRxS
from src.hal.sx1302_wrapper import BW_250KHZ, STAT_CRC_OK, ConcentratorPacket, SX1302Wrapper
from src.models.signal import SignalMetrics


def _populate(pkt: LgwPktRxS, freq_offset: int) -> None:
    pkt.status = STAT_CRC_OK
    pkt.size = 16
    pkt.if_chain = 0
    pkt.datarate = 9
    pkt.bandwidth = BW_250KHZ
    pkt.rssic = -60.0
    pkt.snr = 10.0
    pkt.freq_hz = 906_375_000
    pkt.freq_offset = freq_offset
    pkt.count_us = 777


def _wrapper() -> SX1302Wrapper:
    wrapper = SX1302Wrapper()
    wrapper._lib = MagicMock()
    wrapper._started = True
    return wrapper


class WrapperTests(unittest.TestCase):
    def receive_with_offset(self, offset: int):
        wrapper = _wrapper()

        def fill(_max, pkt_array):
            _populate(pkt_array[0], offset)
            return 1

        wrapper._lib.lgw_receive.side_effect = fill
        return wrapper.receive()[0]

    def test_positive_offset_is_passed_through(self):
        self.assertEqual(self.receive_with_offset(8_123).freq_offset_hz, 8_123)

    def test_negative_offset_keeps_its_sign(self):
        self.assertEqual(self.receive_with_offset(-4_500).freq_offset_hz, -4_500)

    def test_zero_offset_is_a_measurement_not_missing(self):
        self.assertEqual(self.receive_with_offset(0).freq_offset_hz, 0)


class SignalMetricsTests(unittest.TestCase):
    def test_offset_defaults_to_unknown(self):
        signal = SignalMetrics(frequency_mhz=906.375, spreading_factor=9, bandwidth_khz=250.0)
        self.assertIsNone(signal.frequency_offset_hz)

    def test_offset_is_not_in_any_serialized_output(self):
        signal = SignalMetrics(
            frequency_mhz=906.375, spreading_factor=9, bandwidth_khz=250.0, frequency_offset_hz=8123.0,
        )
        self.assertNotIn("frequency_offset_hz", signal.to_dict())
        self.assertEqual(
            set(signal.to_dict()),
            {"rssi", "snr", "frequency_mhz", "spreading_factor", "bandwidth_khz", "coding_rate",
             "signal_quality_percent", "timestamp"},
        )


class CaptureSourceTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, packets):
        source = ConcentratorCaptureSource()
        calls = {"n": 0}

        def receive():
            calls["n"] += 1
            if calls["n"] == 1:
                return packets
            source._running = False
            return []

        source._wrapper = MagicMock()
        source._wrapper.receive.side_effect = receive
        source._poll_interval = 0.0
        source._running = True
        return [capture async for capture in source.packets()]

    def packet(self, offset):
        return ConcentratorPacket(
            payload=b"\x00" * 16, frequency_hz=906_375_000, rssi=-60.0, snr=10.0,
            spreading_factor=9, bandwidth=BW_250KHZ, coderate=1, crc_ok=True,
            timestamp_us=1, freq_offset_hz=offset,
        )

    async def test_offset_reaches_the_signal_as_a_float(self):
        captures = await self.collect([self.packet(-2_345)])
        self.assertEqual(captures[0].signal.frequency_offset_hz, -2_345.0)
        self.assertIsInstance(captures[0].signal.frequency_offset_hz, float)

    async def test_packets_without_a_measurement_stay_unknown(self):
        captures = await self.collect([self.packet(None)])
        self.assertIsNone(captures[0].signal.frequency_offset_hz)


if __name__ == "__main__":
    unittest.main()
