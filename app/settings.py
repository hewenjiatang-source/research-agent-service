"""Service configuration, read from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    agent_dir: str            # checkout of finance-research-agent
    agent_config: str         # agent config file (finance scenario)
    max_concurrent_jobs: int  # agent runs allowed at the same time
    job_timeout_s: float      # a job still running after this is marked failed
    redis_url: str | None = None   # unset: in-memory cache and limits (one process only)
    agent_version: str = "dev"     # part of the cache key; a new agent starts with an empty cache
    cache_ttl_s: float = 86400     # how long a finished report is reused
    rate_burst: int = 5            # reports a caller can start back to back
    rate_per_hour: float = 10      # sustained reports per caller per hour
    daily_report_limit: int = 50   # agent runs per UTC day, all callers together
    log_format: str = "text"       # "json" on Cloud Run: one JSON object per line for Cloud Logging
    traces_exporter: str | None = None  # "gcp" (Cloud Trace), "console", or unset (no tracing)
    project_id: str | None = None  # GCP project, for trace ids in logs and the Cloud Trace exporter

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        agent_dir = e("AGENT_DIR", "/opt/agent")
        return cls(
            agent_dir=agent_dir,
            agent_config=e("AGENT_CONFIG", os.path.join(agent_dir, "configs", "finance.yaml")),
            # The agent keeps per-run state in shared class-level objects (evidence ledger,
            # web-search session), so one run at a time is the safe default.
            max_concurrent_jobs=int(e("MAX_CONCURRENT_JOBS", "1")),
            # Longer than the agent's own global timeout (900 s in configs/finance.yaml),
            # so the agent normally stops itself first.
            job_timeout_s=float(e("JOB_TIMEOUT_S", "1200")),
            redis_url=e("REDIS_URL") or None,
            agent_version=e("AGENT_REF", "dev"),
            cache_ttl_s=float(e("CACHE_TTL_S", "86400")),
            rate_burst=int(e("RATE_LIMIT_BURST", "5")),
            rate_per_hour=float(e("RATE_LIMIT_PER_HOUR", "10")),
            daily_report_limit=int(e("DAILY_REPORT_LIMIT", "50")),
            log_format=e("LOG_FORMAT", "text"),
            traces_exporter=e("OTEL_TRACES_EXPORTER") or None,
            project_id=e("GOOGLE_CLOUD_PROJECT") or None,
        )
