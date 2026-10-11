"""Job and step definitions for the survey controller, with validation against what the SX1302 has been measured to do."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

BANDWIDTHS_KHZ = (125, 250, 500)
SF_MIN, SF_MAX = 5, 12
MAX_STEPS = 64
MAX_SYNC_WORDS = 8

KIND_SURVEY = "survey"
KIND_PARK = "park"
KIND_DISCOVER = "discover"
KINDS = (KIND_SURVEY, KIND_PARK, KIND_DISCOVER)

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_CANCELLED = "cancelled"
STATUS_FAILED = "failed"
FINAL_STATUSES = (STATUS_DONE, STATUS_CANCELLED, STATUS_FAILED)

# Measured on the RAK2287 (SURVEY_PLAN E1-E4): a retune costs about this much dead time, the sync word is global,
# multi-SF demodulators only lock to preambles of 13 symbols or fewer, and a single-SF channel reaches (1600 - bw) / 2 kHz either side.
RETUNE_DEAD_S = 2.9
MULTI_SF_MAX_PREAMBLE = 13
CHANNEL_OFFSETS_KHZ = (-700, -500, -300, -100, 100, 300, 500, 700)


class ValidationError(ValueError):
    pass


def single_sf_reach_khz(bw_khz: int) -> float:
    return (1600 - bw_khz) / 2


@dataclass
class Step:
    """One retune plus a listening window. ``multi_sf`` also enables the eight 125 kHz all-SF channels around ``freq_mhz``."""

    freq_mhz: float
    bw_khz: int = 250
    sf: int = 9
    multi_sf: bool = False
    sync_words: list = field(default_factory=lambda: [0x2B])
    dwell_s: float = 30.0
    label: str = ""

    def validate(self, band_mhz: tuple, max_dwell_s: float) -> "Step":
        lo, hi = band_mhz
        if not isinstance(self.freq_mhz, (int, float)) or not lo <= self.freq_mhz <= hi:
            raise ValidationError("freq_mhz must be within %.3f-%.3f MHz" % (lo, hi))
        if self.bw_khz not in BANDWIDTHS_KHZ:
            raise ValidationError("bw_khz must be one of %s" % (BANDWIDTHS_KHZ,))
        if not isinstance(self.sf, int) or not SF_MIN <= self.sf <= SF_MAX:
            raise ValidationError("sf must be %d-%d" % (SF_MIN, SF_MAX))
        if not self.sync_words or len(self.sync_words) > MAX_SYNC_WORDS:
            raise ValidationError("sync_words needs 1-%d entries" % MAX_SYNC_WORDS)
        self.sync_words = [parse_sync_word(w) for w in self.sync_words]
        if not 0.05 <= float(self.dwell_s) <= max_dwell_s:
            raise ValidationError("dwell_s must be between 0.05 and %g" % max_dwell_s)
        self.dwell_s = float(self.dwell_s)
        if self.multi_sf:
            half_ch_mhz = 0.0625
            if self.freq_mhz - 0.7 - half_ch_mhz < lo or self.freq_mhz + 0.7 + half_ch_mhz > hi:
                raise ValidationError("multi_sf channels span freq_mhz +-0.7 MHz, which leaves the band")
        return self

    @property
    def plan_key(self) -> tuple:
        return (round(self.freq_mhz, 6), self.bw_khz, self.sf, bool(self.multi_sf))

    def to_dict(self) -> dict:
        return {"freq_mhz": self.freq_mhz, "bw_khz": self.bw_khz, "sf": self.sf, "multi_sf": self.multi_sf,
                "sync_words": ["%02X" % w for w in self.sync_words], "dwell_s": self.dwell_s, "label": self.label}


def parse_sync_word(value: Any) -> int:
    """Accept 43, "0x2B", "2B" or "0x2b"; return 0-255."""
    if isinstance(value, bool):
        raise ValidationError("sync word must be a number or hex string")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        try:
            number = int(value, 16)
        except ValueError:
            raise ValidationError("sync word %r is not hex" % value) from None
    else:
        raise ValidationError("sync word must be a number or hex string")
    if not 0 <= number <= 255:
        raise ValidationError("sync word must be 0-255")
    return number


def step_from_dict(raw: dict) -> Step:
    if not isinstance(raw, dict):
        raise ValidationError("a step must be an object")
    unknown = set(raw) - {"freq_mhz", "bw_khz", "sf", "multi_sf", "sync_words", "dwell_s", "label"}
    if unknown:
        raise ValidationError("unknown step fields: %s" % ", ".join(sorted(unknown)))
    if "freq_mhz" not in raw:
        raise ValidationError("freq_mhz is required")
    return Step(**raw)


@dataclass
class Job:
    kind: str
    steps: list = field(default_factory=list)
    repeat: int = 1
    params: dict = field(default_factory=dict)         # discover: freq_mhz, hints, budgets
    store_payload: bool = False
    name: str = ""
    requested_by: str = ""
    max_total_s: Optional[float] = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    status: str = STATUS_QUEUED
    created: float = field(default_factory=time.time)
    started: Optional[float] = None
    ended: Optional[float] = None
    error: Optional[str] = None
    progress: dict = field(default_factory=dict)
    result: Optional[dict] = None
    frames: int = 0

    def estimated_s(self) -> float:
        if self.kind == KIND_DISCOVER:
            return float(self.params.get("budget_s", 0))
        return self.repeat * sum(s.dwell_s + RETUNE_DEAD_S for s in self.steps)

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "name": self.name, "status": self.status, "created": self.created,
                "started": self.started, "ended": self.ended, "error": self.error, "repeat": self.repeat,
                "steps": [s.to_dict() for s in self.steps], "params": self.params, "store_payload": self.store_payload,
                "max_total_s": self.max_total_s, "requested_by": self.requested_by, "estimated_s": round(self.estimated_s(), 1), "progress": self.progress,
                "frames": self.frames, "result": self.result}
