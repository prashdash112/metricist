# Metricist

On-demand observability for people and AI agents. Ask a question about
your systems in plain English and get a number you can check: Metricist
turns the question into a typed query plan, checks it against policy,
runs it read-only on Prometheus or Postgres, and answers with the exact
query behind every number.

AI agents use the same path over MCP: the same policy checks, the same
read-only queries and the same audit log, with each agent acting on
behalf of a named person.

Status: pre-alpha, v0.1.1. Asking from the CLI, the HTTP API and MCP
works; dashboards, a web UI and a definitions registry are planned. See
[docs/ROADMAP.md](https://github.com/prashdash112/metricist/blob/main/docs/ROADMAP.md).

## Quickstart

You need Docker with Compose v2. The demo runs on synthetic data
([deploy/demo/DATA.md](https://github.com/prashdash112/metricist/blob/main/deploy/demo/DATA.md)) with a scripted model, so
no API key is needed.

```sh
git clone https://github.com/prashdash112/metricist.git
cd metricist
docker compose --profile demo up -d --wait
```

The first start builds the image and seeds about 120 days of data, which
takes a few minutes. Then create an API key:

```sh
docker compose exec metricist metricist keys create --name me --principal me
```

It's printed once. Keep it in your shell and ask a question:

```sh
export METRICIST_API_KEY=mtr_...
docker compose exec -e METRICIST_API_KEY metricist \
  metricist ask "failed logins yesterday by region"
```

You get a table of failed logins per region, then the source, the metric
definition and its version, the time taken and the SQL that ran. Add
`--json` for the full response. The demo's scripted model plans three
questions, typed exactly like this, and doesn't write prose answers:

- `failed logins yesterday by region`
- `p95 latency by service yesterday`
- `5xx errors by service in the last 7 days`

The same server answers over HTTP on `127.0.0.1:8000`:

```sh
curl -s http://127.0.0.1:8000/api/v1/ask \
  -H "Authorization: Bearer $METRICIST_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"question": "p95 latency by service yesterday"}'
```

The demo data ends at midnight UTC on the day it was seeded. On a later
day, "yesterday" has no data and the answer says so. To reseed, run
`docker compose --profile demo down -v` and start it again.

### Connect an AI agent over MCP

Create an agent key, which names the person the agent acts for:

```sh
docker compose exec metricist metricist keys create \
  --name my-agent --principal my-agent --kind agent --on-behalf-of me
```

Then add the server to your MCP client's config, for example Claude
Desktop, Claude Code (`.mcp.json`) or Cursor, with the path to your
clone:

```json
{
  "mcpServers": {
    "metricist": {
      "command": "docker",
      "args": ["compose", "-f", "/path/to/metricist/compose.yaml", "exec", "-T",
               "-e", "METRICIST_API_KEY", "metricist", "metricist", "mcp"],
      "env": {"METRICIST_API_KEY": "mtr_replace-with-the-agent-key"}
    }
  }
}
```

The agent gets `list_metrics`, `describe_metric`, `query` and `ask`, and
every call is audited as the agent acting on your behalf. See
[docs/mcp.md](https://github.com/prashdash112/metricist/blob/main/docs/mcp.md) and [examples/mcp/](https://github.com/prashdash112/metricist/tree/main/examples/mcp/) for other
clients and for HTTP.

### Use a real model and your own data

Install with `pip install metricist`, or use the image
`ghcr.io/prashdash112/metricist`. Copy
[`examples/config.example.yaml`](https://github.com/prashdash112/metricist/blob/main/examples/config.example.yaml) and
[`examples/catalog.example.yaml`](https://github.com/prashdash112/metricist/blob/main/examples/catalog.example.yaml). The
config lists your sources and the only tables, columns, metrics and
labels that may be queried; the catalog defines the metrics people can
ask about. Set `llm` to `anthropic` or `openai` with your model ID and
key, then:

```sh
metricist check-config config.yaml
metricist db upgrade -c config.yaml
metricist keys create -c config.yaml --name me --principal me
metricist serve -c config.yaml
```

[Connect your own data](https://github.com/prashdash112/metricist/blob/main/docs/connect-your-data.md)
walks through it step by step: a read-only role, the config, the
catalog, running in a container, and troubleshooting.

## How it stays safe

- The model never writes a query. It picks a metric from the catalog
  and fills in a plan; code checks the plan and compiles it to SQL or
  PromQL.
- Every plan goes through policy: only allowlisted sources, tables,
  columns and labels, no sensitive fields, bounded time ranges, row and
  series limits, and timeouts.
- Queries run read-only, and every one is audited, rejected ones too.
- Every number in an answer is checked against the query result. Empty
  results say "insufficient data", never "all healthy".

More in [docs/architecture.md](https://github.com/prashdash112/metricist/blob/main/docs/architecture.md) and
[docs/threat-model.md](https://github.com/prashdash112/metricist/blob/main/docs/threat-model.md). The HTTP API is in
[docs/api.md](https://github.com/prashdash112/metricist/blob/main/docs/api.md) and the evals in [docs/evals.md](https://github.com/prashdash112/metricist/blob/main/docs/evals.md).

## Contributing

See [CONTRIBUTING.md](https://github.com/prashdash112/metricist/blob/main/CONTRIBUTING.md) for the development setup.

## License

Apache-2.0. See [LICENSE](https://github.com/prashdash112/metricist/blob/main/LICENSE) and [NOTICE](https://github.com/prashdash112/metricist/blob/main/NOTICE).
