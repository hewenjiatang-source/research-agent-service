#!/usr/bin/env python3
"""Run the finance eval cases and check them against the baseline.

Cases and the scorer come from the agent repo (evaluation/finance), at the commit the service
pins (AGENT_REF). Gold values are SEC XBRL numbers, not LLM output.

    # score reports already on disk (no API calls); this is what CI runs on every push
    python -m eval.run_eval --agent-dir ../agent --reports eval/reports

    # run the agent in-process first (inside the Docker image; needs ANTHROPIC_API_KEY, SEC_USER_AGENT)
    python -m eval.run_eval --run local --reports out/

    # or send the cases to a deployed service (uses your gcloud identity token)
    python -m eval.run_eval --run service --url https://... --reports out/

    # accept a run as the new baseline
    python -m eval.run_eval --reports out/ --write-baseline

Exit code 1 when a check fails. With GITHUB_STEP_SUMMARY set, the result table is added to the job summary.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from eval.gate import compare, pooled, render

HERE = Path(__file__).resolve().parent
CITED = ("supported", "misattributed", "unsupported", "derived_unverified", "dangling")

# How a question asks for each headline metric. The scorer checks revenue, net income and diluted EPS
# for every case, but none of the cases asks for EPS: a report that leaves it out answers the question,
# and counting it made the gate flaky (one run mentions EPS in passing, the next does not).
ASKED = {"revenue": ("revenue", "sales"), "net_income": ("net income", "net earnings", "profit"),
         "eps_diluted": ("eps", "per share")}


def required_headline(case: dict) -> list[str]:
    """The case's headline metrics that its question asks for; the gate is strict only on these."""
    q = case["query"].lower()
    return [m for m in case.get("headline", list(ASKED)) if any(k in q for k in ASKED.get(m, (m,)))]


def summarize(result: dict, case_id: str, required: list[str] | None = None) -> dict:
    """Reduce the agent scorer's output for one report to what the gate compares."""
    if result.get("status") != "ok":
        return {"id": case_id, "status": result.get("status", "error")}
    counts, acc = result["citation"]["counts"], result.get("accuracy", {})
    missing = acc.get("headline_missing", [])
    if required is not None:
        missing = [m for m in missing if m in required]
    return {
        "id": case_id, "status": "ok",
        "headline_missing": missing,
        "hard_flags": result["hard_flags"],
        "n_mapped": acc.get("n_mapped", 0), "n_correct": acc.get("n_correct", 0),
        "n_cited": sum(counts.get(k, 0) for k in CITED), "n_supported": counts.get("supported", 0),
    }


# --- producing reports --------------------------------------------------------------------

def save(out: Path, case_id: str, report: str, evidence: list[dict]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{case_id}.md").write_text(report, encoding="utf-8")
    (out / f"{case_id}.evidence.json").write_text(json.dumps({"evidence": evidence}, indent=1), encoding="utf-8")


def run_local(cases: list[dict], out: Path, agent_dir: str, config: str) -> dict[str, str]:
    """Same code path as production: the service's FinanceAgentRunner."""
    from app.runner import FinanceAgentRunner

    runner, errors = FinanceAgentRunner(agent_dir, config), {}
    for c in cases:
        t0 = time.time()
        try:
            r = asyncio.run(runner.run(c["query"], False))
        except Exception as exc:  # noqa: BLE001 - a failed case is a result, not a crash
            errors[c["id"]] = f"agent error ({type(exc).__name__})"
            print(f"[{c['id']}] failed: {type(exc).__name__}", flush=True)
            continue
        save(out, c["id"], r.report_markdown, r.evidence)
        print(f"[{c['id']}] done in {time.time() - t0:.0f} s, {len(r.evidence)} evidence items", flush=True)
    return errors


def _http(method: str, url: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def run_service(cases: list[dict], out: Path, url: str, timeout_s: float = 1500) -> dict[str, str]:
    """Submit every case to a deployed service, then collect the reports.

    The service caches by (query, agent version) for 24 h, so a repeat run on the same version
    re-scores the stored reports instead of producing new ones.
    """
    token = lambda: subprocess.run(["gcloud", "auth", "print-identity-token"],  # noqa: E731
                                   capture_output=True, text=True, check=True).stdout.strip()
    jobs, errors = {}, {}
    for c in cases:
        code, body = _http("POST", f"{url}/reports", token(), {"query": c["query"]})
        if code not in (200, 202):
            errors[c["id"]] = f"POST {code}: {body.get('detail')}"
            continue
        jobs[c["id"]] = body["id"]
        print(f"[{c['id']}] job {body['id']} {'(cached)' if body.get('cached') else ''}", flush=True)
    deadline = time.time() + timeout_s
    while jobs and time.time() < deadline:
        for cid, jid in list(jobs.items()):
            _, job = _http("GET", f"{url}/reports/{jid}", token())
            if job["status"] == "succeeded":
                _, ev = _http("GET", f"{url}/reports/{jid}/evidence", token())
                save(out, cid, job["report_markdown"], ev["evidence"])
                print(f"[{cid}] done", flush=True)
                del jobs[cid]
            elif job["status"] == "failed":
                errors[cid] = job["error"]
                del jobs[cid]
        if jobs:
            time.sleep(20)
    errors.update({cid: "timed out waiting" for cid in jobs})
    return errors


# --- scoring --------------------------------------------------------------------------------

def score(cases: list[dict], reports: Path, errors: dict[str, str]) -> tuple[list[dict], str]:
    from evaluation.finance.suite import aggregate, evaluate_dir, render_markdown

    results = evaluate_dir(reports, cases)
    for r in results:
        if r["id"] in errors:
            r["status"] = errors[r["id"]]
    required = {c["id"]: required_headline(c) for c in cases}
    return [summarize(r, r["id"], required[r["id"]]) for r in results], render_markdown(aggregate(results), results)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agent-dir", default=os.environ.get("AGENT_DIR", "/opt/agent"))
    ap.add_argument("--cases", help="default: <agent-dir>/evaluation/finance/cases/real_cases.json")
    ap.add_argument("--only", nargs="*", help="case ids to run (default: all)")
    ap.add_argument("--run", choices=["none", "local", "service"], default="none")
    ap.add_argument("--url", help="service URL for --run service")
    ap.add_argument("--reports", type=Path, required=True, help="where reports are read (and written by --run)")
    ap.add_argument("--baseline", type=Path, default=HERE / "baseline.json")
    ap.add_argument("--write-baseline", action="store_true", help="save this run as the baseline instead of checking")
    ap.add_argument("--details", type=Path, help="write the agent scorer's full Markdown report here")
    a = ap.parse_args()

    sys.path.insert(0, a.agent_dir)  # evaluation.finance and src.finance live in the agent repo
    from evaluation.finance.suite import load_cases

    cases = load_cases(a.cases or Path(a.agent_dir) / "evaluation/finance/cases/real_cases.json")
    if a.only:
        cases = [c for c in cases if c["id"] in a.only]

    errors: dict[str, str] = {}
    if a.run == "local":
        errors = run_local(cases, a.reports, a.agent_dir,
                           os.environ.get("AGENT_CONFIG", str(Path(a.agent_dir) / "configs/finance.yaml")))
    elif a.run == "service":
        if not a.url:
            ap.error("--run service needs --url")
        errors = run_service(cases, a.reports, a.url.rstrip("/"))

    summaries, details = score(cases, a.reports, errors)
    if a.details:
        a.details.write_text(details, encoding="utf-8")

    if a.write_baseline:
        old = json.loads(a.baseline.read_text()) if a.baseline.exists() else {}
        baseline = {"agent_ref": os.environ.get("AGENT_REF", old.get("agent_ref", "unknown")),
                    "tolerances": old.get("tolerances", {}), "pooled": pooled(summaries), "cases": summaries}
        a.baseline.write_text(json.dumps(baseline, indent=2) + "\n")
        print(f"baseline written: {a.baseline}")
        print(json.dumps(baseline["pooled"], indent=2))
        return 0

    checks = compare(summaries, json.loads(a.baseline.read_text()))
    table = render(checks)
    print(table)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(table + "\n<details><summary>Full scorer report</summary>\n\n" + details + "\n</details>\n")
    return 1 if any(not c.passed for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
