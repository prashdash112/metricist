# Roadmap

Status: pre-alpha. Nothing is released yet. Work in progress is tracked
in GitHub milestones and issues; the design is in
[architecture.md](architecture.md).

## What this is

Ask a question about your systems or your business data in plain English
and get back a small, live dashboard: charts, numbers, filters, and the
exact queries behind them. Dashboards expire on their own unless you pin
them, and a pinned dashboard can be exported to Grafana.

The same query layer is exposed over MCP, so AI agents get answers through
the same guardrails people do: validated read-only queries, shared metric
definitions, access policy and an audit trail. Agents never get raw
database credentials.

Who it's for:

- Engineering and platform teams who keep getting "can you build a quick
  metric for X" requests.
- Founders and managers who want numbers without filing a ticket.
- Teams wiring AI agents into production and business data that need to
  know what those agents queried, for whom, and under which definition.

What it is not:

- Not a Grafana replacement. It sits next to Grafana and can export to it.
- Not a "chat with your logs" RAG app. Telemetry is queried, never embedded.
- Not an autonomous remediation tool. Read-only, always.

## Principles

1. **The model plans, the code executes.** The LLM turns a question into a
   typed query plan. Application code validates it against policy and
   compiles it to SQL or PromQL. Model-written SQL, PromQL, DSL, Python or
   shell never runs.
2. **One definition per metric.** "Logins" means the same thing on Monday
   and on Thursday, for a person and for an agent. Definitions are
   versioned, confirmed by a human, and shown next to every number.
3. **Evidence before explanation.** Every number in an answer comes from a
   query result. If the data is empty or ambiguous, the answer says so.
4. **Deny by default.** Read-only credentials, allowlisted tables, columns
   and labels, bounded time ranges, row and series limits, timeouts and
   per-key quotas. Fail closed.
5. **Store plans, not data.** Dashboards keep the plan behind each panel and
   re-run it. Nothing goes stale and no copies of customer data pile up.
6. **Small and boring.** Modular monolith, SQLite by default, no queue, no
   microservices, no agent framework until a real need shows up.
7. **Synthetic data only.** No real company schemas, data, dashboards or
   screenshots anywhere in this repo.

## Milestones

### v0.1.0: ask from the terminal and over MCP

- A demo stack with synthetic data: Postgres and Prometheus with about
  120 days of history.
- Postgres and Prometheus connectors. Queries are compiled from typed
  plans and run read-only, with time, row and series limits.
- Policy checks and an audit record on every query, including rejected
  ones.
- API keys for people and for agents, with agents acting on behalf of a
  person.
- Typed queries from the API and CLI that work without any model.
- `metricist ask "..."` from the API and CLI, with terminal charts and the
  query shown.
- An MCP server with `list_metrics`, `describe_metric`, `query` and `ask`.
- Evals in CI with a deterministic fake model; live-model evals opt-in.

### v0.1.1: packaging

- The container image for arm64 (Apple Silicon, ARM servers) as well as
  amd64.

### v0.2.0: dashboards, definitions and governance

- `metricist init`: asks a few questions (sources, connection variables,
  tables or metrics, model) and writes a starting config and catalog.
- A metric definitions registry with a propose, confirm and version loop.
- Follow-up questions in a conversation ("now split that by region"),
  including follow-ups that edit an open dashboard.
- Dashboards: multi-panel, shared filters, expiry and pinning, re-run.
- A web UI for asking, dashboards and confirming definitions.
- Governance: per-principal access policy, sensitive fields, query
  budgets, key expiry and revocation, audit export.
- Export to Grafana dashboard JSON.
- A minimal Elasticsearch connector (aggregations only) and dashboards
  that mix sources.
- Joins along relationships an admin declares in config, and questions
  that combine results from different sources (merged in code).
- A Docker Compose demo, plus a demo mode that needs no API key.

### Not in v0.2

- Slack bot (first item after v0.2).
- Traces, ClickHouse, PostHog and other connectors.
- SSO, SCIM, multi-tenant workspaces.
- Scheduled reports and digests.
- Kubernetes manifests or Helm charts.
- Long-term personal memory (per-user preferences across conversations).
  Shared metric definitions cover the durable part for now.
- Anything that writes to a data source.
- Root-cause claims. The tool shows evidence and correlations, not causes.

## After v0.2

Roughly in order, open to change based on what users ask for:

1. Slack bot: ask in a channel, get a summary, a chart image and a
   dashboard link. Follow-ups in the thread continue the conversation.
2. More connectors: ClickHouse, PostHog, then a trace backend.
3. Scheduled dashboards and digests.
4. Policy as code with a review workflow.
5. Personal memory: per-user defaults such as a usual service or time zone,
   visible and editable by the user.
6. SSO and finer-grained roles.
7. Hosted option.
