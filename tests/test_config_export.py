"""Quick Deploy public channel export."""

from __future__ import annotations

import base64
import unittest
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from meshtastic.protobuf import apponly_pb2, config_pb2

from src.api.routes import config_routes as routes
from src.config import AppConfig, MeshtasticConfig, RadioConfig, TransmitConfig
from src.config_export import build_quick_deploy_export
from src.radio.channel_frequency import resolve_frequency_mhz
from src.radio.presets import MODEM_PRESETS


def decode(payload):
    """Decode the same URL used for the QR code, independent of the preview."""
    fragment = payload["meshtastic_url"].split("/#", 1)[1]
    raw = base64.urlsafe_b64decode(fragment + "=" * (-len(fragment) % 4))
    return apponly_pb2.ChannelSet.FromString(raw)


class TestConfigExport(unittest.TestCase):
    def test_export_uses_public_default_psk_only(self) -> None:
        cfg = AppConfig()
        cfg.radio = RadioConfig(
            region="US",
            frequency_mhz=906.875,
            spreading_factor=11,
            bandwidth_khz=250.0,
            coding_rate="4/5",
        )
        cfg.meshtastic = MeshtasticConfig(
            primary_channel_name="LongFast",
            default_key_b64="wLvS00jm+SlCkdkZ6DRZXvLoqoSgPT+3vh8zX+MJoyQ=",
            channel_keys={"SecretChat": "anotherBase64PSK=="},
        )
        cfg.transmit = TransmitConfig(hop_limit=3)

        payload = build_quick_deploy_export(cfg)

        self.assertFalse(payload["psk_included"])
        self.assertNotIn("channel_keys", payload)
        self.assertNotIn("psk_b64", payload)
        self.assertEqual(payload["channel_name"], "LongFast")
        self.assertEqual(payload["modem_preset"], "LONG_FAST")
        self.assertTrue(payload["meshtastic_url"].startswith("https://meshtastic.org/e/#"))

        channel_set = decode(payload)
        self.assertEqual(len(channel_set.settings), 1)
        self.assertEqual(channel_set.settings[0].name, "LongFast")
        self.assertEqual(bytes(channel_set.settings[0].psk), b"\x01")


@pytest.mark.parametrize("region,mhz", [
    ("US", 906.875), ("EU_868", 869.525), ("ANZ", 916.0), ("IN", 865.4625),
    ("KR", 921.9), ("SG_923", 923.0), ("MY_919", 922.875), ("JP", 923.375),
    ("TW", 923.875), ("TH", 923.875),
])
def test_regional_defaults_survive_export(region, mhz):
    cfg = AppConfig(radio=RadioConfig(region=region))
    payload = build_quick_deploy_export(cfg)
    msg = decode(payload)
    lora = msg.lora_config

    assert config_pb2.Config.LoRaConfig.RegionCode.Name(lora.region) == region
    assert payload["region"] == region
    assert payload["frequency_mhz"] == mhz
    assert lora.use_preset and lora.modem_preset == config_pb2.Config.LoRaConfig.LONG_FAST
    assert not lora.tx_enabled
    assert cfg.radio.frequency_mhz is None  # reading an export never retunes the gateway
    assert resolve_frequency_mhz(
        region=region, channel_num=lora.channel_num, bandwidth_khz=250,
        channel_name=msg.settings[0].name, override_frequency=lora.override_frequency,
    ) == payload["frequency_mhz"]


@pytest.mark.parametrize("region,slot,mhz", [
    ("US", 77, 921.125), ("MY_919", 9, 921.125), ("JP", 1, 920.625),
    ("TW", 20, 924.875), ("TH", 2, 920.375), ("US", 104, 927.875),
    ("ANZ", 20, 919.875), ("IN", 4, 865.875), ("KR", 12, 922.875), ("SG_923", 4, 917.875),
])
def test_explicit_slot_survives_channel_name_and_band_changes(region, slot, mhz):
    cfg = AppConfig(radio=RadioConfig(region=region, slot=slot))
    cfg.meshtastic.primary_channel_name = "Test"
    payload = build_quick_deploy_export(cfg)
    lora = decode(payload).lora_config
    assert lora.channel_num == slot
    assert lora.override_frequency == 0
    assert payload["slot"] == slot
    assert payload["frequency_mhz"] == mhz


def test_eu_gateway_slot_cannot_silently_retune_the_receiving_radio():
    # Legacy EU gateway slot 1 is 863.125 MHz. Peer slot 1 is 869.525 MHz.
    cfg = AppConfig(radio=RadioConfig(region="EU_868", slot=1))
    with pytest.raises(ValueError, match="region"):
        build_quick_deploy_export(cfg)
    cfg.radio.frequency_mhz = 869.525
    lora = decode(build_quick_deploy_export(cfg)).lora_config
    assert lora.channel_num == 1 and lora.override_frequency == 0


@pytest.mark.parametrize("mhz,slot", [(921.125, 77), (921.128, None)])
def test_saved_frequency_wins_over_stale_slot(mhz, slot):
    cfg = AppConfig(radio=RadioConfig(frequency_mhz=mhz, slot=20))
    payload = build_quick_deploy_export(cfg)
    lora = decode(payload).lora_config
    assert lora.channel_num == (slot or 0)
    assert lora.override_frequency == pytest.approx(0 if slot else mhz, abs=0.00004)
    assert payload["slot"] == slot
    assert lora.frequency_offset == 0


@pytest.mark.parametrize("sf,bw,rate", [(9, 250, 6), (8, 125, 7), (10, 500, 8), (12, 125, 5)])
def test_custom_modem_fields_survive_export(sf, bw, rate):
    cfg = AppConfig(radio=RadioConfig(
        slot=9, spreading_factor=sf, bandwidth_khz=bw, coding_rate=f"4/{rate}",
    ))
    payload = build_quick_deploy_export(cfg)
    lora = decode(payload).lora_config
    assert not lora.use_preset
    assert (lora.spread_factor, lora.bandwidth, lora.coding_rate) == (sf, bw, rate)
    assert lora.channel_num == 9
    assert payload["modem_preset"] == "CUSTOM"
    assert payload["modem_preset_display"] == "Custom"
    assert payload["use_preset"] is False


@pytest.mark.parametrize("name,preset", MODEM_PRESETS.items())
def test_named_presets_remain_named_and_respect_receive_only(name, preset):
    cfg = AppConfig(radio=RadioConfig(
        spreading_factor=preset.spreading_factor, bandwidth_khz=preset.bandwidth_khz,
        coding_rate=preset.coding_rate,
    ))
    cfg.transmit.enabled = True
    lora = decode(build_quick_deploy_export(cfg)).lora_config
    assert lora.use_preset
    assert config_pb2.Config.LoRaConfig.ModemPreset.Name(lora.modem_preset) == name
    assert lora.tx_enabled is preset.tx_capable


@pytest.mark.parametrize("enabled", [True, False, "false", 1])
def test_only_explicit_native_tx_opt_in_and_zero_hops(enabled):
    cfg = AppConfig(transmit=TransmitConfig(enabled=enabled, hop_limit=0))
    cfg.meshcore.tx_enabled = not enabled
    payload = build_quick_deploy_export(cfg)
    lora = decode(payload).lora_config
    assert lora.tx_enabled is (enabled is True)
    assert payload["tx_enabled"] == lora.tx_enabled
    assert lora.hop_limit == payload["hop_limit"] == 0
    assert not lora.override_duty_cycle and lora.tx_power == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_import_warning_stays_out_of_the_radio_payload(enabled):
    cfg = AppConfig(transmit=TransmitConfig(enabled=enabled))
    payload = build_quick_deploy_export(cfg)
    assert "no region set" in payload["note"]
    assert "may enable TX" in payload["note"]
    assert "default MQTT topic root" in payload["note"]
    channel_set = decode(payload)
    assert channel_set.lora_config.tx_enabled is enabled
    assert {field.name for field, _ in channel_set.ListFields()} == {"settings", "lora_config"}
    assert channel_set.settings[0].name == payload["channel_name"]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    {"region": "UNSET"}, {"region": "EU_433"}, {"region": "unknown"},
    {"slot": 0}, {"slot": True}, {"slot": 105}, {"frequency_mhz": float("nan")},
    {"frequency_mhz": 899}, {"frequency_mhz": 927.99}, {"bandwidth_khz": 62.5},
    {"spreading_factor": 13}, {"bandwidth_khz": 333}, {"coding_rate": "4/9"},
])
async def test_unrepresentable_settings_have_no_fallback_export(invalid):
    cfg = AppConfig(radio=RadioConfig(**invalid))
    with patch.object(routes, "_config", cfg), pytest.raises(HTTPException) as exc:
        await routes.export_quick_deploy()
    assert exc.value.status_code == 422
    assert "meshtastic.org" not in exc.value.detail


@pytest.mark.asyncio
async def test_radio_editor_saves_mhz_only_then_exports_matching_slot():
    cfg = AppConfig(radio=RadioConfig(slot=20, frequency_mhz=906.875))
    with patch.object(routes, "_config", cfg), patch.object(routes, "save_section_to_yaml"):
        await routes.update_radio(routes.RadioUpdate(preset="LONG_SLOW", frequency_mhz=905.3125))
        payload = await routes.export_quick_deploy()
    lora = decode(payload).lora_config
    assert lora.channel_num == 27 and lora.override_frequency == 0
    assert lora.use_preset and lora.modem_preset == config_pb2.Config.LoRaConfig.LONG_SLOW
