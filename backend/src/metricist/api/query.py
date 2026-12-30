"""POST /api/v1/query: run a typed plan, no model involved."""

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from metricist.app.ask import AskRequest, AskResult
from metricist.app.query import QueryFailed, QueryRejected
from metricist.app.runtime import Runtime
from metricist.domain.evidence import Evidence
from metricist.domain.plan import QueryPlan
from metricist.domain.principal import Principal
from metricist.llm.errors import LLMError
from metricist.llm.planner import PlanningFailed

QUERY_PATH = "/api/v1/query"

# Connector error codes to HTTP statuses. Unknown codes are a 502.
STATUS = {
    "invalid_plan": 422,
    "denied": 403,
    "timeout": 504,
    "unavailable": 503,
    "too_large": 422,
}
# Model errors. The model is an upstream service, so most are a 502.
LLM_STATUS = {"timeout": 504, "rate_limited": 429}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    status: {
        "description": description,
        "content": {
            "application/json": {
                "example": {"error": code, "message": message},
            }
        },
    }
    for status, description, code, message in [
        (
            401,
            "Missing or invalid API key",
            "unauthorized",
            "a valid API key is required",
        ),
        (
            403,
            "Not allowed by policy or the source",
            "rejected",
            "'users' is not allowlisted",
        ),
        (
            422,
            "Not a valid plan, or too large to answer",
            "invalid",
            "plan.table: field required",
        ),
        (503, "The source is unreachable", "unavailable", "Prometheus is unreachable"),
        (
            504,
            "The source took too long",
            "timeout",
            "the query exceeded its time limit",
        ),
    ]
}


def runtime(request: Request) -> Runtime:
    return request.app.state.runtime


async def authenticate(request: Request) -> Principal | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return await runtime(request).keys.authenticate(token.strip())


async def principal(request: Request) -> Principal:
    found = await authenticate(request)
    if found is None:
        raise ApiError(401, "unauthorized", "a valid API key is required")
    return found


router = APIRouter(prefix="/api/v1")


@router.post("/query", responses=ERROR_RESPONSES)
async def query(
    plan: Annotated[QueryPlan, Body()],
    caller: Annotated[Principal, Depends(principal)],
    rt: Annotated[Runtime, Depends(runtime)],
) -> Evidence:
    """Run a typed query plan through policy and return its evidence."""
    try:
        return await rt.queries.run(plan, caller, "api")
    except QueryRejected as rejected:
        raise ApiError(403, "rejected", rejected.reason) from None
    except QueryFailed as failed:
        raise ApiError(
            STATUS.get(failed.code, 502), failed.code, failed.message
        ) from None


@router.post("/ask", responses=ERROR_RESPONSES)
async def ask(
    body: Annotated[AskRequest, Body()],
    caller: Annotated[Principal, Depends(principal)],
    rt: Annotated[Runtime, Depends(runtime)],
) -> AskResult:
    """Answer a question in plain English, with the plan and query behind it."""
    if rt.asks is None:
        raise ApiError(
            503, "not_configured", "asking needs `llm` and `catalog` in the config"
        )
    try:
        return await rt.asks.ask(body.question, caller, "api")
    except QueryRejected as rejected:
        raise ApiError(403, "rejected", rejected.reason) from None
    except QueryFailed as failed:
        raise ApiError(
            STATUS.get(failed.code, 502), failed.code, failed.message
        ) from None
    except PlanningFailed:
        raise ApiError(
            502, "planning_failed", "the model's answer was not a valid plan"
        ) from None
    except LLMError as error:
        raise ApiError(
            LLM_STATUS.get(error.code, 502), f"llm_{error.code}", error.message
        ) from None


def install(app: FastAPI) -> None:
    """Add the query route and its error handling to `app`."""
    app.include_router(router)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, error: ApiError) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
        return JSONResponse(
            {"error": error.code, "message": error.message},
            status_code=error.status,
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, error: RequestValidationError) -> JSONResponse:
        # Authenticate first, so callers without a key learn nothing about
        # what a valid plan looks like, and audit what authenticated
        # callers sent.
        caller = await authenticate(request)
        if caller is None:
            return await api_error(
                request, ApiError(401, "unauthorized", "a valid API key is required")
            )
        problems = [
            f"{'.'.join(str(p) for p in e['loc'][1:]) or 'body'}: {e['msg']}"
            for e in error.errors()
        ]
        message = "; ".join(problems)
        if request.url.path == QUERY_PATH:
            await runtime(request).queries.reject(
                f"invalid plan: {message}", caller, "api"
            )
        return JSONResponse({"error": "invalid", "message": message}, status_code=422)
