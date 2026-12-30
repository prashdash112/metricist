# MCP server

`metricist mcp` lets AI agents use Metricist through the Model Context
Protocol. Agents get the same read-only, policy-checked and audited path
as people: every tool call runs through the query service with the
agent's key, and the audit log records the agent and the person it acts
for, with entry point `mcp`.

## Tools

| Tool | Arguments | Returns |
|---|---|---|
| `list_metrics` | | The catalog's metrics: name, version, description, unit and dimensions |
| `describe_metric` | `name` | One metric, plus the plan template a typed query starts from |
| `query` | `plan` | The evidence for a typed plan, as from `POST /api/v1/query` |
| `ask` | `question` | The answer, plan, query, definitions and evidence, as from `POST /api/v1/ask` |

`ask` needs `llm` in the config; the other tools don't. A failed call
comes back as a tool error with a short reason, such as `rejected: ...`
from policy. Invalid and rejected plans are audited like any other.

## Keys

Only agent keys work, and an agent key must name a person:

```sh
metricist keys create -c config.yaml --name my-agent \
  --principal my-agent --kind agent --on-behalf-of alice
```

A human key, or a missing or revoked one, is refused on every call.

## Running it

Over stdio, the client starts the server and every call uses the key
in `METRICIST_API_KEY`, which is checked at startup:

```sh
METRICIST_API_KEY=mtr_... metricist mcp -c config.yaml
```

Over streamable HTTP, each request sends its own key as a bearer token:

```sh
metricist mcp -c config.yaml --http --port 8001
```

The endpoint is `http://127.0.0.1:8001/mcp`. On a local address the
server only accepts requests whose `Host` and `Origin` are local, which
stops other web pages from reaching it through the browser.

Config snippets for common clients are in
[`examples/mcp/`](../examples/mcp/).
