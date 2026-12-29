# Query API

`POST /api/v1/query` runs a typed query plan and returns its evidence. No
model is involved: you send the plan, Metricist checks it against policy,
compiles it to SQL or PromQL, runs it read-only and records an audit
entry. `metricist query` does the same from the command line.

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

## Examples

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

Every request with a valid key is audited, including rejected and invalid
ones.
