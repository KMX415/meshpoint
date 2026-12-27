"""Public Meshtastic Quick Deploy export (QR URL + JSON).

Builds a standard ``https://meshtastic.org/e/#…`` channel URL using the
gateway's saved radio settings and the public default PSK only.
Private channel keys are never included.
"""

from __future__ import annotations

import base64
from dataclasses import replace

from meshtastic.protobuf import apponly_pb2, config_pb2

from src.config import AppConfig, _resolve_radio_frequency
from src.radio.channel_frequency import slot_for_frequency
from src.radio.presets import MODEM_PRESETS, SUPPORTED_REGIONS, preset_from_params

# Meshtastic well-known default key (base64 ``AQ==``).
_PUBLIC_PSK = b"\x01"


def build_quick_deploy_export(cfg: AppConfig) -> dict:
    """Return a public channel and the tuning a Meshtastic radio should import."""
    radio = replace(cfg.radio)
    tx = cfg.transmit
    if radio.region not in SUPPORTED_REGIONS:
        raise ValueError("Unsupported Quick Deploy region")

    sf, bw, cr = radio.spreading_factor, radio.bandwidth_khz, radio.coding_rate
    if (
        type(sf) is not int or not 5 <= sf <= 12
        or bw not in (62.5, 125, 250, 500)
        or cr not in ("4/5", "4/6", "4/7", "4/8")
    ):
        raise ValueError("Unsupported Quick Deploy modem settings")
    preset_key = preset_from_params(sf, bw, cr)
    preset = MODEM_PRESETS[preset_key] if preset_key else None
    display = preset.display_name if preset else "Custom"
    channel_name = (cfg.meshtastic.primary_channel_name or display).strip()[:11]

    channel_set = apponly_pb2.ChannelSet()
    lora = channel_set.lora_config
    lora.region = config_pb2.Config.LoRaConfig.RegionCode.Value(radio.region)
    lora.use_preset = preset is not None
    if preset:
        lora.modem_preset = config_pb2.Config.LoRaConfig.ModemPreset.Value(preset.name)
    else:
        # Custom bandwidth is an integer in kHz. Only the named RX-only
        # VeryLongSlow preset can carry a fractional 62.5 kHz bandwidth.
        if bw == 62.5:
            raise ValueError("Unsupported custom bandwidth")
        lora.bandwidth = int(bw)
        lora.spread_factor = sf
        lora.coding_rate = int(cr.split("/")[1])

    # The editor saves MHz even in slot mode. Use the effective frequency
    # rather than trusting a possibly stale YAML slot, without mutating cfg.
    if radio.frequency_mhz is None and radio.slot is not None:
        if type(radio.slot) is not int or radio.slot < 1:
            raise ValueError("Invalid Quick Deploy slot")
    _resolve_radio_frequency(radio, cfg.meshtastic.primary_channel_name)
    slot = slot_for_frequency(radio.region, radio.frequency_mhz, bw)
    if slot is not None:
        lora.channel_num = slot
    else:
        lora.override_frequency = radio.frequency_mhz

    lora.hop_limit = max(0, min(int(tx.hop_limit), 7))
    lora.tx_enabled = tx.enabled is True and (preset is None or preset.tx_capable)

    settings = channel_set.settings.add()
    settings.name = channel_name
    settings.psk = _PUBLIC_PSK

    raw = channel_set.SerializeToString()
    fragment = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    meshtastic_url = f"https://meshtastic.org/e/#{fragment}"

    payload = {
        "channel_name": channel_name,
        "frequency_mhz": radio.frequency_mhz,
        "region": radio.region,
        "slot": slot,
        "use_preset": lora.use_preset,
        "modem_preset": preset_key or "CUSTOM",
        "modem_preset_display": display,
        "spreading_factor": radio.spreading_factor,
        "bandwidth_khz": radio.bandwidth_khz,
        "coding_rate": radio.coding_rate,
        "hop_limit": lora.hop_limit,
        "tx_enabled": lora.tx_enabled,
        "meshtastic_url": meshtastic_url,
        "psk_included": False,
        "device_name": cfg.device.device_name,
        "note": (
            "Public default channel only (standard Meshtastic PSK). "
            "Private channel keys from this Meshpoint are not exported. "
            "Check TX on the receiving radio after import. If the radio has no region set, "
            "Meshtastic may enable TX even when the export disables it. "
            "Changing regions can also update the radio's default MQTT topic root."
        ),
    }
    _assert_no_secrets(payload)
    return payload


def _assert_no_secrets(payload: dict) -> None:
    """Defensive check: response must not leak configured private keys."""
    if payload.get("psk_included"):
        raise ValueError("export must not include private PSK material")
    forbidden = {"psk_b64", "default_key_b64", "channel_keys", "private_key"}
    for key in payload:
        if key in forbidden or key.endswith("_key_b64"):
            raise ValueError(f"export must not include secret field: {key}")
