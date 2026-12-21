"""Regression gate: compare one eval run with the committed baseline.

Works on per-case summaries (plain dicts), so it has no dependency on the agent and is unit tested
on its own. A summary looks like:

    {"id": "aapl-fy2024", "status": "ok", "headline_missing": ["eps_diluted"],
     "hard_flags": ["dangling_citation"], "n_mapped": 12, "n_correct": 11,
     "n_cited": 20, "n_supported": 19}

Two kinds of checks, because LLM output varies from run to run:

* Strict, per case. Headline numbers (revenue, net income, diluted EPS for the latest year) come
  straight from the SEC XBRL tool, so a correct run always gets them; losing one the baseline had is
  a real regression. Same for a new hard flag (a citation id that does not exist, a number off by
  1000x, a cited source that does not contain the number), and for a case that stops producing a report.
* With a tolerance, pooled over all cases. Accuracy of mapped numbers and citation precision move a
  few points between runs of the same agent, so they fail only when they drop by more than the
  tolerance stored in the baseline.
"""
from __future__ import annotations

from dataclasses import dataclass

DEFAULT_TOLERANCES = {"accuracy": 0.05, "citation_precision": 0.10}


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


def _rate(num: int, den: int) -> float | None:
    return num / den if den else None


def pooled(cases: list[dict]) -> dict:
    ok = [c for c in cases if c.get("status") == "ok"]
    mapped, correct = sum(c["n_mapped"] for c in ok), sum(c["n_correct"] for c in ok)
    cited, supported = sum(c["n_cited"] for c in ok), sum(c["n_supported"] for c in ok)
    return {"accuracy": _rate(correct, mapped), "n_mapped": mapped,
            "citation_precision": _rate(supported, cited), "n_cited": cited}


def compare(run: list[dict], baseline: dict) -> list[Check]:
    """Return every check, passed or not. The run regresses if any check failed."""
    tol = {**DEFAULT_TOLERANCES, **baseline.get("tolerances", {})}
    base_cases = {c["id"]: c for c in baseline["cases"]}
    run_cases = {c["id"]: c for c in run}
    checks: list[Check] = []

    for cid, base in base_cases.items():
        cur = run_cases.get(cid)
        if cur is None or cur.get("status") != "ok":
            status = "not run" if cur is None else cur.get("status")
            checks.append(Check(f"{cid}: report", base.get("status") != "ok", f"no report ({status})"))
            continue
        checks.append(Check(f"{cid}: report", True, "report produced"))

        lost = sorted(set(cur["headline_missing"]) - set(base["headline_missing"]))
        checks.append(Check(f"{cid}: headline numbers", not lost,
                            f"lost {', '.join(lost)}" if lost else
                            f"missing {cur['headline_missing'] or 'none'} (baseline: {base['headline_missing'] or 'none'})"))

        new_flags = sorted(set(cur["hard_flags"]) - set(base["hard_flags"]))
        checks.append(Check(f"{cid}: hard flags", not new_flags,
                            f"new {', '.join(new_flags)}" if new_flags else f"{cur['hard_flags'] or 'none'}"))

    now, then = pooled(run), pooled(baseline["cases"])
    for metric, n_key in (("accuracy", "n_mapped"), ("citation_precision", "n_cited")):
        a, b = now[metric], then[metric]
        if b is None:
            checks.append(Check(metric, True, "no baseline value"))
        elif a is None:
            checks.append(Check(metric, False, f"no {n_key} in this run (baseline {b:.1%})"))
        else:
            floor = b - tol[metric]
            checks.append(Check(metric, a >= floor,
                                f"{a:.1%} (n={now[n_key]}) vs baseline {b:.1%}, floor {floor:.1%}"))
    return checks


def render(checks: list[Check], title: str = "Eval regression check") -> str:
    failed = [c for c in checks if not c.passed]
    head = f"**{'FAILED' if failed else 'PASSED'}**: {len(checks) - len(failed)}/{len(checks)} checks passed"
    lines = [f"## {title}", "", head, "", "| | check | result |", "|---|---|---|"]
    lines += [f"| {'✅' if c.passed else '❌'} | {c.name} | {c.detail} |" for c in checks]
    return "\n".join(lines) + "\n"
