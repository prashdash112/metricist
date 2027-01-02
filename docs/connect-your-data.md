# Connect your own data

The demo runs on databases inside Docker, but Metricist doesn't depend on
them. It reads whatever sources your config file lists. This guide takes
you from an existing Postgres database or Prometheus server to a first
answer.

You need:

- Metricist installed (`pip install metricist`, Python 3.14) or the
  container image (see [Run it in a container](#run-it-in-a-container)).
- A Postgres database, a Prometheus server, or both, reachable from where
  Metricist runs.
- An API key for Anthropic or OpenAI, for questions in plain English.
  Typed queries (`metricist query`) work without one.

There are four files in the end: `config.yaml` (where the data is and
what may be queried), `catalog.yaml` (the metrics people can ask about),
`metricist.db` (API keys and the audit log, created for you) and your
environment variables for secrets.

## 1. Create a read-only Postgres role

Metricist only reads. Give it a role that can only read the tables you
want to expose:

```sql
CREATE ROLE metricist_ro LOGIN PASSWORD 'changeme-local-only';
GRANT CONNECT ON DATABASE shop TO metricist_ro;
GRANT USAGE ON SCHEMA public TO metricist_ro;
GRANT SELECT ON public.orders, public.signups TO metricist_ro;
```

Metricist also opens every session read-only and sets a statement
timeout, so even a role that could write can't write through Metricist.
The read-only role is a second safeguard.

Prometheus needs nothing extra: its query API is read-only.

## 2. Write config.yaml

The config says where each source is and which tables, columns, metrics
and labels may be queried. Anything not listed is denied.

```yaml
version: 1

sources:
  - name: shop_db
    kind: postgres
    dsn: ${SHOP_DB_DSN}
    tables:
      - name: orders                # or schema.table; unqualified means public
        time_column: created_at     # every query filters on this
        columns:
          - created_at
          - status
          - country
          - amount
      - name: signups
        time_column: created_at
        columns:
          - created_at
          - plan
          - country
          - name: email
            sensitive: true         # never sent to the model or grouped by

  - name: metrics
    kind: prometheus
    url: http://prometheus.internal:9090
    scrape_interval_seconds: 30     # match your Prometheus scrape interval
    metrics:
      - name: http_requests_total
        labels: [service, method, status]
      - name: http_request_duration_seconds   # a histogram
        labels: [service]

catalog:
  path: catalog.yaml                # relative to this file

store:
  path: metricist.db                # SQLite, relative to this file

planner:
  timezone: UTC                     # what "yesterday" means

llm:
  provider: anthropic               # or openai
  model: your-model-id
  api_key: ${METRICIST_LLM_API_KEY}
```

Some rules the config enforces:

- **Secrets must be `${ENV_VAR}` references.** A literal password in the
  file is rejected, so the file is safe to commit or share.
- **Unknown keys are rejected**, so a typo fails loudly instead of being
  ignored.
- **Every queried table needs a `time_column`**, and it must be one of
  the listed columns. Every query covers a time range, so a table
  without one is refused.
- **Prometheus metrics are listed by their base name.** For a histogram,
  list `http_request_duration_seconds`, not the `_bucket` series.

Limits on every query (90 days, 10,000 rows, 500 series, 30 seconds by
default) and `max_cost` for expensive Postgres queries are described in
[config.example.yaml](../examples/config.example.yaml).

## 3. Write catalog.yaml

The config says what *may* be queried. The catalog says what the metrics
*mean*, so "failed orders" is the same query for every person and agent.
The model picks a metric from the catalog; it never writes SQL or PromQL.

```yaml
version: 1
metrics:
  - name: failed_orders
    version: 1
    description: Orders that failed at payment.
    unit: count
    synonyms: [payment failures, failed payments]
    dimensions: [country]
    plan:
      kind: postgres
      source: shop_db
      table: orders
      aggregation: count
      filters:
        - {field: status, op: eq, value: failed}

  - name: revenue
    version: 1
    description: Total value of completed orders.
    unit: USD
    dimensions: [country]
    plan:
      kind: postgres
      source: shop_db
      table: orders
      aggregation: sum
      column: amount
      filters:
        - {field: status, op: eq, value: completed}

  - name: server_errors
    version: 1
    description: HTTP requests that ended in a 5xx error.
    unit: count
    synonyms: [5xx]
    dimensions: [service, method]
    plan:
      kind: prometheus
      source: metrics
      metric: http_requests_total
      function: increase
      matchers:
        - {label: status, op: in, value: ["500", "502", "503", "504"]}

  - name: p95_latency
    version: 1
    description: 95th percentile request latency.
    unit: seconds
    synonyms: [latency, response time]
    dimensions: [service]
    plan:
      kind: prometheus
      source: metrics
      metric: http_request_duration_seconds
      function: quantile
      quantile: 0.95
```

What a metric's `plan` can use:

| Source | Field | Values |
|---|---|---|
| Postgres | `aggregation` | `count`, `count_distinct`, `sum`, `avg`, `min`, `max`, `percentile` (with `percentile: 0.95`) |
| Postgres | `column` | needed by everything except `count` |
| Postgres | `filters` ops | `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in` |
| Prometheus | `function` | `value`, `rate`, `increase`, `quantile` (with `quantile: 0.95`) |
| Prometheus | `matchers` ops | `eq`, `neq`, `in`, `not_in` |

A question adds the time range, a group-by from `dimensions` and filters
on them. Every table, column, metric and label a definition uses must be
allowed in the config, and no description or synonym may name a
sensitive field.

When you change what a metric means, raise its `version`. Answers cite
the name and version they were built from.

## 4. Check and start

```sh
export SHOP_DB_DSN='postgresql://metricist_ro:...@db.internal:5432/shop'
export METRICIST_LLM_API_KEY=...

metricist check-config config.yaml
```

`check-config` validates both files and checks the catalog against the
config. It prints each source and the number of metrics when they're
fine, and names every problem when they're not. It doesn't connect to
anything.

Then create the app database and a key, and ask:

```sh
metricist db upgrade -c config.yaml
metricist keys create -c config.yaml --name me --principal me
export METRICIST_API_KEY=mtr_...        # printed once by the command above

metricist ask -c config.yaml "failed orders yesterday by country"
```

For the HTTP API and MCP, run `metricist serve -c config.yaml` and see
[api.md](api.md) and [mcp.md](mcp.md). At startup the server asks
Prometheus which of the configured metrics and labels exist and logs a
warning for any that don't; those can't be queried until they have data.
`GET /readyz` reports whether the app database and sources are
reachable.

## Run it in a container

Inside a container, `localhost` is the container, not your machine. Use
the database's real host name, or `host.docker.internal` for a database
running on your own machine (Docker Desktop).

Keep the config and catalog in one folder and mount it. Put the app
database on the writable `/data` volume by setting `store.path` to
`/data/metricist.db`. The server won't start until the app database is
up to date, so run `db upgrade` and create a key first. Every command
loads the config, so each one needs the environment variables it
references:

```sh
docker run --rm -v "$PWD:/config:ro" -v metricist-data:/data \
  -e METRICIST_CONFIG=/config/config.yaml -e SHOP_DB_DSN -e METRICIST_LLM_API_KEY \
  ghcr.io/prashdash112/metricist:v0.1.1 db upgrade
docker run --rm -v "$PWD:/config:ro" -v metricist-data:/data \
  -e METRICIST_CONFIG=/config/config.yaml -e SHOP_DB_DSN -e METRICIST_LLM_API_KEY \
  ghcr.io/prashdash112/metricist:v0.1.1 keys create --name me --principal me

docker run -d --name metricist -p 127.0.0.1:8000:8000 \
  -v "$PWD:/config:ro" -v metricist-data:/data \
  -e METRICIST_CONFIG=/config/config.yaml \
  -e SHOP_DB_DSN -e METRICIST_LLM_API_KEY \
  ghcr.io/prashdash112/metricist:v0.1.1
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `environment variable X is not set or empty` | The variable isn't exported in this terminal. Each terminal needs its own `export`. |
| `No metric in the catalog covers: ...` | No catalog metric matches the question. Add a definition or a synonym. |
| `insufficient data` | The query ran but found nothing in that time range. Check `time_column` and that the table has recent rows. |
| `the app database isn't up to date` | Run `metricist db upgrade`, then start the server again. |
| Warning `configured metric has no series` at startup | Prometheus has no data for that metric name, or it's a histogram listed with `_bucket`. |
| `/readyz` not ready | A source is unreachable from where Metricist runs. In a container, check the host name. |

## Not supported yet

- Prometheus servers that need a login, a bearer token or custom
  headers. The Prometheus source takes only a URL.
- Elasticsearch. It's on the [roadmap](ROADMAP.md).
