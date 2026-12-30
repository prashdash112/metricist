"""The MCP server: metric definitions, typed queries and questions for agents.

Every tool call authenticates with an agent key, from METRICIST_API_KEY
over stdio or a bearer token over HTTP, and runs through the same query
service, policy and audit log as the HTTP API, with entry point `mcp`.
"""

from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter, ValidationError

import metricist
from metricist.app.query import QueryFailed, QueryRejected
from metricist.app.runtime import Runtime
from metricist.domain.catalog import MetricDefinition
from metricist.domain.plan import QueryPlan
from metricist.domain.principal import Principal
from metricist.llm.errors import LLMError
from metricist.llm.planner import MAX_QUESTION_CHARS, PlanningFailed

INSTRUCTIONS = """\
Metricist answers questions about metrics with live, read-only queries.
Call list_metrics to see what can be asked, then ask for a question in
plain English, or describe_metric and query to run a typed plan yourself.
Every number comes with the exact query that produced it."""

AGENT_KEY = (
    "MCP needs an agent key: metricist keys create --kind agent --on-behalf-of <person>"
)

_PLAN = TypeAdapter[QueryPlan](QueryPlan)


async def authenticate(runtime: Runtime, token: str) -> Principal:
    """The agent behind a key. ToolError for a missing, unknown or human key."""
    principal = await runtime.keys.authenticate(token) if token else None
    if principal is None:
        raise ToolError("a valid API key is required")
    if principal.kind != "agent":
        raise ToolError(AGENT_KEY)
    return principal


def build_server(runtime: Runtime, *, stdio_key: str | None = None) -> MCPServer:
    """The server. `stdio_key` is the key for every call over stdio; over
    HTTP each request's bearer token is used instead."""
    server = MCPServer(
        "metricist",
        version=metricist.__version__,
        instructions=INSTRUCTIONS,
        log_level="WARNING",
    )

    async def caller(ctx: Context) -> Principal:
        headers = ctx.headers
        if headers is None:
            return await authenticate(runtime, stdio_key or "")
        scheme, _, token = headers.get("authorization", "").partition(" ")
        return await authenticate(
            runtime, token.strip() if scheme.lower() == "bearer" else ""
        )

    def summary(d: MetricDefinition) -> dict[str, Any]:
        dimensions = runtime.context.dimensions(d) if runtime.context else []
        return {
            "name": d.name,
            "version": d.version,
            "description": d.description,
            "unit": d.unit,
            "dimensions": dimensions,
        }

    @server.tool()
    async def list_metrics(ctx: Context) -> dict[str, Any]:
        """The metrics that can be asked about or queried."""
        await caller(ctx)
        catalog = runtime.catalog
        return {"metrics": [summary(d) for d in catalog.definitions] if catalog else []}

    @server.tool()
    async def describe_metric(name: str, ctx: Context) -> dict[str, Any]:
        """One metric, with the plan template a typed query for it starts from.

        Add `time_range` ({"start", "end"}, ISO 8601 with offset) and
        optionally `group_by` and `filters` on its dimensions, then pass the
        result to `query`.
        """
        await caller(ctx)
        definition = runtime.catalog.get(name) if runtime.catalog else None
        if definition is None:
            raise ToolError(f"no metric named {name!r}; see list_metrics")
        return summary(definition) | {
            "plan_template": definition.plan.model_dump(mode="json")
        }

    @server.tool()
    async def query(plan: dict[str, Any], ctx: Context) -> dict[str, Any]:
        """Run a typed query plan through policy and return its evidence: the
        exact query, the unit and the values. No model is involved."""
        principal = await caller(ctx)
        try:
            parsed = _PLAN.validate_python(plan)
        except ValidationError as error:
            reason = "invalid plan: " + "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'plan'}: {e['msg']}"
                for e in error.errors(include_input=False, include_url=False)
            )
            await runtime.queries.reject(reason, principal, "mcp")
            raise ToolError(reason) from None
        try:
            evidence = await runtime.queries.run(parsed, principal, "mcp")
        except QueryRejected as rejected:
            raise ToolError(f"rejected: {rejected.reason}") from None
        except QueryFailed as failed:
            raise ToolError(f"{failed.code}: {failed.message}") from None
        return evidence.model_dump(mode="json")

    @server.tool()
    async def ask(question: str, ctx: Context) -> dict[str, Any]:
        """Answer a question about metrics in plain English. The result has the
        answer, the plan and exact query that ran, the definitions used and
        the evidence."""
        principal = await caller(ctx)
        if runtime.asks is None:
            raise ToolError("asking needs `llm` and `catalog` in the server config")
        if len(question) > MAX_QUESTION_CHARS:
            raise ToolError(f"questions are limited to {MAX_QUESTION_CHARS} characters")
        try:
            result = await runtime.asks.ask(question, principal, "mcp")
        except QueryRejected as rejected:
            raise ToolError(f"rejected: {rejected.reason}") from None
        except QueryFailed as failed:
            raise ToolError(f"{failed.code}: {failed.message}") from None
        except PlanningFailed as failed:
            raise ToolError(str(failed)) from None
        except LLMError as error:
            raise ToolError(f"model error ({error.code}): {error.message}") from None
        return result.model_dump(mode="json")

    return server
