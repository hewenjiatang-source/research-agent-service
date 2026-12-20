"""API tests with a fake agent: no network, no API key."""
from __future__ import annotations

import asyncio

import httpx

from app.main import create_app
from app.runner import AgentResult
from app.settings import Settings

QUERY = "Compare Apple's FY2024 and FY2023 revenue"


def settings(max_concurrent: int = 1, timeout_s: float = 5.0) -> Settings:
    return Settings(agent_dir="/nonexistent", agent_config="/nonexistent.yaml",
                    max_concurrent_jobs=max_concurrent, job_timeout_s=timeout_s)


class FakeRunner:
    """Each run waits until `release` is set, then returns or raises."""

    def __init__(self, fail: bool = False, hang: bool = False):
        self.fail, self.hang = fail, hang
        self.release = asyncio.Event()
        self.running = 0
        self.max_running = 0
        self.calls: list[tuple[str, bool]] = []

    async def run(self, query: str, adversarial: bool) -> AgentResult:
        self.calls.append((query, adversarial))
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            if self.hang:
                await asyncio.sleep(3600)
            await self.release.wait()
            if self.fail:
                raise RuntimeError("secret internal detail")
            return AgentResult(report_markdown=f"# Report\n{query} [1]",
                               evidence=[{"id": 1, "kind": "sec_facts", "text": "Revenue 391,035"}])
        finally:
            self.running -= 1


def run(test):
    """Run an async test body with a client bound to a fresh app."""
    async def wrapper(runner, **kw):
        app = create_app(runner=runner, settings=settings(**kw))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await test(client, runner)
    return wrapper


async def wait_for_status(client, job_id, status, tries=200):
    for _ in range(tries):
        body = (await client.get(f"/reports/{job_id}")).json()
        if body["status"] == status:
            return body
        await asyncio.sleep(0.01)
    raise AssertionError(f"job never reached {status}: {body}")


def test_submit_then_poll_until_done():
    @run
    async def body(client, runner):
        r = await client.post("/reports", json={"query": QUERY})
        assert r.status_code == 202
        job = r.json()
        assert job["status"] in ("queued", "running") and job["report_markdown"] is None
        runner.release.set()
        done = await wait_for_status(client, job["id"], "succeeded")
        assert done["report_markdown"].startswith("# Report")
        assert done["evidence_count"] == 1 and done["finished_at"] is not None
        ev = await client.get(f"/reports/{job['id']}/evidence")
        assert ev.status_code == 200 and ev.json()["evidence"][0]["id"] == 1
        assert runner.calls == [(QUERY, False)]
    asyncio.run(body(FakeRunner()))


def test_adversarial_flag_is_passed_to_agent():
    @run
    async def body(client, runner):
        runner.release.set()
        job = (await client.post("/reports", json={"query": QUERY, "adversarial": True})).json()
        await wait_for_status(client, job["id"], "succeeded")
        assert runner.calls == [(QUERY, True)]
    asyncio.run(body(FakeRunner()))


def test_query_validation():
    @run
    async def body(client, runner):
        assert (await client.post("/reports", json={"query": "short"})).status_code == 422
        assert (await client.post("/reports", json={"query": "x" * 501})).status_code == 422
        assert (await client.post("/reports", json={})).status_code == 422
        assert runner.calls == []
    asyncio.run(body(FakeRunner()))


def test_unknown_job_is_404():
    @run
    async def body(client, runner):
        assert (await client.get("/reports/nope")).status_code == 404
        assert (await client.get("/reports/nope/evidence")).status_code == 404
    asyncio.run(body(FakeRunner()))


def test_evidence_before_done_is_409():
    @run
    async def body(client, runner):
        job = (await client.post("/reports", json={"query": QUERY})).json()
        assert (await client.get(f"/reports/{job['id']}/evidence")).status_code == 409
        runner.release.set()
        await wait_for_status(client, job["id"], "succeeded")
    asyncio.run(body(FakeRunner()))


def test_agent_failure_marks_job_failed_without_leaking_details():
    @run
    async def body(client, runner):
        runner.release.set()
        job = (await client.post("/reports", json={"query": QUERY})).json()
        failed = await wait_for_status(client, job["id"], "failed")
        assert failed["error"] == "agent error (RuntimeError)"
        assert "secret" not in failed["error"]
        assert (await client.get("/healthz")).status_code == 200  # the service survives
    asyncio.run(body(FakeRunner(fail=True)))


def test_timeout_marks_job_failed():
    @run
    async def body(client, runner):
        job = (await client.post("/reports", json={"query": QUERY})).json()
        failed = await wait_for_status(client, job["id"], "failed")
        assert failed["error"].startswith("timed out")
    asyncio.run(body(FakeRunner(hang=True), timeout_s=0.05))


def test_concurrency_limit_queues_extra_jobs():
    @run
    async def body(client, runner):
        ids = [(await client.post("/reports", json={"query": f"{QUERY} #{i}"})).json()["id"] for i in range(3)]
        await asyncio.sleep(0.05)
        statuses = [(await client.get(f"/reports/{i}")).json()["status"] for i in ids]
        assert sorted(statuses) == ["queued", "running", "running"]
        runner.release.set()
        for i in ids:
            await wait_for_status(client, i, "succeeded")
        assert runner.max_running == 2
    asyncio.run(body(FakeRunner(), max_concurrent=2))
