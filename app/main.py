"""HTTP API: submit a research question, poll for the cited report.

Run with:  uvicorn app.main:create_app --factory --port 8080
"""
from __future__ import annotations

import logging
from datetime import datetime

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from .jobs import InMemoryJobStore, Job, JobManager, JobStatus
from .runner import AgentRunner, FinanceAgentRunner
from .settings import Settings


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

    @classmethod
    def of(cls, job: Job) -> "JobView":
        return cls(
            id=job.id, status=job.status, query=job.query, created_at=job.created_at,
            started_at=job.started_at, finished_at=job.finished_at, error=job.error,
            report_markdown=job.report_markdown, evidence_count=len(job.evidence),
        )


def create_app(runner: AgentRunner | None = None, settings: Settings | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = settings or Settings.from_env()
    runner = runner or FinanceAgentRunner(settings.agent_dir, settings.agent_config)
    manager = JobManager(InMemoryJobStore(), runner, settings.max_concurrent_jobs, settings.job_timeout_s)

    app = FastAPI(title="Research Agent Service", version="0.1.0")
    app.state.manager = manager

    def get_job(request: Request, job_id: str) -> Job:
        job = request.app.state.manager.store.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    @app.post("/reports", status_code=202, response_model=JobView)
    async def create_report(body: ReportRequest, request: Request) -> JobView:
        job = request.app.state.manager.submit(body.query.strip(), body.adversarial)
        return JobView.of(job)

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
