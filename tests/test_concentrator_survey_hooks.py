"""ConcentratorCaptureSource survey hooks: frame diversion, plan swap and restore, TX block."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from src.capture.concentrator_source import ConcentratorCaptureSource
from src.hal.sx1302_wrapper import SX1302Wrapper


def make_source():
    source = ConcentratorCaptureSource()
    wrapper = mock.Mock()
    wrapper.tx_blocked = False
    wrapper.receive.return_value = []
    wrapper.receive_raw.return_value = []
    source._wrapper = wrapper

    async def fake_start():
        source._running = True

    source.start = fake_start
    return source, wrapper


class SurveyHooks(unittest.IsolatedAsyncioTestCase):
    async def test_sink_diverts_frames_and_blocks_tx_until_cleared(self):
        source, wrapper = make_source()
        source._running = True
        got = []
        source.set_survey_sink(got.extend)
        self.assertTrue(wrapper.tx_blocked)
        wrapper.receive_raw.return_value = ["frame"]
        gen = source.packets()
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())              # nothing is yielded to the decode pipeline
        self.assertTrue(got)
        wrapper.receive.assert_not_called()
        source._running = False
        task.cancel()
        source.set_survey_sink(None)
        self.assertFalse(wrapper.tx_blocked)

    async def test_normal_path_untouched_without_sink(self):
        source, wrapper = make_source()
        source._running = True
        wrapper.receive.return_value = []
        gen = source.packets()
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.05)
        wrapper.receive.assert_called()
        wrapper.receive_raw.assert_not_called()
        source._running = False
        task.cancel()

    async def test_apply_plan_swaps_and_restore_puts_back_the_original(self):
        source, wrapper = make_source()
        original_plan, original_sync = source.normal_plan, source.normal_syncword
        new_plan = mock.Mock()
        await source.apply_plan(new_plan, 0x34)
        wrapper.stop.assert_called_once()
        self.assertIs(source._channel_plan, new_plan)
        self.assertEqual(source._syncword, 0x34)
        self.assertFalse(source._restarting)
        await source.restore_normal()
        self.assertIs(source._channel_plan, original_plan)
        self.assertEqual(source._syncword, original_sync)

    async def test_failed_apply_still_unsuspends(self):
        source, _ = make_source()

        async def boom():
            raise RuntimeError("lgw_start() failed")

        source.start = boom
        with self.assertRaises(RuntimeError):
            await source.apply_plan(mock.Mock(), 0x2B)
        self.assertFalse(source._restarting)


class WrapperTxBlock(unittest.TestCase):
    def test_send_refused_while_blocked(self):
        wrapper = SX1302Wrapper.__new__(SX1302Wrapper)
        wrapper.tx_blocked = True
        wrapper._started = True
        wrapper._lib = mock.Mock()
        self.assertEqual(wrapper.send(mock.Mock()), -1)
        wrapper._lib.lgw_send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
