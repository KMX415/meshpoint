"""Multi-SF startup/restart coverage with an existing HAL's defaults."""
import ctypes
from unittest.mock import MagicMock, patch

import pytest

from src.hal.concentrator_config import ChannelConfig, ConcentratorChannelPlan
from src.hal.sx1302_wrapper import SX1302Wrapper


def configured(channels, service=True):
    w = SX1302Wrapper()
    lib = MagicMock()
    registers = {}

    def start():
        registers.update({553: 10, 554: 0, 916: 8, 917: 0, 357: 255})
        return 0

    def write(reg, value):
        registers[reg] = value
        return 0

    def read(reg, ptr):
        ctypes.cast(ptr, ctypes.POINTER(ctypes.c_int32))[0] = registers[reg]
        return 0

    lib.lgw_start.side_effect = start
    lib.lgw_reg_w.side_effect = write
    lib.lgw_reg_r.side_effect = read
    w._lib = lib
    plan = ConcentratorChannelPlan()
    plan.multi_sf_channels = channels
    plan.single_sf_channel = ChannelConfig(frequency_hz=906875000) if service else None
    with patch.object(w, '_configure_board'), patch.object(w, '_configure_rf_chains'), patch.object(w, '_configure_if_channels'), patch.object(w, '_configure_sx1261_for_spectral_scan'):
        w.configure(plan)
    return w, lib, registers


def test_start_and_restart_restore_both_modems_without_changing_sf_mask_or_tx():
    w, lib, registers = configured([ChannelConfig(frequency_hz=906200000)])
    for _ in range(2):
        w.start()
        assert w._started
        assert registers == {553: 16, 554: 0, 916: 16, 917: 0, 357: 255}
        w.stop()
    assert [c.args for c in lib.lgw_reg_w.call_args_list] == [(553, 16), (554, 0), (916, 16), (917, 0)] * 2
    lib.lgw_send.assert_not_called()
    lib.lgw_txgain_setconf.assert_not_called()


@pytest.mark.parametrize('channels', [[], [ChannelConfig(frequency_hz=906200000, enabled=False)]])
def test_disabled_multi_sf_does_not_touch_its_registers(channels):
    w, lib, registers = configured(channels)
    w.start()
    assert registers[553] == 10
    assert [c.args for c in lib.lgw_reg_w.call_args_list] == [(916, 16), (917, 0)]


def test_multi_sf_only_preserves_disabled_service_modem():
    w, lib, registers = configured([ChannelConfig(frequency_hz=906200000)], service=False)
    w.start()
    assert registers[553] == 16
    assert registers[916] == 8
    assert [c.args for c in lib.lgw_reg_w.call_args_list] == [(553, 16), (554, 0)]


@pytest.mark.parametrize('failure', ['write_low', 'write_high', 'read_low', 'read_high', 'mismatch', 'missing', 'start'])
def test_failure_never_reports_started(failure):
    w, lib, _ = configured([ChannelConfig(frequency_hz=906200000)])
    if failure.startswith('write'):
        failed = 553 if failure.endswith('low') else 554
        lib.lgw_reg_w.side_effect = lambda reg, value: -1 if reg == failed else 0
    elif failure.startswith('read'):
        lib.lgw_reg_r.side_effect = None
        lib.lgw_reg_r.return_value = -1
        if failure.endswith('high'):
            lib.lgw_reg_r.side_effect = [0, -1]
    elif failure == 'mismatch':
        lib.lgw_reg_r.side_effect = None
        lib.lgw_reg_r.return_value = 0
    elif failure == 'missing':
        del lib.lgw_reg_w
    else:
        lib.lgw_start.side_effect = None
        lib.lgw_start.return_value = -1
    with pytest.raises(RuntimeError):
        w.start()
    assert not w._started
    if failure == 'start':
        lib.lgw_reg_w.assert_not_called()
    else:
        lib.lgw_stop.assert_called_once()
