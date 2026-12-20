"""HTTP API: submit a research question, poll for the cited report.

Run with:  uvicorn app.main:create_app --factory --port 8080
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .cache import InMemoryReportCache, RedisReportCache, ReportCache, cache_key
from .identity import caller_id
from .jobs import InMemoryJobStore, Job, JobManager, JobStatus
from .limits import (DailyQuota, InMemoryDailyQuota, InMemoryTokenBucket, RateLimiter, RedisDailyQuota,
                     RedisTokenBucket, retry_after_header)
from .runner import AgentRunner, FinanceAgentRunner
from .settings import Settings

log = logging.getLogger("api")


class ReportRequest(BaseModel):
    query: str = Field(min_length=10, max_length=500, description="Research question about SEC filings")
    adversarial: bool = Field(False, description="Run the Red/Blue review loop (slower, costs more)")


class JobView(BaseModel):
    id: str
    status: JobStatus
    query: str
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    report_markdown: str | None = None
    evidence_count: int = 0
    cached: bool = False

    @classmethod
    def of(cls, job: Job) -> "JobView":
        return cls(
            id=job.id, status=job.status, query=job.query, created_at=job.created_at,
            started_at=job.started_at, finished_at=job.finished_at, error=job.error,
            report_markdown=job.report_markdown, evidence_count=len(job.evidence), cached=job.cached,
        )


def _backends(settings: Settings):
    """Redis when REDIS_URL is set (shared by all instances), else in-memory (one process)."""
    per_second = settings.rate_per_hour / 3600
    if settings.redis_url:
        import redis.asyncio as aioredis

        r = aioredis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2)
        return (r, RedisReportCache(r, settings.cache_ttl_s),
                RedisTokenBucket(r, settings.rate_burst, per_second),
                RedisDailyQuota(r, settings.daily_report_limit))
    return (None, InMemoryReportCache(settings.cache_ttl_s),
            InMemoryTokenBucket(settings.rate_burst, per_second),
            InMemoryDailyQuota(settings.daily_report_limit))


def create_app(runner: AgentRunner | None = None, settings: Settings | None = None,
               cache: ReportCache | None = None, limiter: RateLimiter | None = None,
               quota: DailyQuota | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = settings or Settings.from_env()
    runner = runner or FinanceAgentRunner(settings.agent_dir, settings.agent_config)
    redis_client, default_cache, default_limiter, default_quota = _backends(settings)
    cache, limiter, quota = cache or default_cache, limiter or default_limiter, quota or default_quota
    manager = JobManager(InMemoryJobStore(), runner, settings.max_concurrent_jobs, settings.job_timeout_s, cache)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if redis_client is not None:
            await redis_client.aclose()

    app = FastAPI(title="Research Agent Service", version="0.2.0", lifespan=lifespan)
    app.state.manager = manager

    def get_job(request: Request, job_id: str) -> Job:
        job = request.app.state.manager.store.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    def too_many(detail: str, retry_after_s: float) -> JSONResponse:
        return JSONResponse(status_code=429, content={"detail": detail},
                            headers={"Retry-After": retry_after_header(retry_after_s)})

    @app.post("/reports", status_code=202, response_model=JobView)
    async def create_report(body: ReportRequest, request: Request):
        query = body.query.strip()
        key = cache_key(query, body.adversarial, settings.agent_version)

        # 1. Same question answered recently: return the stored report (no agent run, no limit used).
        hit = await cache.get(key)
        if hit is not None:
            log.info("cache hit")
            return JSONResponse(status_code=200, content=JobView.of(
                manager.add_cached(query, body.adversarial, key, hit)).model_dump(mode="json"))

        # 2. Same question already being answered: return that job instead of starting another.
        running = manager.inflight(key)
        if running is not None:
            return JobView.of(running)

        # 3. Only requests that will run the agent count against the limits.
        caller = caller_id(request)
        decision = await limiter.acquire(caller)
        if not decision.allowed:
            log.info("rate limited caller=%s retry_after=%.0fs", caller, decision.retry_after_s)
            return too_many("rate limit exceeded, retry later", decision.retry_after_s)
        if not await quota.take():
            log.warning("daily report limit reached")
            return too_many("daily report limit reached", 3600)

        return JobView.of(manager.submit(query, body.adversarial, key))

    @app.get("/reports/{job_id}", response_model=JobView)
    async def get_report(job_id: str, request: Request) -> JobView:
        return JobView.of(get_job(request, job_id))

    @app.get("/reports/{job_id}/evidence")
    async def get_evidence(job_id: str, request: Request) -> dict:
        job = get_job(request, job_id)
        if job.status is not JobStatus.SUCCEEDED:
            raise HTTPException(status_code=409, detail=f"job is {job.status.value}")
        return {"id": job.id, "evidence": job.evidence}

    # Not /healthz: Cloud Run reserves paths ending in "z", so they never reach the container.
    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    return app
