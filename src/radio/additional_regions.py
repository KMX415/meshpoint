"""Additive gateway regions for #173; existing regional behavior is unchanged.

Meshtastic firmware RadioInterface.cpp, commit
65961e2cd524f1746e855357c1991a9d3f639892 (regions and slot formula).
MY_919 requested by fachos in #91 / #173. Definitions are software
compatibility data, not certification of a particular RF front end.
"""
from __future__ import annotations

import math

# Region: (lower MHz, upper MHz, LongFast default MHz, display name).
ADDITIONAL_REGIONS = {
    "MY_919": (919.0, 924.0, 922.875, "Malaysia 919"),
    "JP": (920.5, 923.5, 923.375, "Japan 920"),
    "TW": (920.0, 925.0, 923.875, "Taiwan 920"),
    "TH": (920.0, 925.0, 923.875, "Thailand 920"),
}


def validate_frequency(region: str, frequency_mhz: float, bandwidth_khz: float) -> None:
    """Require the whole service channel inside the new region's band."""
    low, high, _, _ = ADDITIONAL_REGIONS[region]
    if bandwidth_khz not in (125, 250, 500):
        raise ValueError("Gateway bandwidth must be 125, 250 or 500 kHz")
    half = bandwidth_khz / 2000
    if not math.isfinite(frequency_mhz) or not low + half <= frequency_mhz <= high - half:
        raise ValueError(f"Frequency and bandwidth must fit within {region} ({low}-{high} MHz)")


# Configured-power ceilings from the same pinned Meshtastic definitions.
# Actual EIRP still depends on board calibration, antenna gain and local rules.
POWER_CEILINGS_DBM = {"MY_919": 27, "JP": 13, "TW": 27, "TH": 27}


def validate_tx_power(region: str, power_dbm: float) -> None:
    ceiling = POWER_CEILINGS_DBM.get(region)
    if ceiling is not None and (not math.isfinite(power_dbm) or not 0 <= power_dbm <= ceiling):
        raise ValueError(f"{region} configured TX power must be 0-{ceiling} dBm; check antenna and local limits")
