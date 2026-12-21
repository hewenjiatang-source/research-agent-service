"""Structured events, JSON log format and spans."""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.limits import InMemoryDailyQuota, InMemoryTokenBucket
from app.main import create_app
from app.observability import SAMPLER, JsonFormatter, caller_hash, event, install_propagator, tracer
from tests.test_api import QUERY, FakeRunner, wait_for_status
from tests.test_cache_limits import BrokenRedis, settings, token_for

SPANS = InMemorySpanExporter()
_provider = TracerProvider(sampler=SAMPLER)  # the sampler the app installs
_provider.add_span_processor(SimpleSpanProcessor(SPANS))
trace.set_tracer_provider(_provider)  # once per process; app code uses the global provider


class Events(logging.Handler):
    """Collects the structured fields of every event."""

    def __init__(self):
        super().__init__()
        self.items: list[dict] = []

    def emit(self, record):
        self.items.append({**getattr(record, "fields", {}), "_level": record.levelname})

    def of(self, name):
        return [e for e in self.items if e["event"] == name]


@pytest.fixture
def events():
    h = Events()
    lg = logging.getLogger("events")
    lg.addHandler(h)
    yield h
    lg.removeHandler(h)


@pytest.fixture(autouse=True)
def clear_spans():
    SPANS.clear()


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


# --- log format --------------------------------------------------------------------------

def test_json_formatter_includes_fields_and_trace():
    rec = logging.LogRecord("events", logging.WARNING, __file__, 1, "job_finished", None, None)
    rec.fields = {"event": "job_finished", "run_s": 1.5}
    with tracer.start_as_current_span("t") as span:
        line = JsonFormatter(project_id="my-proj").format(rec)
        trace_id = format(span.get_span_context().trace_id, "032x")
    d = json.loads(line)
    assert d["severity"] == "WARNING" and d["message"] == "job_finished"
    assert d["event"] == "job_finished" and d["run_s"] == 1.5
    assert d["logging.googleapis.com/trace"] == f"projects/my-proj/traces/{trace_id}"
    assert len(d["logging.googleapis.com/spanId"]) == 16


def test_json_formatter_without_span_has_no_trace():
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "hello", None, None)
    d = json.loads(JsonFormatter().format(rec))
    assert d["severity"] == "INFO" and "logging.googleapis.com/trace" not in d


def test_caller_is_hashed_not_logged_in_clear(events):
    event("report_request", caller=caller_hash("alice@example.com"))
    assert "alice" not in json.dumps(events.items)
    assert len(events.of("report_request")[0]["caller"]) == 12


# --- job_finished ------------------------------------------------------------------------

def test_job_finished_event_for_success(events):
    async def body():
        runner = FakeRunner()
        runner.release.set()
        async with client(create_app(runner=runner, settings=settings())) as c:
            job = (await c.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(c, job["id"], "succeeded")
    asyncio.run(body())
    (e,) = events.of("job_finished")
    assert e["outcome"] == "succeeded" and e["error_type"] is None and e["_level"] == "INFO"
    assert e["evidence_count"] == 1
    assert e["queue_wait_s"] >= 0 and e["run_s"] >= 0
    assert e["total_s"] == pytest.approx(e["queue_wait_s"] + e["run_s"], abs=0.002)


def test_job_finished_event_for_failure_and_timeout(events):
    async def body(runner, **kw):
        runner.release.set()
        async with client(create_app(runner=runner, settings=settings(**kw))) as c:
            job = (await c.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(c, job["id"], "failed")
    asyncio.run(body(FakeRunner(fail=True)))
    asyncio.run(body(FakeRunner(hang=True), job_timeout_s=0.05))
    outcomes = [(e["outcome"], e["error_type"], e["_level"]) for e in events.of("job_finished")]
    assert outcomes == [("failed", "RuntimeError", "ERROR"), ("timeout", "TimeoutError", "ERROR")]


# --- report_request outcomes ---------------------------------------------------------------

def test_report_request_outcomes(events):
    async def body():
        runner = FakeRunner()
        app = create_app(runner=runner, settings=settings(),
                         limiter=InMemoryTokenBucket(capacity=2, per_second=1 / 3600),
                         quota=InMemoryDailyQuota(limit=2))
        alice, bob = token_for("alice@example.com"), token_for("bob@example.com")
        async with client(app) as c:
            first = (await c.post("/reports", json={"query": QUERY}, headers=alice)).json()       # submitted
            await c.post("/reports", json={"query": QUERY}, headers=alice)                       # dedup
            runner.release.set()
            await wait_for_status(c, first["id"], "succeeded")
            await c.post("/reports", json={"query": QUERY}, headers=alice)                       # cache_hit
            await c.post("/reports", json={"query": QUERY + " #2"}, headers=alice)               # submitted
            await c.post("/reports", json={"query": QUERY + " #3"}, headers=alice)               # rate_limited
            await c.post("/reports", json={"query": QUERY + " #4"}, headers=bob)                 # quota_exceeded
    asyncio.run(body())
    got = [e["outcome"] for e in events.of("report_request")]
    assert got == ["submitted", "dedup", "cache_hit", "submitted", "rate_limited", "quota_exceeded"]
    assert events.of("report_request")[-1]["_level"] == "WARNING"


def test_redis_errors_are_events(events):
    async def body():
        from app.cache import RedisReportCache
        from app.limits import RedisDailyQuota, RedisTokenBucket
        r = BrokenRedis()
        await RedisTokenBucket(r, 1, 1).acquire("a")
        await RedisDailyQuota(r, 1).take()
        await RedisReportCache(r, 60).get("k")
    asyncio.run(body())
    assert [e["component"] for e in events.of("redis_error")] == ["rate_limiter", "daily_quota", "cache_get"]
    assert all(e["_level"] == "WARNING" and e["error_type"] == "ConnectionError" for e in events.of("redis_error"))


# --- spans -----------------------------------------------------------------------------

def test_spans_for_a_report():
    async def body():
        runner = FakeRunner()
        runner.release.set()
        async with client(create_app(runner=runner, settings=settings())) as c:
            job = (await c.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(c, job["id"], "succeeded")
    asyncio.run(body())
    spans = {s.name: s for s in SPANS.get_finished_spans()}
    for name in ["cache.lookup", "rate_limit.acquire", "quota.take", "report.job", "report.queue_wait",
                 "agent.run", "cache.store"]:
        assert name in spans, name
    job = spans["report.job"]
    assert job.attributes["job.outcome"] == "succeeded"
    for child in ["report.queue_wait", "agent.run", "cache.store"]:
        assert spans[child].parent.span_id == job.context.span_id
        assert spans[child].context.trace_id == job.context.trace_id
    assert spans["cache.lookup"].attributes["cache.hit"] is False


def test_failed_job_span_has_error_status():
    from opentelemetry.trace import StatusCode

    async def body():
        runner = FakeRunner(fail=True)
        runner.release.set()
        async with client(create_app(runner=runner, settings=settings())) as c:
            job = (await c.post("/reports", json={"query": QUERY})).json()
            await wait_for_status(c, job["id"], "failed")
    asyncio.run(body())
    job = next(s for s in SPANS.get_finished_spans() if s.name == "report.job")
    assert job.status.status_code is StatusCode.ERROR and job.attributes["job.outcome"] == "failed"


# --- monitoring config -------------------------------------------------------------------

def test_percentile_nearest_rank():
    import importlib.util
    spec = importlib.util.spec_from_file_location("latency_report", "scripts/latency_report.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    values = [float(v) for v in range(1, 21)]  # 1..20
    assert m.percentile(values, 50) == 10 and m.percentile(values, 95) == 19 and m.percentile(values, 100) == 20
    assert m.percentile([7.0], 95) == 7.0


def test_monitoring_configs_match_the_logged_fields():
    """Metrics extract fields the code logs; alerts and the dashboard only use metrics that exist."""
    import re
    from pathlib import Path

    import yaml

    root = Path("monitoring")
    metrics = {f.stem: yaml.safe_load(f.read_text()) for f in (root / "metrics").glob("*.yaml")}
    logged = {"job_finished": {"outcome", "run_s", "queue_wait_s", "adversarial"},
              "report_request": {"outcome"}, "redis_error": {"component"}}
    for name, m in metrics.items():
        ev = re.search(r'jsonPayload\.event="(\w+)"', m["filter"]).group(1)
        used = set(re.findall(r"jsonPayload\.(\w+)", json.dumps(m))) - {"event"}
        assert used <= logged[ev], (name, used - logged[ev])
        assert {lbl["key"] for lbl in m["metricDescriptor"].get("labels", [])} == set(m.get("labelExtractors", {}))

    texts = [f.read_text() for f in (root / "alerts").glob("*.json")] + [(root / "dashboard.json").read_text()]
    for t in texts:
        json.loads(t.replace("${CHANNEL}", "x"))
        for used in re.findall(r"logging\.googleapis\.com/user/(\w+)", t):
            assert used in metrics, used


# --- joining Cloud Run's trace ---------------------------------------------------------------

@pytest.mark.parametrize("flag", ["o=0", "o=1"])
def test_spans_join_cloud_run_trace_even_when_it_did_not_sample(flag):
    """Cloud Run passes its trace id and sampling choice; our spans keep the id and are always recorded."""
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    install_propagator()
    trace_id = "0123456789abcdef0123456789abcdef"

    async def body():
        runner = FakeRunner()
        runner.release.set()
        app = create_app(runner=runner, settings=settings())
        FastAPIInstrumentor.instrument_app(app, tracer_provider=_provider)
        async with client(app) as c:
            job = (await c.post("/reports", json={"query": QUERY},
                                headers={"X-Cloud-Trace-Context": f"{trace_id}/123;{flag}"})).json()
            await wait_for_status(c, job["id"], "succeeded")
    asyncio.run(body())
    spans = {s.name: s for s in SPANS.get_finished_spans()}
    for name in ["POST /reports", "cache.lookup", "report.job", "agent.run"]:
        assert name in spans, name
        assert format(spans[name].context.trace_id, "032x") == trace_id, name
        assert spans[name].context.trace_flags.sampled, name
