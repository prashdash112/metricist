# Architecture

Status: design for v0.2. Metricist is pre-alpha, so most of this isn't
built yet. This file is updated as the code lands; when they disagree,
the code wins and this file gets fixed.

## Request flow

1. A client (CLI, web UI, HTTP API or MCP) sends a question with its API
   key, and optionally a conversation or dashboard ID for follow-ups.
2. The key resolves to a principal: a human, or an agent acting on behalf
   of a human. The principal's policy decides which sources, metrics and
   dimensions it can see.
3. The catalog builder picks the relevant, allowed metric definitions.
   This is the only schema context the model sees.
4. The planner (LLM, structured output) returns a typed `QueryPlan`, or one
   of three statuses. For a follow-up it gets the previous plans from the
   conversation and returns a revised plan rather than starting over. The
   statuses are `needs_clarification`, `needs_definition` or
   `unsupported`.
5. The policy layer validates the plan: source, metric, fields, time range,
   limits, budget.
6. The connector compiles the validated plan into native SQL or PromQL and
   runs it read-only, with a timeout and limits.
7. Results are normalized into `Evidence`.
8. Chart specs are derived from evidence in code, not by the model.
9. The answer writer summarizes the evidence. Numbers in the text are
   checked against the evidence before returning.
10. The plan, principal, definition versions, source, duration and status
    are written to the audit log.

## What the model sees

- The question, the current time and the time zone.
- For follow-ups: the last few plans in the conversation and short
  summaries of their evidence.
- Allowed metric definitions: name, description, unit, dimensions.
- Aggregated query results, for answer writing.
- Never credentials, connection strings, raw rows from sensitive fields,
  or anything a principal isn't allowed to query.

## Conversation context

Follow-ups work by carrying plans forward, not chat transcripts.

- A `Conversation` holds an ordered list of `Turn`s. Each turn stores the
  question, the resulting plans, the resolved time range and filters, the
  definition versions used, and a short summary of the evidence (numbers
  and labels only, never raw rows).
- The planner sees the last 5 turns at most (configurable) and returns a
  revised plan: change the time range, add a group-by, swap the metric,
  add a filter. Policy validates the revised plan from scratch; nothing
  is trusted because an earlier turn was allowed.
- A conversation belongs to one principal and can't be continued by
  another. Conversations expire on the same TTL rules as dashboards.
- A dashboard can be the target of a follow-up. The planner then returns
  edits (add, remove or change panels, change shared filters), which are
  validated panel by panel.
- MCP clients keep their own history; `ask` accepts an optional
  `conversation_id` for clients that want server-side context.

## Core objects

`Principal`, `ApiKey`, `Source`, `MetricDefinition` (versioned),
`QueryPlan`, `Evidence`, `ChartSpec`, `Panel`, `Dashboard`, `Conversation`,
`Turn`, `AuditRecord`.

They live in `metricist.domain` as immutable Pydantic models that reject
unknown fields. A `QueryPlan` is either a Postgres or a Prometheus plan,
chosen by its `kind`, with aggregations from a closed list and hard
ceilings on limits, filters and group-bys; config can only set lower
limits.

## Import rules

- `domain/` imports only the standard library, Pydantic and other
  `domain` modules. No SQLAlchemy, HTTP clients, LLM SDKs, FastAPI or
  `metricist.config`. A unit test enforces this.
- Every other package may import `domain`; `domain` imports nothing from
  them.
- Vendor libraries stay at the edges: database and HTTP clients in
  `connectors/`, LLM SDKs in `llm/providers/`, the app database in
  `store/`, FastAPI in `api/`.

## Connector contract

Each connector implements:

- `capabilities()`
- `health()`
- `discover()`: approved tables/columns or metric names/labels
- `compile(plan) -> NativeQuery`: pure, unit-testable
- `execute(native_query, ctx) -> Evidence`
- `explain(native_query)`: the human-readable query string shown to users
- `close()`: releases pooled connections and clients

Discovery also names each table's time column, which time-series plans
filter on.

Connection details come from server config only. The plan can never name a
host, database, index, table or credential that config didn't already
allow.

`compile` rejects a plan for another source or kind, or one that names
anything outside the allowlist, with `InvalidPlan`. Sensitive fields may
only be counted distinct; grouping, filtering or aggregating them any
other way raises `AccessDenied`. Results over the row cap come back
truncated, with a caveat saying so.

Connectors raise only typed errors from `connectors/errors.py`:
`ConnectorTimeout`, `ConnectorUnavailable`, `InvalidPlan`, `AccessDenied`
and `ResultTooLarge`. Each has a stable `code` for the API to map, and a
message that never contains hosts, credentials or driver output.

Every connector passes the shared suite in `tests/contract/`. A fake
in-memory connector passes it too and stands in for real sources in unit
tests.

## Policy and the query path

`policy.validate(plan, principal)` (`policy/engine.py`) decides whether a
plan may run, from the server config alone: the source exists and has the
plan's kind, the table or metric and every field are allowlisted,
sensitive fields are only counted distinct, Postgres tables have a time
column, the range is within `max_time_range_days`, and the plan's limit
is within `max_rows` (SQL) or `max_series` (Prometheus). It returns the
execution limits, or a `PolicyViolation` with a reason safe to show.
Per-principal rules come later.

`app/query.py` is the only path from a request to a connector: policy,
then compile and execute, then an audit record. Rejections by policy or
by the source are recorded as `rejected`, source failures as `error`. A
test keeps API, CLI and MCP code from importing connectors, so nothing can
skip this path. See [`threat-model.md`](threat-model.md).

## Metric catalog

Metric definitions live in a YAML file (`catalog.path` in config; see
[`examples/catalog.example.yaml`](../examples/catalog.example.yaml)). Each
has a name, version, description, unit, synonyms, the dimensions it can be
split or filtered by, and a plan template: the fixed part of its query
(table or metric, aggregation or function, fixed filters). A question adds
the time range, a group-by and filters.

- **Loading** (`catalog/loader.py`) checks every definition against
  config through policy: the template, and the template grouped by each
  dimension, must be allowed. A dimension can't be sensitive, and no
  name, description or synonym may name a sensitive field. Every problem
  is reported at once, and `metricist check-config` runs the same check.
- **Selection** (`catalog/context.py`) is deterministic. Words from the
  question (lower-cased, plurals folded, common words dropped) are matched
  against each definition: a hit on the name or a synonym scores 3, one in
  the description or dimensions 1. The top 8 by score, ties by name, are
  chosen; a question that matches nothing chooses nothing.
- **Rendering** gives the model each chosen definition's name, version,
  description, unit and dimensions, and nothing else: no source, table,
  column or metric names. At render time a dimension that config doesn't
  allow, or marks sensitive, is dropped, and a definition whose text names
  a sensitive field is left out, even if it somehow got past the loader.

## Model providers

`llm/` holds a small `LLMProvider` interface: a system prompt and a prompt
in, output validated against a Pydantic schema out, with the provider,
model and token counts (and cost, when prices are configured). Providers
only send text and return text; validation happens once, in the base
class, so invalid output is always `LLMInvalidOutput`.

- **Anthropic** (official `anthropic` SDK) asks for JSON with
  `output_config.format`; **OpenAI** (official `openai` SDK, Responses
  API) with a `json_schema` text format. Both treat a refusal as
  `LLMRejected` and a cut-off answer as `LLMInvalidOutput`.
- **Fake** answers from a JSON fixture file: the first entry whose
  `match` text is in the prompt returns its `output`, `raw` text or
  `error`. Unit tests and demo mode use it.
- Timeouts come from `llm.timeout_seconds`. The SDKs retry connection
  errors, 408, 409, 429 and 5xx twice with backoff, and nothing else.
- Errors are typed (`timeout`, `unavailable`, `rate_limited`, `auth`,
  `rejected`, `invalid_output`) with fixed messages; keys, vendor error
  bodies and model output never appear in them.
- Unit tests block network connections, so nothing in the default test
  run can reach a model.

## Planner

`llm/planner.py` turns a question into a `QueryPlan`. The model never
writes a query: it picks one of the metrics the catalog offered for this
question and says how to slice it, as JSON with a `status`:

- `plan`: the metric, `start` and `end` with a time zone offset,
  `group_by`, `filters` (dimension, op, value) and an optional `bucket`;
- `needs_clarification` with a `question` for the user;
- `needs_definition` with the `terms` no metric covers;
- `unsupported` with a `reason`, for example comparing two periods.

Code builds the plan from the metric's template and checks the rest: the
metric must be one that was offered, group-bys and filters must be among
its allowed dimensions, times need an offset and are converted to UTC,
Prometheus metrics take no bucket and only equality filters, and the
result must pass the plan model's own validation. Policy then checks the
plan again before it runs.

- The system prompt (`llm/prompts/planner_v1.md`, versioned with each
  result) gives the current time in `planner.timezone`, from an injected
  clock, and the rules for "yesterday", "last week" or "4 to 5pm".
- The question is fenced in the prompt as data. If no catalog metric
  matches it, the planner answers `needs_definition` without calling the
  model at all.
- An answer that fails the schema or these checks gets one repair
  request listing the problems. If the second answer fails too, the
  result is `PlanningFailed`: invalid output never becomes a plan.
- Token use is summed across both attempts.

## Answers and charts

`llm/writer.py` turns evidence into a short answer, and
`answers/charts.py` picks how to draw it. Both work from `Evidence` only.

- The chart comes from the shape of the evidence, by fixed rules: values
  over time are a line chart, one value per group is a bar chart and a
  single value is a stat. The model never chooses a chart or produces
  chart data.
- Empty evidence, or evidence whose values are all empty, never reaches
  the model. The answer is "insufficient data" for the metric and range,
  and says that this doesn't mean nothing happened.
- The writer is shown the question and a text summary of the evidence
  (`answers/summary.py`): the metric, unit, time range and, per series,
  the value or the first, last, minimum, maximum and average, with
  totals for counts. These are computed in code so the model can quote
  them instead of doing arithmetic. Queries, sources and rows don't go
  in. Both parts are fenced as data.
- The numeric check (`answers/numbers.py`) finds every number in the
  answer and requires one of the numbers the writer was shown to round
  to it at the precision it was written with. An answer that fails gets
  one repair request naming the numbers; if it fails again, or the
  model errors, the answer is the evidence summary itself, marked
  `written_by: code`.
- The check can't see numbers written as words, and a small number can
  pass by matching a date or time in the summary. A number in a label
  value counts as evidence.

## Safety rules by backend

**Postgres**
- Read-only role, and the connector also sets
  `default_transaction_read_only = on` and a 30 second
  `statement_timeout` on every pooled connection, so a role that could
  write still can't.
- Each query runs in its own transaction with `statement_timeout` set to
  the caller's limit, never above that ceiling.
- Discovery lists only configured tables and columns that exist and the
  role can read. Unqualified table names are in the `public` schema.
- Driver errors become typed errors; only the SQLSTATE code is logged.
- SQL is compiled with SQLAlchemy Core from the plan, with bound
  parameters only.
- Each plan becomes one `SELECT`: the aggregation (`count`,
  `count(DISTINCT)`, `sum`, `avg`, `min`, `max` or `percentile_cont`), an
  optional time bucket (`date_trunc`, or `time_bucket` when TimescaleDB
  is installed), the group-by columns, the time range on the table's time
  column, and the filters joined with `AND`. Only names from the
  allowlist and fixed keywords appear in the SQL text.
- Bucketed results are ordered by time. Grouped results without a bucket
  are ordered by value, largest first, so the plan's `limit` gives the
  top N.
- Every query filters on the table's time column; a table without one
  can't be queried. Ranges longer than `policy.max_time_range_days` are
  rejected at compile time. Group-by columns can't be named `bucket` or
  `value`, which are the output columns.
- At most the smaller of the plan's `limit` and the caller's row cap comes
  back. One extra row is fetched, and if it arrives the evidence is
  marked truncated with a caveat.
- Before running, `EXPLAIN` checks the planner's cost estimate; above the
  source's `max_cost` the query is refused with `ResultTooLarge`.
- A filter value the column's type can't hold is `InvalidPlan`.
- Each set of group values becomes one evidence series; buckets become
  point timestamps.

**Prometheus**
- One pooled HTTP client per source, with a 5 second connect and 30
  second read timeout. Queries also send Prometheus's own `timeout`, so
  the server stops when the client would give up. Redirects aren't
  followed.
- Health is `/-/ready`. Discovery asks `/api/v1/labels` for each
  configured metric and keeps only metrics with series and labels that
  exist; `__name__` and `le` are never offered. A metric stored as
  `<name>_bucket` series is recorded as a histogram.
- Errors are typed from the HTTP status and Prometheus's `errorType`.
  Messages never include the URL, which may carry credentials, and the
  logs keep the status and error type, not Prometheus's text, which can
  echo the query.
- PromQL is built from the plan, never taken from the model. `value`
  sums the series, `rate` and `increase` sum the function over a window,
  and `quantile` is `histogram_quantile` over the summed `_bucket` rates.
  `rate` on a histogram uses its `_count` series; `value` on a histogram
  and `quantile` on anything else are `InvalidPlan`. Group-by labels
  become `sum by (...)`.
- Label matchers are allowlisted. Every value is written as an escaped
  PromQL string, and `in` and `not_in` values are regex-escaped first, so
  `.*` matches only the text `.*`.
- The step is the smallest of 1m, 5m, 15m, 30m, 1h, 3h, 6h, 12h, 1d and
  1w that keeps each series at 300 points or fewer, and never below the
  source's `scrape_interval_seconds`. `rate` windows are the larger of the
  step and four scrape intervals, so every window holds enough samples.
- Ranges longer than `policy.max_time_range_days` are rejected at compile
  time.
- Responses are read in chunks and abandoned past 32 MB with
  `ResultTooLarge`.
- Series are ranked by average value, largest first. At most the smaller
  of the plan's `limit` and `policy.max_series` are kept, and whole
  series are kept only while their points fit the caller's row cap.
  Anything dropped marks the evidence truncated, with a caveat saying how
  much is shown.
- NaN and infinite values (steps with no observations) become empty
  points, with a caveat.
- Units come from the metric name's suffix (`_seconds`, `_bytes`,
  `_ratio` and so on). `rate` gives `<unit>/s`, or `per second` for
  plain counters and histogram observations.

**Elasticsearch**
- Aggregations only: count, terms top-N and date histogram.
- Indices and fields are allowlisted.
- No scripts and no raw hits by default.
- Bucket and size limits on every query.

**Everywhere**
- Results and documents are untrusted input. Text inside a log line or a
  column value is data, never an instruction.
- Secrets are redacted from logs, errors and traces.

## Operations

**Config.** One YAML file, documented in
[`examples/config.example.yaml`](../examples/config.example.yaml) and
validated with `metricist check-config`. It lists sources with their
allowlisted tables, columns, metrics and labels (any of which can be
marked `sensitive: true`), the catalog path, policy limits and LLM
settings. Unknown keys are errors. Secrets must be `${ENV_VAR}`
references, resolved at load time and held as values that print as
`**********`. Error messages name the setting's location, never its
value.

**App database.** Holds API keys and the audit log. SQLite by default
(`store.path`, next to the config file), or Postgres via `store.url`.
`metricist db upgrade` creates or updates the tables with the migrations
shipped in `store/migrations`; other commands refuse to run against a
database that isn't up to date, rather than migrating it implicitly.

**API keys.** `metricist keys create|list|revoke`. A key looks like
`mtr_<id>_<secret>` and is printed once, at creation. Only its SHA-256 is
stored, plus a short prefix so keys can be told apart; a key is a long
random string, so a slow password hash isn't needed. Each key belongs to
a `human` or an `agent` principal. Agent keys must name the human they act
for (`on_behalf_of`); the principal model enforces this before writing,
and a check constraint enforces it in the database. Revoked keys stop
authenticating at once and stay listed.

**Query API.** `POST /api/v1/query` and `metricist query --plan` run a
typed plan with no model involved. Both authenticate with an API key (a
bearer token, or `METRICIST_API_KEY` for the CLI) before anything else,
so unauthenticated callers can't even learn what a valid plan looks
like. `metricist serve --config` opens the sources and the app database
on startup, and `/readyz` then also checks each of them. Examples and
error codes are in [`api.md`](api.md).

**Ask API.** `POST /api/v1/ask` and `metricist ask` run the whole flow
in `app/ask.py`: planner, then the same query service as `/query`, then
the answer writer. The plan runs with the principal of the key, and its
audit record names the definition it came from. A question the model
can't turn into a plan is audited as rejected with no plan; one that
comes back as `needs_clarification`, `needs_definition` or `unsupported`
runs nothing. The response carries the plan, query, source, definition
versions, duration and token use alongside the answer.

**MCP server.** `metricist mcp` (`mcp/server.py`, on the official MCP
SDK) serves `list_metrics`, `describe_metric`, `query` and `ask` over
stdio or streamable HTTP. Each call authenticates an agent key (the
stdio key from the environment, or the request's bearer token) and runs
through the same query and ask services as the HTTP API, with entry
point `mcp`. Human keys are refused. Details are in [`mcp.md`](mcp.md).

**Audit log.** One `audit_records` row per execution attempt: when, the
principal (and `on_behalf_of` for agents), the entry point, the plan as
JSON, the definition versions, the status, the reason for a rejection or
error, and the duration. Rows are only ever inserted.

**Health endpoints.** Both are unauthenticated and return no internal
details.

- `GET /healthz` (liveness): the process is up and answering. It never
  checks dependencies, so a database outage doesn't get the process
  restarted. Always 200 while the server runs.
- `GET /readyz` (readiness): every registered dependency check passes
  within 2 seconds. 200 `{"status": "ready"}`, or 503 with the names of
  the failed checks. Connectors register their checks as they're added.

**Request IDs.** Every HTTP request gets an `X-Request-ID`, echoed in the
response and attached to each log line written while handling it. A
caller's ID is kept only if it's 1 to 128 characters of `[A-Za-z0-9._-]`;
otherwise a new one is generated.

**Logs.** One JSON object per line on stderr, including uvicorn's access
logs. Fields named like credentials (`authorization`, `cookie`,
`password`, `secret`, `token`, `api_key`) are replaced with
`[REDACTED]`, as are bearer and basic auth values, passwords in URLs and
credential query parameters.

## Stack

- **Backend:**
  - Python 3.14, managed with uv.
  - FastAPI, Pydantic v2, SQLAlchemy 2 (async) and Alembic.
  - httpx, Typer and Rich.
  - Ruff, pyright and pytest.
- **App database:** SQLite by default, Postgres optional. Alembic runs with
  `render_as_batch=True` so SQLite migrations work.
- **LLM:** OpenAI and Anthropic through their official SDKs behind a
  small `LLMProvider` interface. There is also a fake provider for tests
  and demo mode. The provider and model ID come from config.
- **MCP:** the official MCP Python SDK, over stdio and streamable HTTP.
- **Frontend:** Vite, React and TypeScript, with ECharts for charts. Built
  as static files and served by FastAPI.
- **Ops:**
  - Docker Compose with `demo` and `grafana` profiles.
  - GitHub Actions for CI.
  - Images published to GHCR, and the package to PyPI via trusted
    publishing.
  - OpenTelemetry for the app's own traces, off by default.

Pin versions and check compatibility when adding a dependency. Every new
dependency needs a one-line reason in the PR.

## Repository layout

```
.
├── README.md  LICENSE  NOTICE  CHANGELOG.md
├── CONTRIBUTING.md  CODE_OF_CONDUCT.md  SECURITY.md
├── docs/
│   ├── ROADMAP.md  architecture.md  threat-model.md  evals.md
│   ├── connectors.md  governance.md
│   └── adr/
├── backend/
│   ├── pyproject.toml
│   ├── src/metricist/
│   │   ├── api/  cli/  mcp/
│   │   ├── domain/        # plain models, no I/O
│   │   ├── app/           # use cases: ask, follow-ups, dashboards
│   │   ├── policy/        # validation, budgets, access
│   │   ├── connectors/    # base.py, postgres/, prometheus/, elasticsearch/
│   │   ├── llm/           # provider interface, providers, prompts
│   │   ├── catalog/       # metric definitions registry
│   │   ├── store/         # app DB, migrations, audit
│   │   └── telemetry/
│   └── tests/  unit/  integration/  contract/  evals/
├── frontend/
├── deploy/                # compose files, Dockerfile, demo seed
└── examples/              # config.example.yaml, MCP client snippets
```

Only create a directory when something goes in it.
