"""Redis backends against a real Redis. Skipped unless REDIS_URL is set:

    docker run -d --rm -p 6380:6379 --name ras-redis redis:7-alpine
    REDIS_URL=redis://localhost:6380/15 pytest -q tests/test_redis.py

Uses database 15 and flushes it, so don't point it at a Redis holding real data.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from app.cache import CachedReport, RedisReportCache
from app.limits import RedisDailyQuota, RedisTokenBucket

REDIS_URL = os.environ.get("REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL not set")


def run(body):
    async def wrapper():
        import redis.asyncio as aioredis
        r = aioredis.from_url(REDIS_URL)
        await r.flushdb()
        try:
            await body(r)
        finally:
            await r.flushdb()
            await r.aclose()
    asyncio.run(wrapper())


def test_token_bucket_concurrent_requests_take_exactly_capacity():
    """20 requests at once for a bucket of 5: exactly 5 pass. The Lua script is atomic."""
    async def body(r):
        bucket = RedisTokenBucket(r, capacity=5, per_second=0.001)
        decisions = await asyncio.gather(*(bucket.acquire("alice") for _ in range(20)))
        assert sum(d.allowed for d in decisions) == 5
        assert all(d.retry_after_s > 0 for d in decisions if not d.allowed)
    run(body)


def test_token_bucket_two_instances_share_the_bucket():
    """Two limiter objects (like two Cloud Run instances) draw from one bucket."""
    async def body(r):
        a = RedisTokenBucket(r, capacity=3, per_second=0.001)
        b = RedisTokenBucket(r, capacity=3, per_second=0.001)
        results = [await a.acquire("k"), await b.acquire("k"), await a.acquire("k"), await b.acquire("k")]
        assert [d.allowed for d in results] == [True, True, True, False]
    run(body)


def test_token_bucket_refills_over_time():
    async def body(r):
        bucket = RedisTokenBucket(r, capacity=1, per_second=10)  # one token every 0.1 s
        assert (await bucket.acquire("k")).allowed
        denied = await bucket.acquire("k")
        assert not denied.allowed and 0 < denied.retry_after_s <= 0.1
        await asyncio.sleep(0.15)
        assert (await bucket.acquire("k")).allowed
    run(body)


def test_token_bucket_key_expires():
    async def body(r):
        await RedisTokenBucket(r, capacity=2, per_second=1).acquire("k")
        ttl = await r.ttl("ras:rl:k")
        assert 0 < ttl <= 62  # full refill time (2 s) + 60 s
    run(body)


def test_daily_quota_concurrent_takes_and_count_stays_at_limit():
    async def body(r):
        quota = RedisDailyQuota(r, limit=3, day=lambda: "2026-12-20")
        results = await asyncio.gather(*(quota.take() for _ in range(10)))
        assert sum(results) == 3
        assert int(await r.get("ras:quota:2026-12-20")) == 3  # rejected takes were undone
        assert 0 < await r.ttl("ras:quota:2026-12-20") <= 2 * 86400
    run(body)


def test_report_cache_round_trip_and_ttl():
    async def body(r):
        cache = RedisReportCache(r, ttl_s=1)
        key = uuid.uuid4().hex
        evidence = [{"id": 1, "kind": "xbrl_facts", "text": "Revenue 391,035"}]
        await cache.put(key, CachedReport("# Report", evidence))
        got = await cache.get(key)
        assert got.report_markdown == "# Report" and got.evidence == evidence
        await asyncio.sleep(1.2)
        assert await cache.get(key) is None
    run(body)


def test_two_app_instances_share_cache_and_limits():
    """Like two Cloud Run instances: a report made on A is a cache hit on B,
    and one caller's limit is shared across both."""
    import httpx

    from app.main import create_app
    from app.settings import Settings
    from tests.test_api import QUERY, FakeRunner, wait_for_status

    async def body(r):
        s = Settings(agent_dir="/x", agent_config="/x.yaml", max_concurrent_jobs=1, job_timeout_s=5,
                     redis_url=REDIS_URL, agent_version="test", rate_burst=2, rate_per_hour=1)
        runner_a, runner_b = FakeRunner(), FakeRunner()
        runner_a.release.set()
        runner_b.release.set()
        app_a, app_b = create_app(runner=runner_a, settings=s), create_app(runner=runner_b, settings=s)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://a") as a, \
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://b") as b:
            job = (await a.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(a, job["id"], "succeeded")
            hit = await b.post("/reports", json={"query": QUERY})
            assert hit.status_code == 200 and hit.json()["cached"] is True
            assert runner_b.calls == []

            # burst of 2 per caller: one used on A, one more on B, then 429 on either
            assert (await b.post("/reports", json={"query": QUERY + " #2"})).status_code == 202
            assert (await a.post("/reports", json={"query": QUERY + " #3"})).status_code == 429
    run(body)
