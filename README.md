# Research Agent Service

An HTTP service around my [finance research agent](https://github.com/hewenjiatang-source/finance-research-agent):
submit a question about SEC filings, then poll for a cited report and its evidence. Packaged with Docker for Google Cloud Run.

Writing a report takes minutes, so the API is asynchronous: `POST` returns a job id right away and the
report is written in the background.

| Endpoint | |
|---|---|
| `POST /reports` | `{"query": "...", "adversarial": false}` → `202` with a job id. `adversarial` runs the agent's Red/Blue review (slower, costs more). |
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

## Known limitations (next steps)

- Jobs are kept **in memory**: lost on restart and not shared between instances, so the service runs with
  `--max-instances 1`. Next: a shared job store (Firestore).
- No caching or rate limiting yet; SEC rate limiting is per process inside the agent.
- No metrics or tracing yet.
- The image is large because the agent's requirements include torch and transformers.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q                                   # API tests with a fake agent: offline, no API key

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

## License

MIT
