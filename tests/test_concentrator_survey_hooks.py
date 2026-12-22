"""Survey ownership of the real capture source and wrapper: isolation, TX races, plan swap and restoration."""

from __future__ import annotations

import asyncio
import threading
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest import mock

from src.capture.concentrator_source import ConcentratorCaptureSource
from src.config import RadioConfig, TransmitConfig
from src.hal import sx1302_access as access
from src.hal.sx1302_types import LgwPktTxS
from src.hal.sx1302_wrapper import BW_125KHZ, BW_250KHZ, ConcentratorPacket, SX1302Wrapper
from src.radio.receive_policy import permits_packet_tx
from src.survey.models import Step
from src.survey.plans import build_plan
from src.transmit.tx_service import TxService

SURVEY_PLAN = build_plan(Step(904.6, bw_khz=125, sf=7, multi_sf=True), "US")
NETWORK = {"id": "extra", "preset": "LONG_SLOW", "tuning": {"kind": "frequency", "frequency_hz": 905312500}}


def make_source():
    """A source with one additional network, on a mocked HAL wrapper that tracks the TX block."""
    source = ConcentratorCaptureSource(
        radio_config=RadioConfig(region="US", frequency_mhz=906.875, bandwidth_khz=250, spreading_factor=11),
        additional_receive={"mode": "explicit", "networks": [NETWORK]},
    )
    wrapper = mock.MagicMock(tx_blocked=False)
    wrapper.set_tx_blocked.side_effect = lambda value: setattr(wrapper, "tx_blocked", value)
    wrapper.receive.return_value = []
    wrapper.receive_raw.return_value = []
    source._wrapper = wrapper
    assert source._receive_rows, source._receive_error
    return source, wrapper


class SurveyHooks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.source, self.wrapper = make_source()
        await self.source.start()

    def assert_isolated(self):
        self.assertTrue(self.wrapper.tx_blocked)
        self.assertTrue(self.source.survey_engaged)
        self.assertFalse(self.source._receive_epoch.active)

    async def test_frames_diverted_while_engaged(self):
        got = []
        await self.source.engage_survey(got.extend)
        self.wrapper.receive_raw.return_value = ["frame"]
        task = asyncio.ensure_future(self.source.packets().__anext__())
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())              # nothing is yielded to the decode pipeline
        self.assertTrue(got)
        self.wrapper.receive.assert_not_called()
        self.assert_isolated()
        task.cancel()

    async def test_normal_path_untouched_without_survey(self):
        task = asyncio.ensure_future(self.source.packets().__anext__())
        await asyncio.sleep(0.05)
        self.wrapper.receive.assert_called()
        self.wrapper.receive_raw.assert_not_called()
        task.cancel()

    async def test_transitions_invalidate_old_provenance_and_preserve_every_receive_plan(self):
        packets = [ConcentratorPacket(b"main", 906875000, -60, 5, 11, BW_250KHZ, 1, True, 0, 8),
                   ConcentratorPacket(b"extra", 905312500, -60, 5, 12, BW_125KHZ, 1, True, 0,
                                      self.source._receive_rows[0]["if_chain"])]
        self.wrapper.receive.return_value = packets
        stream = self.source.packets()
        before, _ = await anext(stream), await anext(stream)
        self.assertTrue(permits_packet_tx(before))
        plan, rows = deepcopy(self.source._channel_plan), deepcopy(self.source._receive_rows)
        counts = deepcopy(self.source._receive_counts)

        await self.source.engage_survey(lambda frames: None)
        self.assertFalse(permits_packet_tx(before))
        await self.source.apply_plan(SURVEY_PLAN, 0x34)
        self.assert_isolated()
        await self.source.restore_normal()

        self.assertFalse(permits_packet_tx(before))              # old captures stay stale after the restore
        self.assertEqual(self.source._channel_plan, plan)
        self.assertEqual(self.source._receive_rows, rows)
        self.assertEqual(self.source._receive_counts, counts)
        self.assertEqual(self.source._syncword, 0x2B)
        self.assertIsNone(self.source._receive_error)
        self.assertFalse(self.wrapper.tx_blocked)
        after, extra = await anext(stream), await anext(stream)  # the same iterator carries on
        self.assertTrue(permits_packet_tx(after))
        self.assertFalse(permits_packet_tx(extra))
        self.assertEqual(extra.receive_origin.network_id, "extra")
        await stream.aclose()

    async def test_failed_survey_plan_does_not_fall_back_or_lose_networks(self):
        rows = deepcopy(self.source._receive_rows)
        await self.source.engage_survey(lambda frames: None)
        self.wrapper.start.reset_mock()
        self.wrapper.start.side_effect = RuntimeError("lgw_start() failed")
        with self.assertRaises(RuntimeError):
            await self.source.apply_plan(SURVEY_PLAN, 0x34)
        self.wrapper.start.assert_called_once()                  # no second start on a reduced plan
        self.assertFalse(self.source._restarting)
        self.assertEqual(self.source._receive_rows, rows)
        self.assert_isolated()

    async def test_failed_restore_raises_and_stays_isolated(self):
        await self.source.engage_survey(lambda frames: None)
        await self.source.apply_plan(SURVEY_PLAN, 0x34)
        self.wrapper.start.side_effect = [RuntimeError("lgw_start() failed"), None]
        with self.assertRaises(RuntimeError):
            await self.source.restore_normal()
        self.assert_isolated()
        await self.source.restore_normal()
        self.assertFalse(self.source.survey_engaged)
        self.assertTrue(self.source._receive_epoch.active)

    async def test_reduced_restore_is_reported_and_the_full_plan_can_return(self):
        plan, rows = self.source._channel_plan, self.source._receive_rows
        await self.source.engage_survey(lambda frames: None)
        self.assertTrue(self.source.can_restore_reduced)
        await self.source.restore_reduced()
        self.assertFalse(self.wrapper.tx_blocked)
        self.assertEqual(self.source.receive_status()["listeners"], [])
        self.assertIn("main channel only", self.source.receive_status()["error"])
        self.assertEqual(self.source._channel_plan.single_sf_channel, plan.single_sf_channel)
        await self.source.engage_survey(lambda frames: None)
        await self.source.restore_normal()
        self.assertIs(self.source._channel_plan, plan)
        self.assertEqual(self.source._receive_rows, rows)
        self.assertIsNone(self.source.receive_status()["error"])

    async def test_startup_fallback_is_restored_as_it_was(self):
        source, wrapper = make_source()
        wrapper.start.side_effect = [RuntimeError("lgw_start() failed"), None, None, None]
        await source.start()
        error = source._receive_error
        self.assertTrue(error)
        await source.engage_survey(lambda frames: None)
        self.assertFalse(source.can_restore_reduced)
        await source.apply_plan(SURVEY_PLAN, 0x34)
        await source.restore_normal()
        self.assertEqual(source._receive_error, error)
        self.assertEqual(source._channel_plan.multi_sf_channels, [])

    async def test_restart_action_is_refused_during_a_survey(self):
        await self.source.engage_survey(lambda frames: None)
        await self.source.apply_plan(SURVEY_PLAN, 0x34)
        with self.assertRaises(RuntimeError):
            await self.source.restart_pipeline()
        self.assertTrue(self.source.is_running)
        await self.source.restore_normal()
        await self.source.restart_pipeline()
        self.assertTrue(self.source._receive_epoch.active)

    async def test_nothing_restarts_the_radio_after_stop(self):
        await self.source.engage_survey(lambda frames: None)
        await self.source.stop()
        self.wrapper.start.reset_mock()
        for call in (self.source.apply_plan(SURVEY_PLAN, 0x34), self.source.restore_normal()):
            with self.assertRaises(RuntimeError):
                await call
        self.wrapper.start.assert_not_called()
        self.assertTrue(self.wrapper.tx_blocked)

    async def test_plan_change_needs_ownership(self):
        with self.assertRaises(RuntimeError):
            await self.source.apply_plan(SURVEY_PLAN, 0x34)
        self.assertTrue(self.source._receive_epoch.active)


class TxOwnership(unittest.IsolatedAsyncioTestCase):
    """The real wrapper and arbitration code, with only the HAL library faked."""

    async def asyncSetUp(self):
        self.source, _ = make_source()
        wrapper = self.wrapper = SX1302Wrapper(lib_path="unused")
        self.source._wrapper = wrapper
        self.source._running = wrapper._started = True
        wrapper._lib = mock.Mock()
        wrapper._lib.lgw_time_on_air.return_value = 10
        wrapper._lib.lgw_send.return_value = 0
        self.state = access.TX_FREE

        def status(chain, kind, output):
            output._obj.value = self.state
            return 0

        wrapper._lib.lgw_status.side_effect = status

    async def test_send_waiting_for_tx_ownership_is_refused(self):
        access.TX_LOCK.acquire()
        try:
            send = asyncio.create_task(asyncio.to_thread(self.wrapper.send, LgwPktTxS()))
            await asyncio.sleep(0.05)                            # past the first check, waiting for the lock
            engage = asyncio.create_task(self.source.engage_survey(lambda frames: None))
            await asyncio.sleep(0.05)
            self.assertTrue(self.wrapper.tx_blocked)
            self.assertFalse(engage.done())
        finally:
            access.TX_LOCK.release()
        await engage
        self.assertEqual(await send, access.TX_REFUSED_SURVEY)
        self.wrapper._lib.lgw_send.assert_not_called()

    async def test_send_waiting_for_a_busy_radio_is_refused(self):
        self.state = access.TX_EMITTING
        send = asyncio.create_task(asyncio.to_thread(self.wrapper.send, LgwPktTxS()))
        await asyncio.sleep(0.05)
        await self.source.engage_survey(lambda frames: None)
        self.assertEqual(await send, access.TX_REFUSED_SURVEY)
        self.wrapper._lib.lgw_send.assert_not_called()

    async def test_running_transmission_finishes_before_the_radio_is_taken(self):
        on_air = threading.Event()

        def lgw_send(packet):
            self.state = access.TX_EMITTING
            on_air.set()
            return 0

        self.wrapper._lib.lgw_send.side_effect = lgw_send
        send = asyncio.create_task(asyncio.to_thread(self.wrapper.send, LgwPktTxS()))
        await asyncio.to_thread(on_air.wait, 2)
        engage = asyncio.create_task(self.source.engage_survey(lambda frames: None))
        await asyncio.sleep(0.05)
        self.assertFalse(engage.done())
        self.wrapper._lib.lgw_stop.assert_not_called()
        self.state = access.TX_FREE
        await engage
        self.assertEqual(await send, 0)

    async def test_stuck_transmission_fails_the_engage_but_stays_isolated(self):
        with access.TX_LOCK, mock.patch("src.capture.concentrator_source.SURVEY_TX_DRAIN_S", 0.01):
            with self.assertRaises(RuntimeError):
                await self.source.engage_survey(lambda frames: None)
        self.assertTrue(self.wrapper.tx_blocked)
        self.assertTrue(self.source.survey_engaged)

    async def test_refused_send_uses_no_duty_cycle_and_says_why(self):
        self.wrapper.set_tx_blocked(True)
        tx = TxService(wrapper=self.wrapper, transmit_config=TransmitConfig(enabled=True), duty_tracker=mock.Mock())
        tx._duty.check_budget.return_value = True
        code = await tx._send_native(SimpleNamespace(rf_power=20), 120)
        self.assertEqual(code, access.TX_REFUSED_SURVEY)
        tx._duty.record_tx.assert_not_called()
        self.assertIn("survey", tx._native_send_error(code))


if __name__ == "__main__":
    unittest.main()
