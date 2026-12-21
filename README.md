# Research Agent Service

[![CI](https://github.com/hewenjiatang-source/research-agent-service/actions/workflows/ci.yml/badge.svg)](https://github.com/hewenjiatang-source/research-agent-service/actions/workflows/ci.yml)

An HTTP service around my [finance research agent](https://github.com/hewenjiatang-source/finance-research-agent):
submit a question about SEC filings, then poll for a cited report and its evidence. Runs on Google Cloud Run.

Writing a report takes minutes, so the API is asynchronous: `POST` returns a job id right away and the
report is written in the background.

| Endpoint | |
|---|---|
| `POST /reports` | `{"query": "...", "adversarial": false}` → `202` with a job id, or `200` with a finished report from the cache (`"cached": true`). `429` with `Retry-After` when a limit is hit. `adversarial` runs the agent's Red/Blue review (slower, costs more). |
| `GET /reports/{id}` | Status (`queued` / `running` / `succeeded` / `failed`), timestamps, the report when done. |
| `GET /reports/{id}/evidence` | The evidence ledger behind the report's `[n]` citations; `409` until the job succeeds. |
| `GET /health` | Liveness. (Not `/healthz`: Cloud Run reserves paths ending in `z`.) |

## Design notes

- **One agent run per job, limited concurrency.** The agent keeps per-run state (the evidence ledger) in
  shared objects and does not support concurrent runs on the same modules. Each job initializes its own
  modules, and a semaphore (`MAX_CONCURRENT_JOBS`, default 1) queues the rest.
- **Agent runs in a worker thread** with its own event loop, so blocking calls inside the agent don't stall
  the API; status requests stay fast while a report is being written.
- **Timeouts.** A job still running after `JOB_TIMEOUT_S` (default 1200 s, longer than the agent's own 900 s
  limit) is marked failed. The worker thread can't be killed, so it ends at the agent's own timeout.
- **Failures stay inside the job.** An agent exception marks the job failed with only the exception type;
  details go to the logs, not the response.
- **The agent is pinned** to a commit in the `Dockerfile`, so a build is reproducible.

### Caching and limits

A report costs real money (Claude calls) and takes minutes, so `POST /reports` goes through these
steps in order:

1. **Report cache.** The key is the normalized question (case, spacing and trailing `?` ignored), the
   `adversarial` flag and the agent version (`AGENT_REF`), so deploying a new agent starts with an empty
   cache. Reports about past filings don't change, so a hit within `CACHE_TTL_S` (default 24 h) returns
   the stored report and evidence at once. Failed runs are not cached.
2. **In-flight dedup.** If the same question is already queued or running, the existing job is returned
   instead of starting a second run.
3. **Per-caller rate limit.** A token bucket per caller (`RATE_LIMIT_BURST` reports back to back, then
   `RATE_LIMIT_PER_HOUR`). The caller is the email in the Google ID token, which Cloud Run has already
   verified. Only requests that will run the agent take a token; cache hits and dedup are free.
4. **Daily quota.** At most `DAILY_REPORT_LIMIT` agent runs per UTC day across all callers, so a bug or a
   loop can't spend the whole monthly budget.

With `REDIS_URL` set, all four use Redis, so every instance shares one cache and one set of limits.
Without it they are in memory (one process), which is what the unit tests and local runs use.

- **Atomic token bucket.** Refill and take run in one Lua script, so concurrent requests on different
  instances can't both spend the last token. The script reads the time from Redis (`TIME`), not each
  instance's clock. Tested with 20 concurrent requests against a bucket of 5: exactly 5 pass.
- **Daily quota** is `INCR` + `EXPIRE` in a transaction; a rejected request undoes its increment, so the
  stored count is the real number of runs.
- **Redis outage fails open.** The cache counts as a miss and the limits allow the request, with a warning
  in the logs: an outage shouldn't take the API down. The Anthropic monthly spend limit still caps the cost.

### Observability

- **Structured logs.** On Cloud Run (`LOG_FORMAT=json`) every line is a JSON object that Cloud Logging parses.
  Each `POST /reports` logs a `report_request` event with its `outcome` (`submitted`, `cache_hit`, `dedup`,
  `rate_limited`, `quota_exceeded`) and a hash of the caller (not the email). Each job logs `job_finished`
  with `outcome`, `error_type`, `queue_wait_s`, `run_s` and `evidence_count`. Redis failures log
  `redis_error` with the component.
- **Traces.** OpenTelemetry spans for the request (FastAPI instrumentation), `cache.lookup`,
  `rate_limit.acquire`, `quota.take`, and the background `report.job` with `report.queue_wait`, `agent.run`
  (with one `anthropic.messages.create` child per Claude call, from the Anthropic SDK) and `cache.store`.
  Every trace is recorded, not only the requests Cloud Run samples. With `OTEL_TRACES_EXPORTER=gcp` they go to Cloud Trace and join the trace Cloud Run
  starts for the request. Every log line carries the trace id, so a log entry opens its trace.
- **Metrics without a metrics server.** Log-based metrics (`monitoring/metrics/`) turn those events into
  counters and latency distributions: `report_run_seconds`, `report_queue_wait_seconds`, `report_jobs`,
  `report_requests`, `redis_errors`. HTTP latency comes from Cloud Run's built-in metrics.
- **Dashboard and alerts** (`monitoring/`): p50/p95 run time, queue wait, outcomes, HTTP p95, instances.
  Alerts email on failed or timed-out jobs, p95 run time over 5 min, any 5xx, Redis errors (the service fails
  open, so an outage would otherwise be silent) and the daily limit being reached.
  `python scripts/setup_monitoring.py --project P --email you@example.com` creates all of it (`--dry-run` first).
- **Exact percentiles.** `python scripts/latency_report.py --project P` reads the `job_finished` logs and
  prints n, p50, p95 and max of the agent run time and the cache hit rate. The dashboard's percentiles are
  estimates from histogram buckets; this script's are exact for the logged jobs.

### Eval regression in CI

Tests pass even when an agent change makes the reports worse, so CI also scores reports.
Fixed 10-K questions (Apple, Microsoft, JPMorgan) are checked against SEC XBRL gold values with the
agent repo's scorer: headline numbers (revenue, net income, diluted EPS), accuracy of mapped numbers,
citation precision and hard flags (dangling citation ids, 1000x scale errors, cited sources that
don't contain the number). `eval/gate.py` compares a run with the committed `eval/baseline.json`:
strict per case for headline numbers and flags, with a tolerance for the pooled rates that vary
between runs.

- Every push: unit tests, the image build, and a re-score of the stored baseline reports (no API calls).
- By hand and on PRs that change the pinned agent version: the live eval builds the image and runs the
  cases with the service's own runner, then applies the gate.

Details, secrets and how to update the baseline: [docs/eval.md](docs/eval.md).

## Known limitations (next steps)

- Jobs are kept **in memory**: lost on restart and not shared between instances, so the service runs with
  `--max-instances 1`. Next: a shared job store. The cache and limits are already shared through Redis.
- In-flight dedup is per instance.
- SEC requests are cached and rate limited inside the agent, per process; they don't use Redis yet.
- The caller id comes from a token that Cloud Run verifies. If the service were made public, the limiter
  would have to verify the token itself.
- Inside `agent.run`, only the Claude calls show up (the Anthropic SDK emits an
  `anthropic.messages.create` span per call once a tracer provider is set). SEC fetches, retrieval
  and planning steps are not spans yet. In one traced run, 20 Claude calls took about 109 s of a
  145 s run; the rest is untraced agent work.
- The image is large because the agent's requirements include torch and transformers.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q                                   # API tests with a fake agent: offline, no API key

# Redis backends against a real Redis (otherwise those tests are skipped)
docker run -d --rm -p 6380:6379 --name ras-redis redis:7-alpine
REDIS_URL=redis://localhost:6380/15 pytest -q

# with the real agent (needs ANTHROPIC_API_KEY and SEC_USER_AGENT in the environment)
git clone https://github.com/hewenjiatang-source/finance-research-agent ../finance-research-agent
pip install -r ../finance-research-agent/requirements.txt
AGENT_DIR=../finance-research-agent uvicorn app.main:create_app --factory --port 8080
```

Deploying: see [docs/deploy-cloud-run.md](docs/deploy-cloud-run.md).

| Variable | Default | |
|---|---|---|
| `AGENT_DIR` | `/opt/agent` | Checkout of the agent |
| `AGENT_CONFIG` | `$AGENT_DIR/configs/finance.yaml` | Agent config |
| `MAX_CONCURRENT_JOBS` | `1` | Agent runs at the same time |
| `JOB_TIMEOUT_S` | `1200` | Job time limit |
| `REDIS_URL` | unset | Redis for the cache and limits; unset means in memory |
| `CACHE_TTL_S` | `86400` | How long a finished report is reused |
| `RATE_LIMIT_BURST` | `5` | Reports a caller can start back to back |
| `RATE_LIMIT_PER_HOUR` | `10` | Sustained reports per caller per hour |
| `DAILY_REPORT_LIMIT` | `50` | Agent runs per UTC day, all callers |
| `AGENT_REF` | set in the image | Agent commit; part of the cache key |
| `LOG_FORMAT` | `json` in the image, else `text` | JSON lines for Cloud Logging |
| `OTEL_TRACES_EXPORTER` | unset | `gcp` (Cloud Trace) or `console`; unset means no tracing |
| `GOOGLE_CLOUD_PROJECT` | unset | Project id for trace ids in logs and the Cloud Trace exporter |

## License

MIT
