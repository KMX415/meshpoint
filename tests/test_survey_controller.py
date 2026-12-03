"""Survey controller tests against a fake concentrator source (no hardware)."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from src.config import SurveyConfig
from src.hal.sx1302_wrapper import RawFrame
from src.survey import discovery
from src.survey.controller import SurveyController
from src.survey.frames import FrameStore, airtime_ms, make_record
from src.survey.models import (
    KIND_DISCOVER, KIND_PARK, KIND_SURVEY, STATUS_CANCELLED, STATUS_DONE, STATUS_FAILED,
    Job, Step, ValidationError, parse_sync_word,
)
from src.survey.plans import band_mhz, build_plan


def raw(status=0x10, if_chain=8, sf=9, bw_code=0x05, freq=906_375_000, foff=500, size=20, payload=None):
    return RawFrame(status=status, freq_hz=freq, freq_offset_hz=foff, if_chain=if_chain, rf_chain=0, modem_id=0,
                    bandwidth_code=bw_code, spreading_factor=sf, coderate=1, rssi_channel=-90.0, rssi_signal=-91.0,
                    snr=5.0, snr_min=3.0, snr_max=7.0, count_us=1234, fine_timestamp_ns=None, size=size,
                    payload=payload if payload is not None else bytes(range(size)))


class FakeSource:
    """Mimics ConcentratorCaptureSource's survey interface; ``emit`` decides which frames a (plan, sync) produces."""

    def __init__(self, emit=None):
        self.wrapper = SimpleNamespace(tx_blocked=False)
        self.sink = None
        self.plans, self.syncs, self.restored = [], [], 0
        self.fail_next = 0
        self.emit = emit or (lambda plan, sync: [])
        self.plan, self.sync = None, 0x2B
        self._pump = None

    def set_survey_sink(self, sink):
        self.sink = sink
        self.wrapper.tx_blocked = sink is not None

    async def apply_plan(self, plan, syncword):
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("lgw_start() failed")
        self.plans.append(plan)
        self.plan, self.sync = plan, syncword
        await asyncio.sleep(0)

    def set_syncword_runtime(self, word):
        self.syncs.append(word)
        self.sync = word

    async def restore_normal(self):
        self.restored += 1
        self.plan = None

    def pump(self):
        if self.sink and self.plan is not None:
            frames = self.emit(self.plan, self.sync)
            if frames:
                self.sink(frames)


async def run_with_pump(source, coro, step_s=0.01):
    task = asyncio.ensure_future(coro)
    while not task.done():
        source.pump()
        await asyncio.sleep(step_s)
    return await task


def make(source, **cfg):
    config = SurveyConfig(enabled=True, **cfg)
    return SurveyController(source, config, "US", FrameStore(100, None)), config


async def wait_for(predicate, timeout=5.0):
    end = asyncio.get_event_loop().time() + timeout
    while not predicate():
        if asyncio.get_event_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


class ModelTests(unittest.TestCase):
    def test_sync_word_parsing(self):
        self.assertEqual(parse_sync_word("0x2b"), 0x2B)
        self.assertEqual(parse_sync_word("34"), 0x34)
        self.assertEqual(parse_sync_word(18), 18)
        for bad in ("zz", 300, -1, True, None):
            with self.assertRaises(ValidationError):
                parse_sync_word(bad)

    def test_step_validation(self):
        band = band_mhz("US")
        Step(906.375).validate(band, 3600)
        for step in (Step(900.0), Step(906.0, bw_khz=300), Step(906.0, sf=13), Step(906.0, dwell_s=0.01),
                     Step(906.0, sync_words=[]), Step(902.3, multi_sf=True), Step(927.8, multi_sf=True)):
            with self.assertRaises(ValidationError):
                step.validate(band, 3600)

    def test_plan_matches_measured_layout(self):
        plan = build_plan(Step(904.6, bw_khz=500, sf=8, multi_sf=True), "US")
        self.assertEqual(plan.radio_0_freq_hz, 904_600_000)
        self.assertEqual(plan.radio_1_freq_hz, 905_400_000)
        self.assertEqual([c.frequency_hz for c in plan.multi_sf_channels][:2], [903_900_000, 904_100_000])
        self.assertTrue(all(c.enabled for c in plan.multi_sf_channels))
        self.assertEqual((plan.single_sf_channel.bandwidth_khz, plan.single_sf_channel.spreading_factor), (500, 8))

    def test_single_sf_plan_parks_radio_1_and_disables_multi(self):
        plan = build_plan(Step(927.5, bw_khz=500, sf=9), "US")
        self.assertEqual(plan.radio_1_freq_hz, plan.radio_0_freq_hz)
        self.assertFalse(any(c.enabled for c in plan.multi_sf_channels))


class RecordTests(unittest.TestCase):
    def test_airtime_matches_measured_packets(self):
        self.assertAlmostEqual(airtime_ms(9, 250, 1, 40, 16) / 1000, 0.16, delta=0.02)
        self.assertAlmostEqual(airtime_ms(11, 250, 1, 40, 16) / 1000, 0.56, delta=0.02)

    def test_record_fields(self):
        r = make_record(raw(foff=500), {"job": "j", "step": 0, "sync": 0x2B, "switched_at": 0}, store_payload=False)
        self.assertEqual((r["status"], r["modem"], r["bw_khz"], r["sf"], r["cr"], r["sync"]), ("CRC_OK", "single_sf", 250.0, 9, "4/5", "2B"))
        self.assertEqual(r["tx_freq_est_hz"], 906_375_000 - 500)
        self.assertNotIn("payload_hex", r)
        self.assertIsNone(r["preamble"]["max_symbols"])

    def test_multi_sf_frame_bounds_preamble_and_payload_opt_in(self):
        r = make_record(raw(if_chain=3, bw_code=0x04, payload=b"hi"), {"job": "j", "sync": 0x34, "switched_at": 0}, store_payload=True)
        self.assertEqual(r["modem"], "multi_sf")
        self.assertEqual(r["preamble"]["max_symbols"], 13)
        self.assertEqual(r["payload_hex"], "6869")

    def test_crc_bad_has_no_payload_fields(self):
        r = make_record(raw(status=0x11), {"job": "j", "sync": 0x2B, "switched_at": 0}, store_payload=True)
        self.assertEqual(r["status"], "CRC_BAD")
        self.assertNotIn("head8", r)
        self.assertNotIn("payload_hex", r)


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_survey_job_retunes_rotates_sync_and_restores(self):
        source = FakeSource(emit=lambda plan, sync: [raw(freq=plan.radio_0_freq_hz)])
        ctl, _ = make(source)
        await ctl.start()
        job = Job(kind=KIND_SURVEY, steps=[Step(906.375, sync_words=[0x2B, 0x34], dwell_s=0.2, label="a"),
                                           Step(904.6, bw_khz=125, sf=7, dwell_s=0.1, label="b")], repeat=2)
        ctl.submit(job)
        pump = asyncio.ensure_future(self._pump(source))
        await wait_for(lambda: job.status == STATUS_DONE)
        pump.cancel()
        self.assertEqual(len(source.plans), 4)                 # two steps x two repeats, each a different plan from the last
        self.assertIn(0x34, source.syncs)
        self.assertEqual(source.restored, 1)
        self.assertIsNone(source.sink)
        self.assertFalse(source.wrapper.tx_blocked)
        self.assertGreater(job.frames, 0)
        self.assertEqual(ctl.mode, "normal")
        await ctl.stop()

    async def _pump(self, source):
        while True:
            source.pump()
            await asyncio.sleep(0.01)

    async def test_same_plan_does_not_retune_again(self):
        source = FakeSource()
        ctl, _ = make(source)
        await ctl.start()
        job = Job(kind=KIND_SURVEY, steps=[Step(906.375, dwell_s=0.05)], repeat=3)
        ctl.submit(job)
        await wait_for(lambda: job.status == STATUS_DONE)
        self.assertEqual(len(source.plans), 1)
        await ctl.stop()

    async def test_tx_blocked_while_running_and_frames_diverted(self):
        source = FakeSource()
        ctl, _ = make(source)
        await ctl.start()
        job = Job(kind=KIND_PARK, steps=[Step(906.375, dwell_s=0.3)])
        ctl.submit(job)
        await wait_for(lambda: job.status == "running")
        self.assertTrue(source.wrapper.tx_blocked)
        self.assertIsNotNone(source.sink)
        self.assertEqual(ctl.mode, KIND_PARK)
        await wait_for(lambda: job.status == STATUS_DONE)
        self.assertFalse(source.wrapper.tx_blocked)
        await ctl.stop()

    async def test_cancel_running_job_restores_normal(self):
        source = FakeSource()
        ctl, _ = make(source)
        await ctl.start()
        job = Job(kind=KIND_PARK, steps=[Step(906.375, dwell_s=30)])
        ctl.submit(job)
        await wait_for(lambda: job.status == "running")
        await asyncio.sleep(0.05)
        self.assertTrue(ctl.cancel(job.id))
        await wait_for(lambda: job.status == STATUS_CANCELLED)
        await wait_for(lambda: source.restored == 1)
        self.assertEqual(ctl.mode, "normal")
        await ctl.stop()

    async def test_watchdog_ends_overlong_job(self):
        source = FakeSource()
        ctl, _ = make(source, max_job_s=1)
        await ctl.start()
        job = Job(kind=KIND_PARK, steps=[Step(906.375, dwell_s=30)], max_total_s=0.2)
        ctl.submit(job)
        await wait_for(lambda: job.status == STATUS_FAILED, timeout=3)
        self.assertIn("time limit", job.error)
        await wait_for(lambda: source.restored == 1)
        await ctl.stop()

    async def test_three_failed_retunes_fail_the_job_and_still_restore(self):
        source = FakeSource()
        source.fail_next = 3
        ctl, _ = make(source)
        await ctl.start()
        job = Job(kind=KIND_SURVEY, steps=[Step(906.375, dwell_s=0.05), Step(904.6, dwell_s=0.05), Step(910.0, dwell_s=0.05)])
        ctl.submit(job)
        await wait_for(lambda: job.status == STATUS_FAILED)
        self.assertIn("retunes in a row", job.error)
        await wait_for(lambda: source.restored == 1)
        await ctl.stop()

    async def test_payload_stored_only_when_config_allows(self):
        for allow, expected in ((False, False), (True, True)):
            source = FakeSource(emit=lambda plan, sync: [raw(payload=b"abc", size=3)])
            ctl, _ = make(source, allow_payload=allow)
            await ctl.start()
            job = Job(kind=KIND_PARK, steps=[Step(906.375, dwell_s=0.1)], store_payload=True)
            ctl.submit(job)
            pump = asyncio.ensure_future(self._pump(source))
            await wait_for(lambda: job.status == STATUS_DONE)
            pump.cancel()
            rows = ctl.store.since(0)
            self.assertTrue(rows)
            self.assertEqual("payload_hex" in rows[0], expected)
            await ctl.stop()

    async def test_queue_runs_jobs_back_to_back_with_one_restore(self):
        source = FakeSource()
        ctl, _ = make(source)
        await ctl.start()
        a = Job(kind=KIND_PARK, steps=[Step(906.375, dwell_s=0.05)])
        b = Job(kind=KIND_PARK, steps=[Step(904.6, dwell_s=0.05)])
        ctl.submit(a)
        ctl.submit(b)
        await wait_for(lambda: b.status == STATUS_DONE)
        await wait_for(lambda: source.restored == 1)
        self.assertEqual(a.status, STATUS_DONE)
        await ctl.stop()


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # test dwells are far shorter than the 1 s window in which a frame after a sync word change is treated as in-flight
        import src.survey.frames as frames_module
        self._settle = frames_module.SWITCH_SETTLE_S
        frames_module.SWITCH_SETTLE_S = 0.0

    def tearDown(self):
        import src.survey.frames as frames_module
        frames_module.SWITCH_SETTLE_S = self._settle

    async def _discover(self, emit, params=None, budget=60):
        source = FakeSource(emit=emit)
        ctl, _ = make(source)
        await ctl.start()
        p = {"freq_mhz": 906.375, "probe_s": 0.1, "single_s": 0.06, "confirm_s": 0.2, "budget_s": budget, "min_ok": 2}
        p.update(params or {})
        job = Job(kind=KIND_DISCOVER, params=p)
        ctl.submit(job)
        pump = asyncio.ensure_future(self._pump(source))
        await wait_for(lambda: job.status in (STATUS_DONE, STATUS_FAILED), timeout=15)
        pump.cancel()
        await ctl.stop()
        return job, source

    async def _pump(self, source):
        while True:
            source.pump()
            await asyncio.sleep(0.005)

    async def test_finds_multi_sf_signal_in_wide_stage(self):
        # a 125 kHz SF8 LoRaWAN-like uplink at 906.2 MHz heard on multi-SF chain 2 only with sync 0x34
        def emit(plan, sync):
            if sync == 0x34 and plan.multi_sf_channels[0].enabled:
                return [raw(status=0x10, if_chain=2, sf=8, bw_code=0x04, freq=906_200_000, foff=-1500, size=23,
                            payload=bytes([0x00] + [1] * 22))]
            return []
        job, source = await self._discover(emit)
        self.assertEqual(job.status, STATUS_DONE)
        res = job.result
        self.assertEqual(res["status"], "found")
        p = res["parameters"]
        self.assertEqual((p["bw_khz"], p["sf"], p["sync_word"], p["modem"]), (125.0, 8, "34", "multi_sf"))
        self.assertEqual(p["preamble_max_symbols"], 13)
        self.assertEqual(p["tx_freq_est_hz"], 906_200_000 + 1500)
        self.assertEqual(res["searched"][0]["stage"], "wide")
        self.assertNotIn("grid", [s["stage"] for s in res["searched"]])
        # confirmation recentred the plan so the winning channel is one of the eight (100 kHz above the centre)
        self.assertEqual(source.plans[-1].radio_0_freq_hz, 906_100_000)

    async def test_grid_finds_250k_sf11_with_meshtastic_sync(self):
        def emit(plan, sync):
            ch = plan.single_sf_channel
            if not plan.multi_sf_channels[0].enabled and (ch.bandwidth_khz, ch.spreading_factor) == (250, 11) and sync == 0x2B:
                return [raw(if_chain=8, sf=11, bw_code=0x05, freq=906_875_000, foff=300, size=40)]
            return []
        job, _ = await self._discover(emit, {"freq_mhz": 906.875})
        res = job.result
        self.assertEqual(res["status"], "found")
        self.assertEqual((res["parameters"]["bw_khz"], res["parameters"]["sf"], res["parameters"]["sync_word"]), (250.0, 11, "2B"))
        self.assertIn("grid", [s["stage"] for s in res["searched"]])
        grid_steps = [s for s in res["searched"] if s["stage"] == "grid"]
        self.assertEqual((grid_steps[0]["bw_khz"], grid_steps[0]["sf"]), (250, 11))      # first priority
        self.assertEqual(len(grid_steps), 1)                                             # stopped at the first lock

    async def test_hints_prune_the_grid(self):
        job, _ = await self._discover(lambda plan, sync: [], {"hints": {"bw_khz": [500], "sf": [7, 8]}})
        res = job.result
        self.assertEqual(res["status"], "none")
        grid_steps = [s for s in res["searched"] if s["stage"] == "grid"]
        self.assertEqual([(s["bw_khz"], s["sf"]) for s in grid_steps], [(500, 7), (500, 8)])

    async def test_crc_bad_only_is_reported_as_weak(self):
        def emit(plan, sync):
            ch = plan.single_sf_channel
            if not plan.multi_sf_channels[0].enabled and (ch.bandwidth_khz, ch.spreading_factor) == (250, 9) and sync == 0x2B:
                return [raw(status=0x11)]
            return []
        job, _ = await self._discover(emit, {"hints": {"bw_khz": [250], "sf": [9]}})
        self.assertEqual(job.result["status"], "weak")
        self.assertEqual(job.result["candidates"][0]["frames_crc_bad"] > 0, True)

    async def test_budget_limits_the_grid(self):
        job, _ = await self._discover(lambda plan, sync: [], budget=0.5)
        self.assertLess(len([s for s in job.result["searched"] if s["stage"] == "grid"]), 18)

    def test_estimate_uses_measured_retune_cost(self):
        cfg = discovery.settings({"freq_mhz": 906.0})
        self.assertGreater(discovery.estimate_s(cfg), 18 * (12 + 2.9))


if __name__ == "__main__":
    unittest.main()
