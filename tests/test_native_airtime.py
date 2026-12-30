"""SX1302 airtime accounting against the LoRa TX settings and measured bursts."""

import math
from unittest.mock import Mock, patch

import pytest

from src.config import RadioConfig, TransmitConfig
from src.hal import sx1302_access
from src.hal.sx1302_types import LgwPktTxS
from src.hal.sx1302_wrapper import BW_KHZ_TO_HAL, MOD_LORA, SX1302Wrapper
from src.transmit.duty_cycle import DutyCycleTracker
from src.transmit.native_airtime import duty_airtime_ms
from src.transmit.tx_service import TxService


def frame(sf=11, bw=250, cr=5, size=222):
    return LgwPktTxS(
        modulation=MOD_LORA, bandwidth=BW_KHZ_TO_HAL[bw], datarate=sf,
        coderate=cr - 4, size=size, preamble=16, no_crc=False, no_header=False,
    )


# Full encoded length, installed libloragw result, independent SDR envelope
# duration at the 50% threshold (0.125 ms bins), expected whole-ms debit.
@pytest.mark.parametrize("sf,bw,cr,size,raw,measured,charge", [
    (11, 250, 5, 222, 2279, 1911.125, 1912),
    (11, 250, 5, 45, 641, 600.250, 602),
    (11, 250, 5, 176, 1870, 1542.500, 1544),
    (11, 500, 8, 222, 1754, 1459.375, 1461),
    (11, 500, 8, 77, 706, 574.750, 576),
    (12, 500, 5, 222, 2075, 1747.250, 1748),
    (12, 500, 8, 71, 1214, 1018.125, 1019),
])
def test_charge_covers_measured_burst(sf, bw, cr, size, raw, measured, charge):
    assert duty_airtime_ms(frame(sf, bw, cr, size), raw) == charge
    assert measured <= charge < raw


def test_symbol_boundaries_all_native_bandwidths_rates_and_frame_lengths():
    # Independent calculation using symbol duration to select LDRO.
    for sf in range(7, 13):
        for bw in (125, 250, 500):
            symbol_ms = 2 ** sf / bw
            for cr in range(5, 9):
                for size in range(1, 256):
                    bits = 2 * size - sf + 11
                    legacy = math.ceil(bits / (sf - 2 if sf >= 11 else sf))
                    actual = math.ceil(bits / (sf - 2 if symbol_ms >= 16 else sf))
                    raw = round((28.25 + cr * legacy) * symbol_ms)
                    duration = (28.25 + cr * actual) * symbol_ms
                    cost = duty_airtime_ms(frame(sf, bw, cr, size), raw)
                    if legacy == actual:
                        assert cost == raw
                    else:
                        assert cost == math.ceil(duration) + 1 < raw


@pytest.mark.parametrize("attr,value", [
    ("no_crc", True), ("no_header", True), ("preamble", 8), ("modulation", 32),
    ("size", 256), ("size", 0), ("bandwidth", 0), ("coderate", 0), ("coderate", 5),
])
def test_other_formats_keep_the_hal_charge(attr, value):
    packet = frame()
    setattr(packet, attr, value)
    assert duty_airtime_ms(packet, 2279) == 2279


@pytest.mark.parametrize("raw", [1911, 1912, 2278, 2280, 2500])
def test_fixed_or_unknown_hal_results_are_never_discounted(raw):
    assert duty_airtime_ms(frame(), raw) == raw


@pytest.fixture
def service():
    wrapper = SX1302Wrapper(lib_path="unused")
    wrapper._started = True
    wrapper._lib = Mock()
    wrapper._lib.lgw_time_on_air.return_value = 2279
    wrapper._lib.lgw_send.return_value = 0
    wrapper.get_tx_status = Mock(side_effect=[2, 4, 2])
    return TxService(
        wrapper=wrapper, radio_config=RadioConfig(frequency_mhz=906.875),
        transmit_config=TransmitConfig(enabled=True, node_id=12345),
        duty_tracker=DutyCycleTracker(max_duty_percent=1),
        persist_derived_node_id=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [1911, 1912])
async def test_normal_send_budget_boundary_and_single_debit(service, remaining):
    service._duty.record_tx(36_000 - remaining)
    result = await service._send_built_packet(bytes(222), 1, label="test")
    assert result.airtime_ms == 1912
    assert result.success == (remaining == 1912)
    assert service._wrapper._lib.lgw_send.call_count == int(result.success)
    assert service._duty.remaining_budget_ms() == (0 if result.success else remaining)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [0, -1, True, None, 2.5, RuntimeError("unavailable")])
async def test_failed_preflight_cannot_send_on_a_successful_second_lookup(service, invalid):
    service._wrapper._lib.lgw_time_on_air.side_effect = [invalid, 2279]
    result = await service._send_built_packet(bytes(222), 1, label="test")
    assert not result.success and "airtime" in result.error.lower()
    service._wrapper._lib.lgw_send.assert_not_called()
    assert service._duty.remaining_budget_ms() == 36_000


def test_early_free_without_emitting_still_waits_for_raw_hal_duration(service):
    wrapper = service._wrapper
    with patch.object(sx1302_access, "time") as clock:
        clock.monotonic.return_value = 0.0
        polls = iter([0.0, 1.920, 2.280])

        def free(chain):
            clock.monotonic.return_value = next(polls)
            return sx1302_access.TX_FREE

        wrapper.get_tx_status.side_effect = free
        assert wrapper.send(frame()) == 0
        clock.sleep.assert_called_once()
    assert wrapper.get_tx_status.call_count == 3
