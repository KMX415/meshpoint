"""Software-only regression coverage for #173."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException
from src.api.routes import config_routes as routes
from src.cli.setup_wizard import _step_region, SUPPORTED_REGIONS
from src.config import AppConfig, RadioConfig, _resolve_radio_frequency, load_config
from src.hal.concentrator_config import ConcentratorChannelPlan as Plan
from src.radio.additional_regions import ADDITIONAL_REGIONS
from src.radio.channel_frequency import resolve_frequency_mhz

class RegionTests(unittest.TestCase):
    def test_upstream_vectors(self):
        expected = {"MY_919": (922.875, 921.125), "JP": (923.375, 920.625),
                    "TW": (923.875, 922.125), "TH": (923.875, 922.125)}
        for region, values in expected.items():
            for name, freq in zip(("LongFast", "MediumFast"), values):
                with self.subTest(region=region, name=name):
                    radio = RadioConfig(region=region)
                    _resolve_radio_frequency(radio, name)
                    self.assertEqual(radio.frequency_mhz, freq)
                    self.assertEqual(resolve_frequency_mhz(region=region, channel_num=0,
                        bandwidth_khz=250, channel_name=name), freq)
    def test_edge_slots_and_invalid_slots(self):
        for region, (low, high, _, _) in ADDITIONAL_REGIONS.items():
            for bw in (125, 250, 500):
                count = int((high-low)*1000/bw)
                for slot, expected in ((1, low+bw/2000), (count, high-bw/2000)):
                    radio = RadioConfig(region=region, slot=slot, bandwidth_khz=bw)
                    _resolve_radio_frequency(radio)
                    self.assertEqual(radio.frequency_mhz, expected)
                for slot in (-1, count+1):
                    with self.assertRaises(ValueError):
                        _resolve_radio_frequency(RadioConfig(region=region, slot=slot, bandwidth_khz=bw))
    def test_explicit_frequency_wins(self):
        radio = RadioConfig(region="MY_919", slot=999, frequency_mhz=921.125)
        _resolve_radio_frequency(radio, "Other")
        self.assertEqual(radio.frequency_mhz,921.125)
    def test_yaml_load_preserves_explicit_frequency_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"local.yaml"
            source="radio:\n  region: MY_919\n  frequency_mhz: 921.125\n  spreading_factor: 9\n"
            path.write_text(source)
            self.assertEqual(load_config(str(path)).radio.frequency_mhz,921.125)
            self.assertEqual(path.read_text(),source)
    def test_unsupported_gateway_settings(self):
        for region,(low,high,_,_) in ADDITIONAL_REGIONS.items():
            for freq,bw,sf in ((low,250,11),(high,250,11),(float("nan"),250,11),(low+1,62.5,12),(low+1,250,6)):
                with self.assertRaises(ValueError):
                    Plan.from_radio_config(region,freq,sf,bw)
    def test_enabled_channel_edges_and_service_parameters(self):
        for region,(low,high,default,_) in ADDITIONAL_REGIONS.items():
            for bw in (125,250,500):
                for freq in (low+bw/2000,high-bw/2000):
                    plan=Plan.from_radio_config(region,freq,9,bw)
                    self.assertEqual(plan.single_sf_channel.spreading_factor,9)
                    self.assertEqual(plan.single_sf_channel.frequency_hz,round(freq*1e6))
                    for ch in [plan.single_sf_channel,*plan.multi_sf_channels]:
                        if ch.enabled:
                            self.assertGreaterEqual(ch.frequency_hz-ch.bandwidth_khz*500,low*1e6)
                            self.assertLessEqual(ch.frequency_hz+ch.bandwidth_khz*500,high*1e6)
            self.assertEqual(Plan.for_region(region).single_sf_channel.frequency_hz,round(default*1e6))
    def test_setup_selection(self):
        for region in ADDITIONAL_REGIONS:
            cfg={}
            with patch("src.cli.setup_wizard._prompt",return_value=str(SUPPORTED_REGIONS.index(region)+1)):
                _step_region(cfg)
            self.assertEqual(cfg["radio"]["region"],region)
    def test_new_defaults_do_not_expand_legacy_fallbacks(self):
        for region in ("EU_868", "IN", "KR"):
            with self.assertRaises(ValueError):
                Plan.from_radio_config(region, 923.375)

    def test_legacy_defaults_and_eu_slot_unchanged(self):
        for region,freq in {"US":906.875,"EU_868":869.525,"ANZ":916.0,"IN":865.4625,"KR":921.9,"SG_923":923.0}.items():
            radio=RadioConfig(region=region)
            _resolve_radio_frequency(radio)
            self.assertEqual(radio.frequency_mhz,freq)
        radio=RadioConfig(region="EU_868",slot=1)
        _resolve_radio_frequency(radio)
        self.assertEqual(radio.frequency_mhz,863.125)

class RegionApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_save_and_reject_without_mutation(self):
        cfg=AppConfig()
        cfg.radio.frequency_mhz=906.875
        with patch.object(routes,"_config",cfg),patch.object(routes,"save_section_to_yaml") as save:
            result=await routes.update_radio(routes.RadioUpdate(region="MY_919",preset="MEDIUM_FAST",frequency_mhz=921.125))
            self.assertTrue(result["restart_required"])
            self.assertEqual(cfg.radio.spreading_factor,9)
            save.reset_mock()
            with self.assertRaises(HTTPException) as failure:
                await routes.update_radio(routes.RadioUpdate(frequency_mhz=924.0))
            self.assertEqual(failure.exception.status_code,400)
            save.assert_not_called()
            self.assertEqual(cfg.radio.frequency_mhz,921.125)
    async def test_japan_enable_rejected_before_mutation(self):
        cfg=AppConfig()
        cfg.radio.region="JP"
        cfg.transmit.enabled=False
        cfg.transmit.tx_power_dbm=22
        with patch.object(routes,"_config",cfg),patch.object(routes,"save_section_to_yaml") as save:
            with self.assertRaises(HTTPException):
                await routes.update_transmit(routes.TransmitUpdate(enabled=True))
            save.assert_not_called()
            self.assertFalse(cfg.transmit.enabled)
            await routes.update_transmit(routes.TransmitUpdate(enabled=True,tx_power_dbm=13))
            self.assertTrue(cfg.transmit.enabled)

    async def test_native_tx_power_guard_uses_no_hardware(self):
        from unittest.mock import Mock
        from src.transmit.tx_service import TxService
        from src.config import TransmitConfig
        for region,power,allowed in (("JP",22,False),("JP",13,True),("MY_919",28,False),("TW",27,True),("TH",28,False),("US",22,True)):
            wrapper=Mock()
            wrapper.send.return_value=0
            service=TxService(wrapper=wrapper,transmit_config=TransmitConfig(),radio_config=RadioConfig(region=region),persist_derived_node_id=False)
            result=await service._send_native(Mock(rf_power=power),10)
            self.assertEqual(result,0 if allowed else -4)
            self.assertEqual(wrapper.send.call_count,1 if allowed else 0)

    async def test_explicit_listeners_use_new_region_edges(self):
        from src.radio.additional_receive import build_receive_plan

        for region, (low, high, default, _) in ADDITIONAL_REGIONS.items():
            radio = RadioConfig(region=region, frequency_mhz=default)
            count = round((high - low) * 8)
            for slot, expected in [(1, low + 0.0625), (count, high - 0.0625)]:
                net = dict(id="aux", preset="LONG_SLOW", tuning=dict(kind="slot", slot=slot))
                settings = dict(mode="explicit", networks=[net])
                plan, rows = build_receive_plan(radio, settings)
                self.assertEqual(rows[0]["frequency_hz"], round(expected * 1e6))
                self.assertEqual(plan.single_sf_channel.frequency_hz, round(default * 1e6))
            net["tuning"]["slot"] = count + 1
            with self.assertRaises(ValueError):
                build_receive_plan(radio, settings)

    async def test_region_change_checks_both_guards_before_saving(self):
        cfg = AppConfig()
        cfg.radio.frequency_mhz = 906.875
        cfg.transmit.enabled = True
        cfg.transmit.tx_power_dbm = 22
        net = dict(id="aux", preset="LONG_SLOW", tuning=dict(kind="slot", slot=1))
        cfg.additional_receive = dict(mode="explicit", networks=[net])
        with patch.object(routes, "_config", cfg), patch.object(routes, "save_section_to_yaml") as save:
            with self.assertRaises(HTTPException) as exc:
                await routes.update_radio(routes.RadioUpdate(region="JP"))
            self.assertIn("power", str(exc.exception.detail))
            cfg.transmit.tx_power_dbm = 13
            net["tuning"]["slot"] = 25
            with self.assertRaises(HTTPException) as exc:
                await routes.update_radio(routes.RadioUpdate(region="JP"))
            self.assertEqual(exc.exception.status_code, 422)
            self.assertIn("aux", str(exc.exception.detail))
            save.assert_not_called()
            self.assertEqual((cfg.radio.region, cfg.radio.frequency_mhz), ("US", 906.875))
            net["tuning"]["slot"] = 24
            await routes.update_radio(routes.RadioUpdate(region="JP"))
            self.assertEqual(cfg.radio.region, "JP")

    async def test_receive_only_and_power_errors_are_distinct(self):
        from unittest.mock import Mock
        from src.transmit.tx_service import TxService
        from src.config import TransmitConfig

        wrapper = Mock()
        tx = TxService(wrapper=wrapper, transmit_config=TransmitConfig(),
                       radio_config=RadioConfig(region="JP"), persist_derived_node_id=False)
        trigger = Mock(receive_origin=None, capture_source="concentrator")
        denied = await tx._send_native(Mock(rf_power=13), 10, trigger=trigger)
        over = await tx._send_native(Mock(rf_power=14), 10)
        self.assertIn("receive-only", tx._native_send_error(denied))
        self.assertIn("power", tx._native_send_error(over))
        wrapper.send.assert_not_called()

    async def test_region_defaults(self):
        for region,(_,_,freq,_) in ADDITIONAL_REGIONS.items():
            cfg=AppConfig()
            cfg.radio.frequency_mhz=906.875
            with patch.object(routes,"_config",cfg),patch.object(routes,"save_section_to_yaml"):
                await routes.update_radio(routes.RadioUpdate(region=region))
            self.assertEqual(cfg.radio.frequency_mhz,freq)

if __name__ == "__main__":
    unittest.main()
