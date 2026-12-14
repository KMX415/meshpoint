"""Bounded receive-only plans. No TX configuration or channel keys live here."""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)
from src.hal.concentrator_config import ChannelConfig, ConcentratorChannelPlan
from src.radio.additional_regions import ADDITIONAL_REGIONS

# Meshtastic STD/EU868 slot edges, deliberately separate from legacy main defaults.
BANDS = {
    "US": (902000000, 928000000),
    "EU_868": (869400000, 869650000),
    "ANZ": (915000000, 928000000),
    "IN": (865000000, 867000000),
    "KR": (920000000, 923000000),
    "SG_923": (917000000, 925000000),
    **{
        region: (round(low * 1_000_000), round(high * 1_000_000))
        for region, (low, high, _, _) in ADDITIONAL_REGIONS.items()
    },
}


class Tuning(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["slot", "frequency"]
    slot: StrictInt | None = None
    frequency_hz: StrictInt | None = None

    @model_validator(mode="after")
    def exclusive(self):
        if self.kind == "slot":
            if self.slot is None or self.slot < 1 or self.frequency_hz is not None:
                raise ValueError("Specify one positive slot, without frequency_hz")
        elif self.frequency_hz is None or self.slot is not None:
            raise ValueError("Specify frequency_hz, without a slot")
        return self


class ReceiveNetwork(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,40}$")
    label: str = Field(default="", max_length=80)
    enabled: StrictBool = True
    preset: Literal["LONG_MODERATE", "LONG_SLOW", "CUSTOM_125"]
    tuning: Tuning


class AdditionalReceive(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictInt = 1
    mode: Literal["legacy", "explicit"] = "legacy"
    networks: list[ReceiveNetwork] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def valid_version(self):
        if self.version != 1:
            raise ValueError("Unsupported additional receive version")
        if self.mode == "legacy" and self.networks:
            raise ValueError("Legacy mode cannot include explicit listeners")
        if len({n.id for n in self.networks}) != len(self.networks):
            raise ValueError("Listener IDs must be unique")
        return self


def build_receive_plan(radio, settings):
    cfg = AdditionalReceive.model_validate(settings or {})
    plan = ConcentratorChannelPlan.from_radio_config(
        radio.region, radio.frequency_mhz, radio.spreading_factor, radio.bandwidth_khz
    )
    if cfg.mode == "legacy":
        return plan, [
            {
                "id": f"legacy-{i}",
                "frequency_hz": c.frequency_hz,
                "if_chain": i,
                "rf_chain": c.rf_chain
                if c.rf_chain is not None
                else (0 if c.frequency_hz <= plan.radio_0_freq_hz + 500000 else 1),
            }
            for i, c in enumerate(plan.multi_sf_channels)
            if c.enabled
        ]
    if radio.region not in BANDS or radio.sync_word != 0x2B:
        raise ValueError(
            "Additional listeners require a supported Meshtastic region and sync word"
        )
    lo, hi = BANDS[radio.region]
    main = plan.single_sf_channel
    if main is None or not main.enabled:
        raise ValueError("An enabled main service channel is required")
    # Preserve RF0, service modem and all TX settings. RF1 stays receive-only.
    plan.multi_sf_channels = []
    rows = []
    seen = set()
    for net in cfg.networks:
        if net.tuning.kind == "slot":
            freq = lo + 62500 + (net.tuning.slot - 1) * 125000
        else:
            freq = net.tuning.frequency_hz
        if freq - 62500 < lo or freq + 62500 > hi:
            raise ValueError(
                f"{net.id}: full 125 kHz channel must fit the regional band"
            )
        if not net.enabled:
            continue
        if freq in seen:
            raise ValueError("Enabled listener frequencies must be unique")
        if main.bandwidth_khz == 125 and freq == main.frequency_hz:
            raise ValueError(
                "The main 125 kHz frequency already has a service listener"
            )
        seen.add(freq)
        chain = 0 if abs(freq - plan.radio_0_freq_hz) <= 737500 else 1
        rows.append(
            {
                "id": net.id,
                "label": net.label,
                "frequency_hz": freq,
                "preset": net.preset,
                "if_chain": len(rows),
                "rf_chain": chain,
            }
        )
    remote = [r["frequency_hz"] for r in rows if r["rf_chain"] == 1]
    if remote:
        low = max(f - 737500 for f in remote)
        high = min(f + 737500 for f in remote)
        if low > high:
            raise ValueError(
                "Listeners cannot fit RF1 while preserving the main RF0 channel"
            )
        # Integer-Hz midpoint maximizes margin and is deterministic.
        plan.radio_1_freq_hz = (low + high) // 2
    plan.multi_sf_channels = [
        ChannelConfig(r["frequency_hz"], rf_chain=r["rf_chain"]) for r in rows
    ]
    plan.validate_rf_mapping()
    return plan, rows


def preview_receive(radio, settings):
    cfg = AdditionalReceive.model_validate(settings or {})
    plan, rows = build_receive_plan(radio, cfg.model_dump())
    encoded = json.dumps(
        {"plan": plan.to_hal_config(), "configuration": cfg.model_dump()},
        sort_keys=True,
    ).encode()
    return {
        "configuration": cfg.model_dump(),
        "revision": sha256(encoded).hexdigest()[:16],
        "listeners": rows,
        "radio_0_freq_hz": plan.radio_0_freq_hz,
        "radio_1_freq_hz": plan.radio_1_freq_hz,
        "main": deepcopy(plan.to_hal_config().get("single_sf")),
        "receive_only": True,
    }
