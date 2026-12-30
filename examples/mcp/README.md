# MCP client config

Snippets for connecting an MCP client to `metricist mcp`. Replace the
config path and the key, and keep the key out of version control.

Every client needs an agent key, which names the person the agent acts
for:

```sh
metricist keys create -c config.yaml --name my-agent \
  --principal my-agent --kind agent --on-behalf-of alice
```

| File | For |
|---|---|
| [`stdio.json`](stdio.json) | Clients that read an `mcpServers` object and start the server themselves, such as Claude Desktop, Claude Code (`.mcp.json`) and Cursor. |
| [`vscode.json`](vscode.json) | VS Code (`.vscode/mcp.json`), which prompts for the key instead of storing it. |
| [`http.json`](http.json) | Clients that connect to a running server: start it with `metricist mcp -c config.yaml --http`. |

The `env` block passes what the config file references with `${...}`;
with the example config that's the database connection string. The
demo values here only work with `make demo-up`.
