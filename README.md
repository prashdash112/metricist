# Metricist

On-demand observability for people and AI agents. Metricist turns
plain-English questions into live dashboards over Prometheus and Postgres,
with the exact query behind every number.

The same query layer is exposed over MCP, so AI agents get answers
through the same read-only, audited path as people; see
[docs/mcp.md](docs/mcp.md).

Status: pre-alpha. Questions in plain English and typed query plans can
be run against Postgres and Prometheus from the HTTP API, the CLI and
MCP, with API keys, policy checks and an audit log; see
[docs/api.md](docs/api.md). Answers come with the query behind them, and
every number in them is checked against the result. What's planned is in
[docs/ROADMAP.md](docs/ROADMAP.md), and the design is in
[docs/architecture.md](docs/architecture.md).

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
