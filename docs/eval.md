# Eval regression in CI

An LLM agent can get worse without any test failing: a new agent version, a prompt change or a
model change can drop a number or cite the wrong source. The eval runs fixed questions through the
agent and checks the reports against SEC data and against the last accepted run.

## What is scored

The cases and the scorer come from the agent repo (`evaluation/finance`), at the commit the
service pins in the Dockerfile (`AGENT_REF`). Three 10-K questions: Apple, Microsoft and JPMorgan, FY2024.

- **Gold values are SEC XBRL numbers**, not LLM output: revenue, net income, diluted EPS and others
  for the fiscal year and the year before.
- **Headline numbers**: did the report state the latest year's revenue, net income and diluted EPS
  correctly?
- **Accuracy**: of the numbers the scorer can map to a (metric, year), the share that match gold.
- **Citation precision**: of the numbers with a citation, the share whose cited source really
  contains the number.
- **Hard flags**: a citation id that does not exist, a number off by 1000x, or a cited source that
  does not contain the number.

## The gate (`eval/gate.py`)

A run is compared with `eval/baseline.json`:

| Check | Rule | Why |
|---|---|---|
| Report produced | every case that had a report still has one | |
| Headline numbers | no case loses one it had, among those its question asks for | they come straight from the XBRL tool, so a miss is a real bug, not noise |
| Hard flags | no case gets a flag type it did not have | |
| Accuracy (pooled) | at most 5 points below baseline | moves a few points between runs of the same agent |
| Citation precision (pooled) | at most 10 points below baseline | same |

Pooled means counts are summed over all cases before dividing, so a case with 40 numbers weighs
more than one with 5. Tolerances live in `baseline.json` under `tolerances`.

## Workflows

| Workflow | When | Cost | What it does |
|---|---|---|---|
| `CI` / Unit tests | every push and PR | free | `pytest` (no network, fake agent) |
| `CI` / Eval (stored reports) | every push and PR | free | re-scores `eval/reports/` (the baseline run) with the scorer at `AGENT_REF`; must match the baseline |
| `CI` / Docker build | every push and PR | free | the image still builds |
| `Eval (live)` | by hand, and PRs that change the `Dockerfile` | Claude calls, about 20 per case | builds the image, runs the cases inside it with the service's own runner, applies the gate |

The live eval needs two repository secrets. Set them yourself; the values are read without echo:

```bash
gh secret set ANTHROPIC_API_KEY   # paste the key, then Enter
gh secret set SEC_USER_AGENT      # e.g. "Your Name you@example.com" (SEC asks for a contact)
```

A separate Anthropic key for CI makes it easy to revoke on its own. Without the secret the live
workflow logs a notice and skips. Pull requests from forks never get secrets.

Run it by hand: Actions → Eval (live) → Run workflow, or

```bash
gh workflow run "Eval (live)"                      # all cases
gh workflow run "Eval (live)" -f cases=aapl-fy2024  # one case
```

## Local runs

```bash
# score stored reports (needs a checkout of the agent repo at AGENT_REF; standard library only)
python -m eval.run_eval --agent-dir ../finance-research-agent --reports eval/reports

# run the cases on the deployed service, using your gcloud identity token
python -m eval.run_eval --agent-dir ../finance-research-agent --run service --url "$URL" --reports out/
```

The deployed service caches reports by (question, agent version) for 24 hours, so repeating a
service run on the same version re-scores stored reports rather than producing new ones.

## Updating the baseline

When a change is meant to improve results, or an agent bump changes them on purpose:

```bash
python -m eval.run_eval --agent-dir ../finance-research-agent --run service --url "$URL" \
  --reports eval/reports --write-baseline
git add eval/baseline.json eval/reports && git commit -m "eval: new baseline for <agent ref>"
```

Commit the reports with the baseline: the offline CI job re-scores exactly those files.

## First baseline (agent `b40017b`, 2026-12-21)

| Case | Headline numbers | Accuracy | Citation precision | Hard flags |
|---|---|---|---|---|
| aapl-fy2024 | 3/3 | 31/47 | 51/66 | unsupported_number |
| msft-fy2024 | 3/3 | 24/26 | 21/26 | unsupported_number |
| jpm-fy2024 | 3/3 | 16/18 | 33/39 | unsupported_number |
| **pooled** | **9/9** | **78.0%** (n=91) | **80.2%** (n=131) | |

Checked by hand, the numbers marked wrong are mostly scorer mistakes: Apple's year-over-year changes
read as the totals, Microsoft's growth percentages read as revenue, and JPMorgan's managed-basis
revenue ($180.6B, a figure the bank reports itself) compared with the reported XBRL total ($177.6B).

### Why only the headline numbers the question asks for

The scorer checks revenue, net income and diluted EPS for every case, but none of the three
questions asks for EPS. The first live CI run failed with "lost eps_diluted" on Apple and JPMorgan:
the baseline run had mentioned EPS in passing, this run did not, and both reports answered the
question. A strict check on something the question does not ask for is a flaky test, so the gate is
strict only on the metrics named in the question (`required_headline` in `eval/run_eval.py`).

## Known limits

- **Three cases.** Enough to catch a broken tool or a lost number, not to measure small changes.
  Pooled accuracy over three reports moves by several points between runs of the same agent.
- **The scorer under-counts accuracy.** Mapping a number to (metric, year) is heuristic. A
  year-over-year change ("revenue up $7,750 million") or a segment figure (Apple's Products revenue)
  can be read as the total and marked wrong. The absolute accuracy is therefore lower than the real
  one; the gate compares runs scored the same way, so the comparison still holds.
- **Gold shares code with the agent.** It is built with the same XBRL period selection the agent's
  tool uses, so it proves the report copied the filing data faithfully, not that period selection is
  right. The agent repo checks that part with a hand-checked fixture.
