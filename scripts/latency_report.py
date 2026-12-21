#!/usr/bin/env python3
"""Latency and cache numbers from the service's job_finished / report_request logs.

    python scripts/latency_report.py --project PROJECT_ID [--days 7]

Reads the structured logs with gcloud and prints count, p50, p95 and max of the agent run
time, plus request outcomes and the cache hit rate. Percentiles use the nearest-rank method on
the raw values, so they are exact for the logged jobs (the dashboard's are bucketed estimates).
"""
from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
from collections import Counter
from pathlib import Path

GCLOUD = shutil.which("gcloud") or str(Path.home() / "google-cloud-sdk/bin/gcloud")
SERVICE = 'resource.type="cloud_run_revision" AND resource.labels.service_name="research-agent"'


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile: the smallest value with at least p% of values at or below it."""
    if not values:
        return math.nan
    s = sorted(values)
    return s[max(1, math.ceil(p / 100 * len(s))) - 1]


def read_events(project: str, days: int, event: str) -> list[dict]:
    out = subprocess.run(
        [GCLOUD, "logging", "read", f'{SERVICE} AND jsonPayload.event="{event}"', "--project", project,
         "--freshness", f"{days}d", "--limit", "10000", "--format", "json"],
        capture_output=True, text=True, check=True).stdout
    return [e["jsonPayload"] for e in json.loads(out or "[]")]


def summarize(values: list[float]) -> str:
    if not values:
        return "no data"
    return (f"n={len(values):<4} p50={percentile(values, 50):7.1f}s  p95={percentile(values, 95):7.1f}s  "
            f"max={max(values):7.1f}s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--days", type=int, default=7)
    a = ap.parse_args()

    jobs = read_events(a.project, a.days, "job_finished")
    ok = [j for j in jobs if j.get("outcome") == "succeeded"]
    print(f"Jobs in the last {a.days} days: {len(jobs)}  {dict(Counter(j.get('outcome') for j in jobs))}")
    print("  agent run time (succeeded):", summarize([j["run_s"] for j in ok]))
    print("  queue wait:                ", summarize([j["queue_wait_s"] for j in jobs]))

    reqs = read_events(a.project, a.days, "report_request")
    outcomes = Counter(r.get("outcome") for r in reqs)
    print(f"POST /reports: {len(reqs)}  {dict(outcomes)}")
    answered = outcomes["cache_hit"] + outcomes["submitted"] + outcomes["dedup"]
    if answered:
        print(f"  cache hit rate: {outcomes['cache_hit'] / answered:.0%} "
              f"({outcomes['cache_hit']} of {answered} answered requests)")
    if len(ok) < 20:
        print(f"\nNote: {len(ok)} successful runs; p95 needs about 20 or more to mean much.")


if __name__ == "__main__":
    main()
