"""Report cache, in-flight dedup, rate limiting and daily quota (in-memory backends)."""
from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from app.cache import CachedReport, InMemoryReportCache, cache_key, normalize_query
from app.limits import Decision, InMemoryDailyQuota, InMemoryTokenBucket, RedisDailyQuota, RedisTokenBucket
from app.main import create_app
from app.settings import Settings
from tests.test_api import QUERY, FakeRunner, wait_for_status


def settings(**kw) -> Settings:
    base = dict(agent_dir="/x", agent_config="/x.yaml", max_concurrent_jobs=2, job_timeout_s=5.0)
    base.update(kw)
    return Settings(**base)


def token_for(email: str) -> dict:
    """An unsigned JWT with an email claim (Cloud Run verifies real tokens before the app sees them)."""
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return {"Authorization": f"Bearer {b64({'alg': 'none'})}.{b64({'email': email})}.sig"}


async def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


# --- cache key --------------------------------------------------------------------------

def test_normalize_query_ignores_case_spaces_and_trailing_punctuation():
    assert normalize_query("  Compare   Apple REVENUE? ") == normalize_query("compare apple revenue")


def test_cache_key_depends_on_flags_and_agent_version():
    k = cache_key(QUERY, False, "v1")
    assert k == cache_key(QUERY.upper() + "?", False, "v1")
    assert k != cache_key(QUERY, True, "v1")
    assert k != cache_key(QUERY, False, "v2")


def test_in_memory_cache_expires():
    now = [0.0]
    cache = InMemoryReportCache(ttl_s=10, clock=lambda: now[0])

    async def body():
        await cache.put("k", CachedReport("r", []))
        now[0] = 9.9
        assert (await cache.get("k")).report_markdown == "r"
        now[0] = 10.0
        assert await cache.get("k") is None
    asyncio.run(body())


# --- cache through the API -------------------------------------------------------------

def test_second_identical_request_is_served_from_cache():
    async def body():
        runner = FakeRunner()
        runner.release.set()
        async with await client_for(create_app(runner=runner, settings=settings())) as c:
            first = (await c.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(c, first["id"], "succeeded")
            r = await c.post("/reports", json={"query": "  " + QUERY.lower() + "?"})
            assert r.status_code == 200
            second = r.json()
            assert second["status"] == "succeeded" and second["cached"] is True
            assert second["id"] != first["id"]
            assert second["report_markdown"] == (await c.get(f"/reports/{first['id']}")).json()["report_markdown"]
            assert (await c.get(f"/reports/{second['id']}/evidence")).json()["evidence"][0]["id"] == 1
            assert len(runner.calls) == 1  # the agent ran once
    asyncio.run(body())


def test_adversarial_flag_is_a_different_cache_entry():
    async def body():
        runner = FakeRunner()
        runner.release.set()
        async with await client_for(create_app(runner=runner, settings=settings())) as c:
            a = (await c.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(c, a["id"], "succeeded")
            b = await c.post("/reports", json={"query": QUERY, "adversarial": True})
            assert b.status_code == 202 and b.json()["cached"] is False
    asyncio.run(body())


def test_failed_reports_are_not_cached():
    async def body():
        runner = FakeRunner(fail=True)
        runner.release.set()
        async with await client_for(create_app(runner=runner, settings=settings())) as c:
            a = (await c.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(c, a["id"], "failed")
            b = await c.post("/reports", json={"query": QUERY})
            assert b.status_code == 202 and b.json()["cached"] is False
            await wait_for_status(c, b.json()["id"], "failed")
            assert len(runner.calls) == 2
    asyncio.run(body())


def test_identical_request_while_running_returns_the_same_job():
    async def body():
        runner = FakeRunner()
        async with await client_for(create_app(runner=runner, settings=settings())) as c:
            a = (await c.post("/reports", json={"query": QUERY})).json()
            b = (await c.post("/reports", json={"query": QUERY + "?"})).json()
            assert b["id"] == a["id"]
            runner.release.set()
            await wait_for_status(c, a["id"], "succeeded")
            await asyncio.sleep(0.01)
            assert len(runner.calls) == 1
    asyncio.run(body())


# --- rate limiting -----------------------------------------------------------------------

def test_token_bucket_burst_then_refill():
    now = [0.0]
    bucket = InMemoryTokenBucket(capacity=2, per_second=0.5, clock=lambda: now[0])

    async def body():
        assert (await bucket.acquire("a")).allowed
        assert (await bucket.acquire("a")).allowed
        d = await bucket.acquire("a")
        assert not d.allowed and d.retry_after_s == pytest.approx(2.0)
        assert (await bucket.acquire("b")).allowed  # other callers have their own bucket
        now[0] = 2.0
        assert (await bucket.acquire("a")).allowed
        assert not (await bucket.acquire("a")).allowed
    asyncio.run(body())


def test_rate_limit_returns_429_per_caller_and_cache_hits_are_free():
    async def body():
        runner = FakeRunner()
        runner.release.set()
        limiter = InMemoryTokenBucket(capacity=2, per_second=1 / 3600)
        app = create_app(runner=runner, settings=settings(), limiter=limiter)
        alice, bob = token_for("alice@example.com"), token_for("bob@example.com")
        async with await client_for(app) as c:
            ids = []
            for i in range(2):
                r = await c.post("/reports", json={"query": f"{QUERY} #{i}"}, headers=alice)
                assert r.status_code == 202
                ids.append(r.json()["id"])
            for i in ids:
                await wait_for_status(c, i, "succeeded")

            r = await c.post("/reports", json={"query": f"{QUERY} #new"}, headers=alice)
            assert r.status_code == 429
            assert int(r.headers["Retry-After"]) > 0

            # a cached question still works for alice: it doesn't use a token
            r = await c.post("/reports", json={"query": f"{QUERY} #0"}, headers=alice)
            assert r.status_code == 200 and r.json()["cached"] is True

            # bob has his own bucket
            assert (await c.post("/reports", json={"query": f"{QUERY} #new"}, headers=bob)).status_code == 202
    asyncio.run(body())


def test_daily_quota_applies_to_all_callers():
    async def body():
        runner = FakeRunner()
        runner.release.set()
        app = create_app(runner=runner, settings=settings(), quota=InMemoryDailyQuota(limit=2))
        async with await client_for(app) as c:
            codes = [(await c.post("/reports", json={"query": f"{QUERY} #{i}"}, headers=token_for(f"u{i}@x.com")))
                     .status_code for i in range(3)]
            assert codes == [202, 202, 429]
    asyncio.run(body())


def test_daily_quota_resets_on_a_new_day():
    day = ["2026-12-20"]
    quota = InMemoryDailyQuota(limit=1, day=lambda: day[0])

    async def body():
        assert await quota.take()
        assert not await quota.take()
        day[0] = "2026-12-21"
        assert await quota.take()
    asyncio.run(body())


# --- Redis failures ----------------------------------------------------------------------

class BrokenRedis:
    """Every call fails, like an unreachable Redis."""

    def register_script(self, _):
        async def call(**_):
            raise ConnectionError("redis down")
        return call

    def pipeline(self, **_):
        raise ConnectionError("redis down")

    async def get(self, *_):
        raise ConnectionError("redis down")

    async def set(self, *_, **__):
        raise ConnectionError("redis down")


def test_redis_outage_fails_open():
    async def body():
        from app.cache import RedisReportCache
        r = BrokenRedis()
        assert await RedisTokenBucket(r, 1, 1).acquire("a") == Decision(True)
        assert await RedisDailyQuota(r, 1).take() is True
        cache = RedisReportCache(r, 60)
        assert await cache.get("k") is None
        await cache.put("k", CachedReport("r", []))  # no exception

        runner = FakeRunner()
        runner.release.set()
        app = create_app(runner=runner, settings=settings(), cache=cache,
                         limiter=RedisTokenBucket(r, 1, 1), quota=RedisDailyQuota(r, 1))
        async with await client_for(app) as c:
            job = (await c.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(c, job["id"], "succeeded")
    asyncio.run(body())


def test_anonymous_caller_without_token():
    from app.identity import caller_id

    class Req:
        def __init__(self, h):
            self.headers = h
    assert caller_id(Req({})) == "anonymous"
    assert caller_id(Req({"authorization": "Bearer not-a-jwt"})) == "anonymous"
    assert caller_id(Req({"authorization": token_for("a@b.com")["Authorization"]})) == "a@b.com"
