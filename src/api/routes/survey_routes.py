"""Survey controller API: modes, jobs, frames, catalog and autonomous discovery.

All routes sit behind the dashboard's authentication (reads need a session, anything that changes state needs an admin).
They answer 404 while ``survey.enabled`` is false.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.api.auth.dependencies import require_session
from src.hal.sx1302_preamble import MESHTASTIC_PREAMBLE
from src.survey import discovery
from src.survey.models import (
    BANDWIDTHS_KHZ,
    CHANNEL_OFFSETS_KHZ,
    KIND_DISCOVER,
    KIND_PARK,
    KIND_SURVEY,
    MAX_STEPS,
    RETUNE_DEAD_S,
    SF_MAX,
    SF_MIN,
    Job,
    ValidationError,
    single_sf_reach_khz,
    step_from_dict,
)
from src.survey.plans import band_mhz, validate_step

router = APIRouter(prefix="/api/survey", tags=["survey"])

_controller = None
_config = None
_region = "US"


def init_routes(controller, survey_config, region: str) -> None:
    global _controller, _config, _region
    _controller, _config, _region = controller, survey_config, region


def _ctl():
    if _controller is None:
        raise HTTPException(status_code=404, detail="survey is disabled (set survey.enabled: true in local.yaml)")
    return _controller


class StepModel(BaseModel):
    freq_mhz: float
    bw_khz: int = 250
    sf: int = 9
    multi_sf: bool = False
    sync_words: list[Any] = Field(default_factory=lambda: ["2B"])
    dwell_s: float = 30.0
    label: str = ""


class JobRequest(BaseModel):
    kind: str = KIND_SURVEY                     # survey (list of steps, repeated) or park (exactly one step)
    name: str = ""
    steps: list[StepModel]
    repeat: int = Field(default=1, ge=1, le=10000)
    store_payload: bool = False                 # honoured only when survey.allow_payload is true
    max_total_s: Optional[float] = Field(default=None, gt=0)


class Hints(BaseModel):
    bw_khz: Optional[list[int]] = None
    sf: Optional[list[int]] = None
    sync_words: Optional[list[Any]] = None


class DiscoverRequest(BaseModel):
    freq_mhz: float
    hints: Optional[Hints] = None               # for example from the SDR scout: bandwidth and SF candidates
    probe_s: Optional[float] = Field(default=None, gt=0)      # per sync word in the wide multi-SF stage
    single_s: Optional[float] = Field(default=None, gt=0)     # per (bandwidth, SF) in the grid stage
    confirm_s: Optional[float] = Field(default=None, gt=0)
    budget_s: Optional[float] = Field(default=None, gt=0)
    min_ok: Optional[int] = Field(default=None, ge=1, le=20)
    store_payload: bool = False
    name: str = ""


def _user(claims) -> str:
    return getattr(claims, "subject", "") or ""


def _steps(model_steps: list, max_dwell_s: float) -> list:
    if not 1 <= len(model_steps) <= MAX_STEPS:
        raise HTTPException(status_code=422, detail="between 1 and %d steps are required" % MAX_STEPS)
    steps = []
    for i, m in enumerate(model_steps):
        try:
            steps.append(validate_step(step_from_dict(m.model_dump()), _region, max_dwell_s))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="step %d: %s" % (i, exc)) from None
    return steps


def _submit(ctl, job: Job) -> dict:
    try:
        return ctl.submit(job).to_dict()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@router.get("/status")
async def status():
    if _controller is None:
        return {"enabled": False, "mode": "normal"}
    return _ctl().status()


@router.get("/capabilities")
async def capabilities():
    lo, hi = band_mhz(_region)
    return {
        "region": _region, "band_mhz": [lo, hi], "bandwidths_khz": list(BANDWIDTHS_KHZ), "sf_range": [SF_MIN, SF_MAX],
        "retune_dead_s": RETUNE_DEAD_S, "sync_word_switch_ms": 1, "sync_word_scope": "global (all channels, E3): one word at a time",
        "common_sync_words": {"meshtastic": "2B", "lorawan_public": "34", "private": "12"},
        "multi_sf": {"channels": 8, "bw_khz": 125, "offsets_khz": list(CHANNEL_OFFSETS_KHZ), "sf": "all of 5-12 at once",
                     "rx_configured_preamble_symbols": MESHTASTIC_PREAMBLE},
        "single_sf": {"channels": 1, "bw_khz": list(BANDWIDTHS_KHZ), "reach_khz_either_side": {str(b): single_sf_reach_khz(b) for b in BANDWIDTHS_KHZ}},
        "frame_fields": ["status (CRC_OK/CRC_BAD/NO_CRC)", "freq_hz", "tx_freq_est_hz", "foff_hz", "bw_khz", "sf", "cr", "modem", "if_chain",
                         "rssi_channel", "rssi_signal", "snr", "snr_min", "snr_max", "count_us", "fine_timestamp_ns", "size", "head8",
                         "sha256_16", "entropy", "printable", "class", "airtime_ms_8sym_preamble", "preamble.rx_configured_symbols"],
        "not_available_from_the_concentrator": ["raw IQ", "preamble length (only the receiver setting is known)",
                                                "frames whose header the chip cannot parse"],
        "iq": {"source": "RTL-SDR scout (lora-spectrum plugin)", "available_here": False},
        "limits": {"max_job_s": _config.max_job_s if _config else None, "max_steps": MAX_STEPS,
                   "payload_storage_allowed": bool(_config.allow_payload) if _config else False},
        "discovery_defaults": discovery.DEFAULTS,
    }


@router.post("/jobs", status_code=201)
async def create_job(body: JobRequest, claims=Depends(require_session)):
    ctl = _ctl()
    if body.kind not in (KIND_SURVEY, KIND_PARK):
        raise HTTPException(status_code=422, detail="kind must be survey or park (use /discover for discovery)")
    if body.kind == KIND_PARK and len(body.steps) != 1:
        raise HTTPException(status_code=422, detail="park takes exactly one step")
    steps = _steps(body.steps, _config.max_job_s)
    job = Job(kind=body.kind, steps=steps, repeat=1 if body.kind == KIND_PARK else body.repeat, name=body.name,
              store_payload=body.store_payload, max_total_s=body.max_total_s, requested_by=_user(claims))
    if job.estimated_s() > _config.max_job_s and body.max_total_s is None:
        raise HTTPException(status_code=422, detail="estimated %.0f s exceeds max_job_s %d; shorten it or set max_total_s"
                            % (job.estimated_s(), _config.max_job_s))
    return _submit(ctl, job)


@router.post("/discover", status_code=201)
async def discover(body: DiscoverRequest, claims=Depends(require_session)):
    ctl = _ctl()
    lo, hi = band_mhz(_region)
    if not lo <= body.freq_mhz <= hi:
        raise HTTPException(status_code=422, detail="freq_mhz must be within %.3f-%.3f MHz" % (lo, hi))
    params = {"freq_mhz": body.freq_mhz, "hints": body.hints.model_dump(exclude_none=True) if body.hints else {}}
    params.update({k: getattr(body, k) for k in ("probe_s", "single_s", "confirm_s", "budget_s", "min_ok") if getattr(body, k) is not None})
    try:
        cfg = discovery.settings(params)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    params["budget_s"] = min(cfg["budget_s"], float(_config.max_job_s))
    params["estimate_s"] = round(discovery.estimate_s(cfg), 1)
    job = Job(kind=KIND_DISCOVER, params=params, name=body.name, store_payload=body.store_payload, requested_by=_user(claims))
    return _submit(ctl, job)


@router.get("/jobs")
async def list_jobs():
    return {"jobs": [j.to_dict() for j in _ctl().jobs()]}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str):
    job = _ctl().get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="no such job")
    return job.to_dict()


@router.delete("/jobs/{job_id}")
async def cancel_job(job_id: str):
    if not _ctl().cancel(job_id):
        raise HTTPException(status_code=404, detail="no such job, or it already finished")
    return {"cancelled": job_id}


@router.post("/abort")
async def abort():
    """Cancel the running job and the queue; the radio returns to normal reception."""
    return {"cancelled": _ctl().abort()}


@router.get("/frames")
async def frames(since: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=2000), job: Optional[str] = None,
                 status: Optional[str] = Query(None, pattern="^(CRC_OK|CRC_BAD|NO_CRC)$")):
    ctl = _ctl()
    rows = ctl.store.since(since, limit, job, status)
    return {"frames": rows, "last_seq": ctl.store.last_seq, "returned": len(rows)}


@router.get("/catalog")
async def catalog(job: Optional[str] = None):
    return {"entries": _ctl().store.catalog(job)}


@router.get("/stream")
async def stream(request: Request, since: int = Query(0, ge=0), job: Optional[str] = None):
    """Server-sent events: each survey frame as one ``data:`` line. Replays the ring after ``since``, then goes live."""
    ctl = _ctl()
    queue = ctl.store.subscribe()

    async def events():
        try:
            last = since
            for row in ctl.store.since(since, 2000, job):
                last = row["seq"]
                yield "data: %s\n\n" % json.dumps(row, separators=(",", ":"))
            while not await request.is_disconnected():
                try:
                    row = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if row["seq"] > last and (job is None or row["job"] == job):
                    last = row["seq"]
                    yield "data: %s\n\n" % json.dumps(row, separators=(",", ":"))
        finally:
            ctl.store.unsubscribe(queue)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
