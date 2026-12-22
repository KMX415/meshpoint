"""Survey controller: owns the concentrator while a job runs and always puts it back.

Modes: ``normal`` (service as usual), ``survey`` (a list of steps, repeated), ``park`` (one step, long), ``discover``
(autonomous parameter search, see discovery.py). Jobs queue and run one at a time. Outside ``normal`` the decode pipeline,
relay, MQTT and upstream receive nothing (frames go to the survey store) and the wrapper refuses to transmit.
A job ends on its own at ``max_total_s`` (never more than ``survey.max_job_s``), on cancel, or on error, and the
service's own plan and sync word are restored when no live job is left in the queue. Frames stay diverted and TX stays
refused until that restore succeeds, or, at shutdown, until the radio has been stopped.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from typing import Callable, Optional

from src.survey import discovery
from src.survey.frames import FrameStore, make_record
from src.survey.models import (
    FINAL_STATUSES,
    KIND_DISCOVER,
    RETUNE_DEAD_S,
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    Job,
    Step,
)
from src.survey.plans import build_plan

logger = logging.getLogger(__name__)

MAX_KEPT_JOBS = 100
RESTORE_ATTEMPTS = 3
RESTORE_RETRY_S = 5.0
DEGRADED_RETRY_S = 30.0
MODE_RESTORING = "restoring"


class SurveyController:
    def __init__(self, source, config, region: str, store: FrameStore,
                 audit: Optional[Callable[[str, dict], None]] = None):
        self._source = source
        self._cfg = config
        self._region = region
        self.store = store
        self._audit = audit or (lambda action, params: None)
        self._queue: asyncio.Queue = asyncio.Queue()
        self._jobs: OrderedDict = OrderedDict()
        self._worker: Optional[asyncio.Task] = None
        self._job_task: Optional[asyncio.Task] = None
        self._current: Optional[Job] = None
        self._engaged = False
        self._stopping = False
        self._plan_key: Optional[tuple] = None
        self._sync: Optional[int] = None
        self._ctx: dict = {}
        self._collect: Optional[list] = None
        self._store_payload = False
        self._consecutive_failures = 0
        self.last_error: Optional[str] = None
        self.degraded = False

    # -- lifecycle -----------------------------------------------------------------

    async def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="survey-controller")

    async def stop(self) -> None:
        """Service shutdown: cancel everything, then stop a radio still on a survey plan before letting go of it.

        Isolation is left in place on purpose: broadcasters and the pipeline stop later, and must not
        transmit on, or decode from, a survey plan in the meantime.
        """
        self._stopping = True
        self.abort()
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        if self._engaged:
            try:
                await self._source.stop()
            except Exception:    # noqa: BLE001 - shutdown goes on; the isolation stays
                logger.exception("stopping the concentrator after a survey failed")
        self.store.close()

    # -- job control ------------------------------------------------------------------

    @property
    def mode(self) -> str:
        if self._current and self._current.status == STATUS_RUNNING:
            return self._current.kind
        return MODE_RESTORING if self._engaged else "normal"

    def submit(self, job: Job) -> Job:
        if self._stopping:
            raise RuntimeError("the service is shutting down")
        job.status = STATUS_QUEUED
        self._jobs[job.id] = job
        while len(self._jobs) > MAX_KEPT_JOBS:
            oldest = next(iter(self._jobs))
            if self._jobs[oldest].status not in FINAL_STATUSES:
                break
            self._jobs.pop(oldest)
        self._queue.put_nowait(job)
        self._audit("survey_job_submit", {"job": job.id, "kind": job.kind, "by": job.requested_by, "steps": len(job.steps),
                                          "estimated_s": round(job.estimated_s(), 1)})
        return job

    def get(self, job_id: str) -> Optional[Job]:
        return self._jobs.get(job_id)

    def jobs(self) -> list:
        return list(self._jobs.values())

    def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None or job.status in FINAL_STATUSES:
            return False
        if job.status == STATUS_QUEUED:
            job.status, job.ended = STATUS_CANCELLED, time.time()
        elif self._job_task is not None and self._current is job:
            self._job_task.cancel()
        self._audit("survey_job_cancel", {"job": job_id})
        return True

    def abort(self) -> int:
        """Cancel the running job and every queued one. Returns how many were cancelled."""
        n = 0
        for job in list(self._jobs.values()):
            if job.status not in FINAL_STATUSES and self.cancel(job.id):
                n += 1
        return n

    def status(self) -> dict:
        job = self._current if self._current and self._current.status == STATUS_RUNNING else None
        return {"mode": self.mode, "enabled": True, "degraded": self.degraded, "last_error": self.last_error,
                "job": job.to_dict() if job else None, "queued": sum(1 for j in self._jobs.values() if j.status == STATUS_QUEUED),
                "radio": {"plan_key": list(self._plan_key) if self._plan_key else None,
                          "sync_word": "%02X" % self._sync if self._sync is not None else None,
                          "tx_blocked": bool(getattr(self._source.wrapper, "tx_blocked", False))},
                "frames_total": self.store.last_seq, "retune_dead_s": RETUNE_DEAD_S, "max_job_s": self._cfg.max_job_s,
                "payload_storage_allowed": self._cfg.allow_payload}

    # -- worker -----------------------------------------------------------------------

    def _has_queued(self) -> bool:
        """Live jobs only: cancelled ones stay in the asyncio queue until the worker skips them."""
        return any(j.status == STATUS_QUEUED for j in self._jobs.values())

    async def _run(self) -> None:
        while True:
            job = await self._queue.get()
            if job.status == STATUS_QUEUED:
                try:
                    await self._execute(job)
                except Exception:    # noqa: BLE001 - the worker must survive anything a job does
                    logger.exception("survey job %s crashed", job.id)
            if not self._has_queued():
                while not await self._return_to_normal():    # never leave the unit deaf: keep trying
                    await asyncio.sleep(DEGRADED_RETRY_S)

    async def _execute(self, job: Job) -> None:
        self._current = job
        job.status, job.started = STATUS_RUNNING, time.time()
        self._store_payload = bool(job.store_payload and self._cfg.allow_payload)
        limit = min(job.max_total_s or self._cfg.max_job_s, self._cfg.max_job_s)
        self._audit("survey_job_start", {"job": job.id, "kind": job.kind, "limit_s": limit})
        task = self._job_task = asyncio.ensure_future(self._drive(job))
        try:
            await asyncio.wait({task}, timeout=limit)
            if not task.done():
                task.cancel()
                await asyncio.wait({task})
                job.status, job.error = STATUS_FAILED, "time limit of %g s reached" % limit
            elif task.cancelled():
                job.status = STATUS_CANCELLED
            elif task.exception() is not None:
                job.status, job.error = STATUS_FAILED, "%s: %s" % (type(task.exception()).__name__, task.exception())
                self.last_error = job.error
            else:
                job.status = STATUS_DONE
        except asyncio.CancelledError:    # shutdown: asyncio.wait() does not cancel or await the job itself
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            job.status = STATUS_CANCELLED
            raise
        finally:
            job.ended = time.time()
            self._collect = None
            self._job_task = None
            self._audit("survey_job_end", {"job": job.id, "status": job.status, "frames": job.frames, "error": job.error})

    async def _drive(self, job: Job) -> None:
        if not self._engaged:
            self._engaged = True    # set first: a job cancelled or failing half way in must still be restored
            await self._source.engage_survey(self._on_frames)
        if job.kind == KIND_DISCOVER:
            job.result = await discovery.run(self, job)
            return
        for rep in range(job.repeat):
            for index, step in enumerate(job.steps):
                job.progress = {"repeat": rep + 1, "of_repeats": job.repeat, "step": index, "of_steps": len(job.steps)}
                await self.listen(job, index, step)

    async def listen(self, job: Job, index: int, step: Step) -> list:
        """Retune if the plan changed, then listen for ``step.dwell_s`` rotating the sync words. Returns the frame records."""
        self._ctx = {"job": job.id, "step": index, "label": step.label, "sync": None, "switched_at": 0.0}
        if step.plan_key != self._plan_key:
            self._plan_key = None    # until the retune succeeds; a cancelled one leaves the radio stopped
            try:
                await self._source.apply_plan(build_plan(step, self._region), step.sync_words[0])
                self._plan_key, self._sync = step.plan_key, step.sync_words[0]
                self._consecutive_failures = 0
            except Exception as exc:    # noqa: BLE001 - a refused plan is a result, not a crash
                self._consecutive_failures += 1
                job.progress["last_error"] = "%s: %s" % (type(exc).__name__, exc)
                logger.warning("survey retune failed: %s", exc)
                if self._consecutive_failures >= 3:
                    raise RuntimeError("three retunes in a row failed, last: %s" % exc) from exc
                return []
        collected: list = []
        self._collect = collected
        per_word = step.dwell_s / len(step.sync_words)
        for word in step.sync_words:
            if word != self._sync:
                self._source.set_syncword_runtime(word)
                self._sync = word
                self._ctx["switched_at"] = time.time()
            self._ctx["sync"] = word
            await asyncio.sleep(per_word)
        self._collect = None
        return collected

    def _on_frames(self, frames: list) -> None:
        job = self._current
        for frame in frames:
            record = make_record(frame, self._ctx, self._store_payload)
            self.store.add(record)
            if job is not None:
                job.frames += 1
            if self._collect is not None:
                self._collect.append(record)

    async def _return_to_normal(self) -> bool:
        """Restore the pre-survey reception. False if the radio is still isolated and needs another try."""
        if not self._engaged:
            return True
        self._plan_key = self._sync = None
        self._consecutive_failures = 0
        restored = False
        for attempt in range(1, RESTORE_ATTEMPTS + 1):
            try:
                await self._source.restore_normal()
                restored = True
                break
            except Exception as exc:    # noqa: BLE001
                self.last_error = "restoring normal reception failed (attempt %d): %s" % (attempt, exc)
                self.degraded = True
                logger.error(self.last_error)
                if attempt < RESTORE_ATTEMPTS:
                    await asyncio.sleep(RESTORE_RETRY_S)
        released = restored
        if restored:
            self.degraded = False
        elif self._source.can_restore_reduced:
            try:
                await self._source.restore_reduced()
                released = True
                self.last_error = "the full receive plan did not restart after a survey; running main channel only"
                logger.error(self.last_error)
            except Exception as exc:    # noqa: BLE001
                self.last_error = "restoring main-only reception failed: %s" % exc
                logger.error(self.last_error)
        if released:
            self._engaged = False
            self._current = None
        self._audit("survey_normal_restored" if restored else "survey_restore_failed",
                    {"degraded": self.degraded, "reduced": released and not restored})
        return released
