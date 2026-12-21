"""The eval regression gate and the summary it reads."""
from __future__ import annotations

import copy

from eval.gate import compare, pooled, render
from eval.run_eval import required_headline, summarize


def case(cid="aapl", **kw):
    c = {"id": cid, "status": "ok", "headline_missing": [], "hard_flags": [],
         "n_mapped": 20, "n_correct": 19, "n_cited": 30, "n_supported": 28}
    c.update(kw)
    return c


def baseline(*cases, **tol):
    return {"cases": list(cases), "tolerances": tol}


def failed(checks):
    return sorted(c.name for c in checks if not c.passed)


def test_identical_run_passes():
    base = baseline(case("aapl"), case("msft"))
    checks = compare(copy.deepcopy(base["cases"]), base)
    assert failed(checks) == []
    assert "PASSED" in render(checks)


def test_losing_a_headline_number_fails_but_an_already_missing_one_does_not():
    base = baseline(case("aapl", headline_missing=["eps_diluted"]))
    assert failed(compare([case("aapl", headline_missing=["eps_diluted"])], base)) == []
    checks = compare([case("aapl", headline_missing=["eps_diluted", "revenue"])], base)
    assert failed(checks) == ["aapl: headline numbers"]
    assert "lost revenue" in render(checks)


def test_gaining_a_headline_number_passes():
    base = baseline(case("aapl", headline_missing=["eps_diluted"]))
    assert failed(compare([case("aapl")], base)) == []


def test_new_hard_flag_fails():
    base = baseline(case("aapl", hard_flags=["unsupported_number"]))
    assert failed(compare([case("aapl", hard_flags=["unsupported_number"])], base)) == []
    assert failed(compare([case("aapl", hard_flags=["scale_error"])], base)) == ["aapl: hard flags"]


def test_missing_or_failed_case_fails():
    base = baseline(case("aapl"), case("msft"))
    assert failed(compare([case("aapl")], base)) == ["msft: report"]
    assert failed(compare([case("aapl"), {"id": "msft", "status": "agent error (ValueError)"}], base)) == ["msft: report"]


def test_case_that_failed_in_baseline_too_is_not_a_regression():
    base = baseline(case("aapl"), {"id": "jpm", "status": "missing_report"})
    assert failed(compare([case("aapl"), {"id": "jpm", "status": "missing_report"}], base)) == []


def test_pooled_metrics_use_tolerance():
    base = baseline(case("a", n_mapped=100, n_correct=95), case("b", n_mapped=100, n_correct=95))  # 95%
    within = [case("a", n_mapped=100, n_correct=91), case("b", n_mapped=100, n_correct=91)]      # 91%, floor 90%
    below = [case("a", n_mapped=100, n_correct=89), case("b", n_mapped=100, n_correct=89)]       # 89%
    assert failed(compare(within, base)) == []
    assert failed(compare(below, base)) == ["accuracy"]
    assert failed(compare(below, {**base, "tolerances": {"accuracy": 0.10}})) == []


def test_pooling_weights_by_count_not_by_case():
    p = pooled([case("a", n_mapped=10, n_correct=10), case("b", n_mapped=90, n_correct=45), {"id": "c", "status": "x"}])
    assert p["accuracy"] == 0.55 and p["n_mapped"] == 100


def test_citation_precision_drop_fails():
    base = baseline(case("a", n_cited=100, n_supported=95))
    assert failed(compare([case("a", n_cited=100, n_supported=80)], base)) == ["citation_precision"]


def test_run_with_no_mapped_numbers_fails_accuracy():
    base = baseline(case("a"))
    assert "accuracy" in failed(compare([case("a", n_mapped=0, n_correct=0)], base))


def test_summarize_scorer_output():
    result = {"status": "ok", "hard_flags": ["dangling_citation"],
              "citation": {"counts": {"supported": 7, "unsupported": 1, "dangling": 1, "uncited_grounded": 4}},
              "accuracy": {"headline_missing": ["eps_diluted"], "n_mapped": 9, "n_correct": 8}}
    assert summarize(result, "aapl") == {
        "id": "aapl", "status": "ok", "headline_missing": ["eps_diluted"], "hard_flags": ["dangling_citation"],
        "n_mapped": 9, "n_correct": 8, "n_cited": 9, "n_supported": 7}
    assert summarize({"status": "missing_report"}, "jpm") == {"id": "jpm", "status": "missing_report"}


def test_only_headline_metrics_the_question_asks_for_are_required():
    asks = lambda q: required_headline({"query": q, "headline": ["revenue", "net_income", "eps_diluted"]})  # noqa: E731
    assert asks("Apple FY2024 10-K: revenue, net income, operating cash flow") == ["revenue", "net_income"]
    assert asks("JPMorgan Chase FY2024 10-K: total net revenue, net income, total deposits") == ["revenue", "net_income"]
    assert asks("Compare Apple revenue, net income and diluted EPS") == ["revenue", "net_income", "eps_diluted"]
    assert asks("Earnings per share trend") == ["eps_diluted"]


def test_unrequested_headline_metric_is_not_counted_as_missing():
    result = {"status": "ok", "hard_flags": [], "citation": {"counts": {}},
              "accuracy": {"headline_missing": ["eps_diluted"], "n_mapped": 1, "n_correct": 1}}
    assert summarize(result, "aapl", required=["revenue", "net_income"])["headline_missing"] == []
    assert summarize(result, "aapl", required=["revenue", "eps_diluted"])["headline_missing"] == ["eps_diluted"]
    assert summarize(result, "aapl")["headline_missing"] == ["eps_diluted"]  # no case info: count everything
