"""Report jobs: state, storage and execution."""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Protocol

from opentelemetry.trace import Status, StatusCode

from .cache import CachedReport, ReportCache
from .observability import event, tracer
from .runner import AgentRunner

log = logging.getLogger("jobs")


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Job:
    id: str
    query: str
    adversarial: bool
    status: JobStatus = JobStatus.QUEUED
    created_at: datetime = field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    report_markdown: str | None = None
    evidence: list[dict] = field(default_factory=list)
    cache_key: str | None = None
    cached: bool = False  # served from the report cache, no agent run


class JobStore(Protocol):
    def add(self, job: Job) -> None: ...
    def get(self, job_id: str) -> Job | None: ...


class InMemoryJobStore:
    """Jobs live in this process only: lost on restart and not shared between instances.

    Fine for a single Cloud Run instance; a shared store (e.g. Firestore) is needed
    before scaling out.
    """

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}

    def add(self, job: Job) -> None:
        self._jobs[job.id] = job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)


class JobManager:
    def __init__(self, store: JobStore, runner: AgentRunner, max_concurrent: int, timeout_s: float,
                 cache: ReportCache | None = None):
        self.store = store
        self.runner = runner
        self.timeout_s = timeout_s
        self.cache = cache
        self._slots = asyncio.Semaphore(max_concurrent)
        self._tasks: set[asyncio.Task] = set()  # keep references so tasks are not garbage-collected
        self._inflight: dict[str, Job] = {}     # cache key -> job not finished yet

    def inflight(self, cache_key: str) -> Job | None:
        """A queued or running job for the same question, if any (this instance only)."""
        return self._inflight.get(cache_key)

    def submit(self, query: str, adversarial: bool, cache_key: str | None = None) -> Job:
        job = Job(id=uuid.uuid4().hex, query=query, adversarial=adversarial, cache_key=cache_key)
        self.store.add(job)
        if cache_key is not None:
            self._inflight[cache_key] = job
        task = asyncio.create_task(self._execute(job))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    def add_cached(self, query: str, adversarial: bool, cache_key: str, report: CachedReport) -> Job:
        """A job that is already finished, filled from the report cache."""
        now = _now()
        job = Job(id=uuid.uuid4().hex, query=query, adversarial=adversarial, status=JobStatus.SUCCEEDED,
                  created_at=now, started_at=now, finished_at=now, report_markdown=report.report_markdown,
                  evidence=report.evidence, cache_key=cache_key, cached=True)
        self.store.add(job)
        return job

    async def _execute(self, job: Job) -> None:
        with tracer.start_as_current_span(
                "report.job", attributes={"job.id": job.id, "job.adversarial": job.adversarial}) as span:
            with tracer.start_as_current_span("report.queue_wait"):
                await self._slots.acquire()  # queued until a slot is free
            outcome, error_type = "succeeded", None
            try:
                job.status, job.started_at = JobStatus.RUNNING, _now()
                log.info("job %s started", job.id)
                try:
                    # On timeout the job is marked failed, but the worker thread cannot be
                    # killed; it ends when the agent hits its own global timeout.
                    with tracer.start_as_current_span("agent.run"):
                        result = await asyncio.wait_for(self.runner.run(job.query, job.adversarial), self.timeout_s)
                except TimeoutError:
                    outcome, error_type = "timeout", "TimeoutError"
                    job.status, job.error = JobStatus.FAILED, f"timed out after {self.timeout_s:.0f} s"
                except Exception as exc:  # noqa: BLE001 - any agent failure fails the job, not the service
                    log.exception("job %s failed", job.id)
                    outcome, error_type = "failed", type(exc).__name__
                    job.status, job.error = JobStatus.FAILED, f"agent error ({error_type})"
                else:
                    job.status = JobStatus.SUCCEEDED
                    job.report_markdown, job.evidence = result.report_markdown, result.evidence
                    if self.cache is not None and job.cache_key is not None:  # failures are not cached
                        with tracer.start_as_current_span("cache.store"):
                            await self.cache.put(job.cache_key, CachedReport(result.report_markdown, result.evidence))
            finally:
                self._slots.release()
                job.finished_at = _now()
                if job.cache_key is not None and self._inflight.get(job.cache_key) is job:
                    del self._inflight[job.cache_key]
                span.set_attribute("job.outcome", outcome)
                if outcome != "succeeded":
                    span.set_status(Status(StatusCode.ERROR, error_type))
                started = job.started_at or job.finished_at
                event("job_finished", level=logging.INFO if outcome == "succeeded" else logging.ERROR,
                      job_id=job.id, outcome=outcome, error_type=error_type, adversarial=job.adversarial,
                      queue_wait_s=round((started - job.created_at).total_seconds(), 3),
                      run_s=round((job.finished_at - started).total_seconds(), 3),
                      total_s=round((job.finished_at - job.created_at).total_seconds(), 3),
                      evidence_count=len(job.evidence))
