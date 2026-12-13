"""Explicit RF routing and local IF provenance, without enabling new receivers."""
import ctypes
from unittest.mock import MagicMock

import pytest

from src.capture.concentrator_source import ConcentratorCaptureSource
from src.hal.concentrator_config import ChannelConfig, ConcentratorChannelPlan
from src.hal.sx1302_types import LgwConfRxifS
from src.hal.sx1302_wrapper import STAT_CRC_OK, SX1302Wrapper


def configured_channels(plan):
    wrapper = SX1302Wrapper()
    wrapper._lib = MagicMock()
    rows = []

    def record(index, pointer):
        conf = ctypes.cast(pointer, ctypes.POINTER(LgwConfRxifS)).contents
        rows.append((index, conf.enable, conf.rf_chain, conf.freq_hz))
        return 0

    wrapper._lib.lgw_rxif_setconf.side_effect = record
    wrapper._configure_if_channels(plan)
    return rows


@pytest.mark.parametrize('region', ['US', 'EU_868', 'ANZ', 'IN', 'KR', 'SG_923'])
def test_default_plans_keep_legacy_mapping(region):
    plan = ConcentratorChannelPlan.for_region(region)
    rows = configured_channels(plan)
    for row, ch in zip(rows, plan.multi_sf_channels):
        chain = 0 if ch.frequency_hz <= plan.radio_0_freq_hz + 500_000 else 1
        center = (plan.radio_0_freq_hz, plan.radio_1_freq_hz)[chain]
        assert row == (row[0], ch.enabled, chain, ch.frequency_hz - center)
    assert rows[-1][2:] == (0, plan.single_sf_channel.frequency_hz - plan.radio_0_freq_hz)
    assert all('rf_chain' not in ch for ch in plan.to_hal_config()['multi_sf_channels'])
    assert 'rf_chain' not in plan.to_hal_config()['single_sf']


def test_explicit_mapping_uses_selected_center_for_multi_and_service():
    plan = ConcentratorChannelPlan(
        radio_0_freq_hz=869_525_000, radio_1_freq_hz=868_300_000,
        multi_sf_channels=[ChannelConfig(868_100_000, rf_chain=1)],
        single_sf_channel=ChannelConfig(868_400_000, 250, 11, rf_chain=1),
    )
    assert configured_channels(plan) == [(0, True, 1, -200_000), (8, True, 1, 100_000)]
    assert plan.to_hal_config()['multi_sf_channels'][0]['rf_chain'] == 1
    assert plan.to_hal_config()['single_sf']['rf_chain'] == 1


@pytest.mark.parametrize('chain', [-1, 2, 256, True, '1', 1.0])
def test_invalid_chain_rejected_before_hal_access(chain):
    plan = ConcentratorChannelPlan(multi_sf_channels=[ChannelConfig(906_800_000, rf_chain=chain)])
    wrapper = SX1302Wrapper()
    wrapper._lib = MagicMock()
    with pytest.raises(ValueError, match='rf_chain'):
        wrapper.configure(plan)
    assert wrapper._lib.mock_calls == []


@pytest.mark.parametrize('bw,limit', [(125, 737_500), (250, 675_000), (500, 550_000)])
@pytest.mark.parametrize('sign', [-1, 1])
def test_explicit_service_band_edges(bw, limit, sign):
    ch = ChannelConfig(906_800_000 + sign * limit, bw, 11, rf_chain=0)
    plan = ConcentratorChannelPlan(single_sf_channel=ch)
    plan.validate_rf_mapping()
    ch.frequency_hz += sign
    with pytest.raises(ValueError, match='receive bandwidth'):
        plan.validate_rf_mapping()


def test_explicit_multisf_rejects_wrong_bandwidth():
    plan = ConcentratorChannelPlan(multi_sf_channels=[ChannelConfig(906_800_000, 250, rf_chain=0)])
    with pytest.raises(ValueError, match='bandwidth'):
        plan.validate_rf_mapping()


@pytest.mark.asyncio
async def test_bad_mapping_does_not_load_or_reset_hardware():
    plan = ConcentratorChannelPlan(multi_sf_channels=[ChannelConfig(868_100_000, rf_chain=0)])
    source = ConcentratorCaptureSource(channel_plan=plan)
    source._wrapper = MagicMock()
    with pytest.raises(ValueError):
        await source.start()
    assert source._wrapper.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('if_chain', [0, 7, 8])
async def test_if_provenance_survives_hal_and_capture_without_changing_payload(if_chain):
    wrapper = SX1302Wrapper()
    wrapper._lib = MagicMock()
    wrapper._started = True

    def receive(_max, packets):
        pkt = packets[0]
        pkt.size = 4
        pkt.payload[:4] = b'test'
        pkt.status = STAT_CRC_OK
        pkt.if_chain = if_chain
        pkt.freq_hz = 906_875_000
        pkt.datarate = 11
        return 1

    wrapper._lib.lgw_receive.side_effect = receive
    source = ConcentratorCaptureSource()
    source._wrapper = wrapper
    source._running = True
    stream = source.packets()
    try:
        capture = await anext(stream)
        assert capture.if_chain == if_chain
        assert capture.payload == b'test'
        assert capture.capture_source == 'concentrator'
        assert capture.signal.frequency_mhz == 906.875
    finally:
        source._running = False
        await stream.aclose()
    wrapper._lib.lgw_send.assert_not_called()


def test_explicit_zero_overrides_legacy_second_radio_choice():
    plan = ConcentratorChannelPlan(
        multi_sf_channels=[ChannelConfig(907_400_000, rf_chain=0)],
    )
    assert configured_channels(plan) == [(0, True, 0, 600_000)]


def test_disabled_explicit_channel_does_not_require_in_band_frequency():
    plan = ConcentratorChannelPlan(
        multi_sf_channels=[ChannelConfig(1, enabled=False, rf_chain=1)],
    )
    plan.validate_rf_mapping()
