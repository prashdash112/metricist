# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2027-01-02

### Changed

- The container image is built for linux/arm64 as well as linux/amd64,
  so it runs natively on Apple Silicon and ARM servers.

## [0.1.0] - 2026-12-30

First release: ask questions about Postgres and Prometheus data from the
CLI, the HTTP API and MCP, on a demo stack or your own sources.

### Added

- `metricist ask "..."` and `POST /api/v1/ask`: plain-English questions
  answered with the plan, the exact query, the source, definition
  versions, duration and token use. The CLI prints a table with
  sparklines.
- Answers checked against the evidence: every number must come from the
  query result, empty results say "insufficient data", and charts (line,
  bar or stat) are picked from the shape of the result.
- A planner that turns questions into typed query plans from the metric
  catalog, with one repair attempt, clarification and unknown-term
  statuses, and an injected clock and time zone.
- Anthropic and OpenAI providers through their official SDKs, and a fake
  provider driven by fixtures.
- A metric catalog in YAML, checked against config so sensitive and
  unlisted fields never reach the model.
- An MCP server (`metricist mcp`) over stdio and streamable HTTP with
  `list_metrics`, `describe_metric`, `query` and `ask`, for agent keys
  only, with client config snippets in `examples/mcp/`.
- `metricist query --plan` and `POST /api/v1/query` for typed plans with
  no model involved.
- Postgres and Prometheus connectors that compile typed plans to SQL and
  PromQL and run them read-only with time, row and series limits.
- A policy engine and an audit log covering every query, including
  rejected and invalid ones.
- API keys for people and for agents acting on behalf of a person, stored
  as hashes, with `metricist keys create|list|revoke`.
- An app database (SQLite by default, or Postgres) with migrations.
- A demo stack with about 120 days of synthetic Postgres and Prometheus
  data, and `docker compose --profile demo up` to run it with Metricist
  and a scripted model.
- 25 golden-question evals that run in CI, with opt-in live-model runs.
- A container image and a release workflow that publishes to PyPI and
  GHCR.

[Unreleased]: https://github.com/prashdash112/metricist/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/prashdash112/metricist/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/prashdash112/metricist/releases/tag/v0.1.0
