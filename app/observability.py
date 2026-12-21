"""Structured logs and OpenTelemetry tracing.

Logs: with LOG_FORMAT=json each line is one JSON object, which Cloud Logging parses into
jsonPayload. Events (report_request, job_finished, redis_error) carry fields that the
log-based metrics in monitoring/ turn into counters and latency distributions.

Traces: spans around the cache lookup, the limits, the queue wait and the agent run.
With OTEL_TRACES_EXPORTER=gcp they go to Cloud Trace and join the trace that Cloud Run
starts for the request; each log line carries the trace id, so logs and traces link up.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from datetime import datetime, timezone

from opentelemetry import trace
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased

tracer = trace.get_tracer("research-agent-service")

# Cloud Run samples only some requests and passes that choice on in X-Cloud-Trace-Context (o=0/1).
# The default sampler follows it, so most of our spans would be dropped. This service sees a few
# requests an hour, so record every trace; spans still join Cloud Run's trace id.
SAMPLER = ParentBased(root=ALWAYS_ON, remote_parent_not_sampled=ALWAYS_ON)
_events = logging.getLogger("events")

_SEVERITY = {"WARNING": "WARNING", "ERROR": "ERROR", "CRITICAL": "CRITICAL", "DEBUG": "DEBUG"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line, in the shape Cloud Logging reads (severity, message, trace)."""

    def __init__(self, project_id: str | None = None):
        super().__init__()
        self.project_id = project_id

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "severity": _SEVERITY.get(record.levelname, "INFO"),
            "message": record.getMessage(),
            "logger": record.name,
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
        }
        entry.update(getattr(record, "fields", {}))
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            trace_id = format(ctx.trace_id, "032x")
            entry["logging.googleapis.com/trace"] = (
                f"projects/{self.project_id}/traces/{trace_id}" if self.project_id else trace_id)
            entry["logging.googleapis.com/spanId"] = format(ctx.span_id, "016x")
        if record.exc_info:
            entry["stack_trace"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def setup_logging(json_format: bool, project_id: str | None = None) -> None:
    handler = logging.StreamHandler(sys.stdout)
    if json_format:
        handler.setFormatter(JsonFormatter(project_id))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)


def event(name: str, level: int = logging.INFO, **fields) -> None:
    """Log one event with structured fields, e.g. event("job_finished", outcome="succeeded", run_s=12.3)."""
    _events.log(level, name, extra={"fields": {"event": name, **fields}})


def caller_hash(caller: str) -> str:
    """Logs carry a short hash, not the caller's email."""
    return hashlib.sha256(caller.encode()).hexdigest()[:12]


def setup_tracing(exporter: str | None, project_id: str | None = None):
    """Install a tracer provider. exporter: 'gcp' (Cloud Trace), 'console', or None (no tracing).

    Returns the provider so the app can flush it on shutdown, or None.
    """
    if not exporter or exporter == "none":
        return None
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

    provider = TracerProvider(resource=Resource.create({"service.name": "research-agent-service"}),
                              sampler=SAMPLER)
    install_propagator()
    if exporter == "gcp":
        from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

        provider.add_span_processor(BatchSpanProcessor(CloudTraceSpanExporter(project_id=project_id)))
    elif exporter == "console":
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    else:
        raise ValueError(f"unknown OTEL_TRACES_EXPORTER: {exporter}")
    trace.set_tracer_provider(provider)
    return provider


def install_propagator() -> None:
    """Join the trace Cloud Run starts for each request (X-Cloud-Trace-Context header)."""
    from opentelemetry.propagate import set_global_textmap
    from opentelemetry.propagators.cloud_trace_propagator import CloudTraceFormatPropagator

    set_global_textmap(CloudTraceFormatPropagator())


def project_id_from_env() -> str | None:
    return os.environ.get("GOOGLE_CLOUD_PROJECT") or None
