# HTTP API

`POST /api/v1/ask` answers a question in plain English. `POST
/api/v1/query` runs a typed query plan and returns its evidence, with no
model involved. Both check the plan against policy, compile it to SQL or
PromQL, run it read-only and record an audit entry. `metricist ask` and
`metricist query` do the same from the command line.

## Setup

With the demo stack running (`make demo-up`) and a config file such as
[`examples/config.example.yaml`](../examples/config.example.yaml):

```sh
export METRICIST_APP_DB_DSN=postgresql://metricist_ro:changeme-local-only@127.0.0.1:5433/app
metricist db upgrade -c config.yaml
metricist keys create -c config.yaml --name laptop --principal alice
metricist serve -c config.yaml
```

`keys create` prints the key once. Keep it in an environment variable:

```sh
export METRICIST_API_KEY=mtr_...
```

An agent's key names the person it acts for:

```sh
metricist keys create -c config.yaml --name ci-bot \
  --principal ci-bot --kind agent --on-behalf-of alice
```

## Asking a question

Asking needs `llm` and `catalog` in the config. The model picks a metric
from the catalog and fills in a plan; it never writes the query.

```sh
curl -s http://127.0.0.1:8000/api/v1/ask \
  -H "Authorization: Bearer $METRICIST_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"question": "failed logins yesterday by region"}'
```

The response has the answer and everything behind it:

| Field | |
|---|---|
| `status` | `answered`, `insufficient_data`, `needs_clarification`, `needs_definition` or `unsupported` |
| `text` | The answer, or the question back, or why it can't be answered |
| `terms` | For `needs_definition`, the terms no metric covers |
| `chart` | `line`, `bar` or `stat`, with a title and unit, derived from the evidence |
| `written_by` | `model`, or `code` when the model's text failed the numeric check |
| `plan` | The typed plan that ran |
| `definitions` | The metric definitions and versions used |
| `source`, `query` | The source and the exact query that ran |
| `evidence` | The result, as returned by `/api/v1/query` |
| `duration_ms` | Time taken, model calls included |
| `usage` | Tokens used, and the cost if prices are configured |

Only `answered` and `insufficient_data` run a query. From the CLI:

```sh
metricist ask -c config.yaml "failed logins yesterday by region"
```

prints the answer, a table (with a sparkline for values over time), the
source, definition versions, duration and query. `--json` prints the
full response instead.

## Running a plan

Failed logins per day by region, for November:

```sh
curl -s http://127.0.0.1:8000/api/v1/query \
  -H "Authorization: Bearer $METRICIST_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "kind": "postgres",
    "source": "app_db",
    "table": "logins",
    "aggregation": "count",
    "bucket": "day",
    "group_by": ["region"],
    "filters": [{"field": "success", "op": "eq", "value": false}],
    "time_range": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}
  }'
```

p95 request latency for one service over a week:

```sh
curl -s http://127.0.0.1:8000/api/v1/query \
  -H "Authorization: Bearer $METRICIST_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "kind": "prometheus",
    "source": "metrics",
    "metric": "http_request_duration_seconds",
    "function": "quantile",
    "quantile": 0.95,
    "matchers": [{"label": "service", "op": "eq", "value": "api"}],
    "time_range": {"start": "2026-11-24T00:00:00Z", "end": "2026-12-01T00:00:00Z"}
  }'
```

The response is the evidence: the source, the exact query that ran, the
unit, one series per group with timestamped points, and whether the
result was truncated, with caveats saying why.

```json
{
  "source": "metrics",
  "query": "histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service=\"api\"}[1h])))",
  "unit": "seconds",
  "series": [{"labels": {}, "points": [{"timestamp": "2026-11-24T00:00:00Z", "value": 0.2327}]}],
  "truncated": false,
  "caveats": []
}
```

From the CLI, with the plan in a file:

```sh
metricist query -c config.yaml --plan plan.json
```

The full request and response schemas are at `/docs` and
`/openapi.json` on a running server.

## Errors

Errors are JSON: `{"error": "<code>", "message": "<reason>"}`. Messages
never contain hosts, credentials or driver output.

| Status | `error` | When |
|---|---|---|
| 401 | `unauthorized` | The key is missing, unknown or revoked. Checked before anything else. |
| 403 | `rejected` | Policy or the source refused the plan: not allowlisted, a sensitive field, a range or limit too large. |
| 422 | `invalid` | The body isn't a valid plan. |
| 422 | `too_large`, `invalid_plan` | The query would be too expensive, or a value doesn't fit its column. |
| 503 | `unavailable` | The source can't be reached. |
| 504 | `timeout` | The source took longer than the policy timeout. |
| 502 | `planning_failed` | `ask` only: the model's answer wasn't a valid plan, even after one repair. Audited. |
| 502, 429, 504 | `llm_<code>` | `ask` only: the model provider failed, for example `llm_timeout` (504) or `llm_rate_limited` (429). |
| 503 | `not_configured` | `ask` only: the config has no `llm` or no `catalog`. |

Every plan that runs or is rejected is audited, with the definitions it
came from, and so are invalid plans sent to `/api/v1/query` and questions
the model couldn't turn into a plan. A question answered with
`needs_clarification` or another status that runs nothing isn't.
