"""Build concentrator channel plans from survey steps."""

from __future__ import annotations

from src.hal.concentrator_config import (
    ChannelConfig,
    ConcentratorChannelPlan,
    _REGION_BAND_LIMITS_HZ,
)
from src.survey.models import Step, ValidationError

_FALLBACK_BAND_HZ = (902_000_000, 928_000_000)


def band_mhz(region: str) -> tuple:
    lo, hi = _REGION_BAND_LIMITS_HZ.get(region, _FALLBACK_BAND_HZ)
    return lo / 1e6, hi / 1e6


def build_plan(step: Step, region: str) -> ConcentratorChannelPlan:
    """Radio 0 centred on the step frequency with the single-SF channel there; optionally the eight multi-SF channels around it.

    This is the layout E3-E6 measured. Radio 1 sits 800 kHz above radio 0 (it carries the top multi-SF channel); with the
    multi-SF channels off it is parked on radio 0's frequency so it cannot ask the radio for a frequency past the band edge
    (unverified fix for the lgw_start() failure seen at 927.5 MHz in E6).
    """
    centre = int(round(step.freq_mhz * 1_000_000))
    plan = ConcentratorChannelPlan(radio_0_freq_hz=centre, radio_1_freq_hz=centre + 800_000 if step.multi_sf else centre)
    plan.single_sf_channel = ChannelConfig(frequency_hz=centre, bandwidth_khz=step.bw_khz, spreading_factor=step.sf)
    for i in range(8):
        plan.multi_sf_channels.append(ChannelConfig(frequency_hz=centre - 700_000 + i * 200_000, enabled=bool(step.multi_sf)))
    return plan


def validate_step(step: Step, region: str, max_dwell_s: float) -> Step:
    try:
        return step.validate(band_mhz(region), max_dwell_s)
    except TypeError as exc:
        raise ValidationError(str(exc)) from None
