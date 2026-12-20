"""Runs the research agent. The API only depends on the AgentRunner protocol, so tests use a fake."""
from __future__ import annotations

import asyncio
import sys
import threading
import uuid
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class AgentResult:
    report_markdown: str
    evidence: list[dict] = field(default_factory=list)


class AgentRunner(Protocol):
    async def run(self, query: str, adversarial: bool) -> AgentResult: ...


_import_lock = threading.Lock()


class FinanceAgentRunner:
    """Runs finance-research-agent in a worker thread with its own event loop.

    The agent may make blocking calls, so it does not run on the API's event loop:
    status requests stay responsive while a report is being written. Modules are
    initialized per job because the agent's evidence ledger is per run.
    """

    def __init__(self, agent_dir: str, config_path: str):
        self.agent_dir = agent_dir
        self.config_path = config_path

    async def run(self, query: str, adversarial: bool) -> AgentResult:
        return await asyncio.to_thread(self._run_sync, query, adversarial)

    def _run_sync(self, query: str, adversarial: bool) -> AgentResult:
        with _import_lock:
            if self.agent_dir not in sys.path:
                sys.path.insert(0, self.agent_dir)
            from src.core.runner import initialize_modules, load_config, run_research_full

        config = load_config(self.config_path)
        config.setdefault("adversarial", {})["enabled"] = adversarial
        modules = initialize_modules(config, session_id=uuid.uuid4().hex[:8])
        text, report = asyncio.run(run_research_full(query, config, modules))
        return AgentResult(report_markdown=text, evidence=list(report.evidence or []))
