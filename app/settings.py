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

    @classmethod
    def from_env(cls) -> "Settings":
        agent_dir = os.environ.get("AGENT_DIR", "/opt/agent")
        return cls(
            agent_dir=agent_dir,
            agent_config=os.environ.get("AGENT_CONFIG", os.path.join(agent_dir, "configs", "finance.yaml")),
            # The agent keeps per-run state in shared class-level objects (evidence ledger,
            # web-search session), so one run at a time is the safe default.
            max_concurrent_jobs=int(os.environ.get("MAX_CONCURRENT_JOBS", "1")),
            # Longer than the agent's own global timeout (900 s in configs/finance.yaml),
            # so the agent normally stops itself first.
            job_timeout_s=float(os.environ.get("JOB_TIMEOUT_S", "1200")),
        )
