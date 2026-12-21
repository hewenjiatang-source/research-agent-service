"""Cache of finished reports, keyed by the normalized question.

A report about past filings doesn't change, so asking the same question again within
the TTL returns the stored report instead of paying for another agent run. The key
includes the agent version, so deploying a new agent starts with an empty cache.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Callable, Protocol

from .observability import event


@dataclass
class CachedReport:
    report_markdown: str
    evidence: list[dict]


def normalize_query(query: str) -> str:
    """Case, repeated spaces and trailing punctuation don't change the question."""
    return re.sub(r"\s+", " ", query).strip().rstrip("?.!").strip().lower()


def cache_key(query: str, adversarial: bool, agent_version: str) -> str:
    raw = json.dumps([normalize_query(query), adversarial, agent_version])
    return hashlib.sha256(raw.encode()).hexdigest()


class ReportCache(Protocol):
    async def get(self, key: str) -> CachedReport | None: ...
    async def put(self, key: str, report: CachedReport) -> None: ...


class InMemoryReportCache:
    def __init__(self, ttl_s: float, clock: Callable[[], float] = time.monotonic):
        self.ttl_s, self.clock = ttl_s, clock
        self._items: dict[str, tuple[float, CachedReport]] = {}

    async def get(self, key: str) -> CachedReport | None:
        item = self._items.get(key)
        if item is None:
            return None
        expires, report = item
        if self.clock() >= expires:
            del self._items[key]
            return None
        return report

    async def put(self, key: str, report: CachedReport) -> None:
        self._items[key] = (self.clock() + self.ttl_s, report)


class RedisReportCache:
    def __init__(self, redis, ttl_s: float, prefix: str = "ras:report:"):
        self.redis, self.ttl_s, self.prefix = redis, ttl_s, prefix

    async def get(self, key: str) -> CachedReport | None:
        try:
            raw = await self.redis.get(self.prefix + key)
        except Exception as exc:  # noqa: BLE001
            event("redis_error", logging.WARNING, component="cache_get", error_type=type(exc).__name__)
            return None
        if raw is None:
            return None
        d = json.loads(raw)
        return CachedReport(report_markdown=d["report_markdown"], evidence=d["evidence"])

    async def put(self, key: str, report: CachedReport) -> None:
        raw = json.dumps({"report_markdown": report.report_markdown, "evidence": report.evidence})
        try:
            await self.redis.set(self.prefix + key, raw, ex=int(self.ttl_s))
        except Exception as exc:  # noqa: BLE001
            event("redis_error", logging.WARNING, component="cache_put", error_type=type(exc).__name__)
