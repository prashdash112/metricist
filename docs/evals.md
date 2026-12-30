# Evals

25 golden questions in
[`backend/tests/evals/golden.yaml`](../backend/tests/evals/golden.yaml)
check the path from a question to a number on the demo data. Each case
gives the question, what a correct plan looks like (status, metric,
group-bys, filters, bucket and a named time range) and, for plans, a
reference SQL or PromQL query written by hand and run directly on the
demo databases.

Two scores:

- **Plan validity:** the share of cases where the planner's result has
  the expected status and, for plans, the expected metric, group-bys,
  filters, bucket and time range.
- **Result match:** the share of cases with a reference where the plan
  ran through policy and its evidence equals the reference result, point
  for point.

The clock is the demo anchor (midnight UTC), so "yesterday" is the last
full day of demo data.

## Running

```sh
make demo-up
make eval        # fake model; runs in CI
make eval-live   # a real model; costs money
```

With the fake model, each case's model answer is built from the case's
expectations, so the scores measure everything around the model:
catalog selection, the planner's checks, policy, the compilers and
result handling. A change that stops a metric from being offered for a
question, or changes what a query returns, lowers them.

`make eval-live` sends the questions to a real model instead. It needs
`METRICIST_EVAL_MODEL` and `METRICIST_LLM_API_KEY`, and
`METRICIST_EVAL_PROVIDER` (`anthropic`, the default, or `openai`).

## Baseline

CI fails if a score drops below
[`baseline.json`](../backend/tests/evals/baseline.json).

| Model | Plan validity | Result match | Recorded |
|---|---|---|---|
| fake | 1.00 (25/25) | 1.00 (22/22) | 2026-12-30 |
| live | not recorded yet | not recorded yet | |

The live baseline is 0 until the first live run is recorded, so
`make eval-live` reports scores without failing.
