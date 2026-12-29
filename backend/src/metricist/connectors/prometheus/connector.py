"""One Prometheus source: HTTP client, discovery, compiling and running queries.

Every request has a connect and a read timeout, and instant and range
queries also send Prometheus's own `timeout` so the server stops working
when the client gives up. Responses are read in chunks and abandoned past
a size cap. Failures become typed connector errors whose messages never
include the URL, which may carry credentials.
"""

import asyncio
import json
import logging
import math
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, cast, get_args

import httpx2

from metricist.config import PrometheusSource
from metricist.connectors.base import (
    Capabilities,
    Connector,
    DiscoveredEntity,
    DiscoveredField,
    Discovery,
    ExecutionContext,
    Health,
    NativeQuery,
    check_plan,
)
from metricist.connectors.errors import (
    AccessDenied,
    ConnectorError,
    ConnectorTimeout,
    ConnectorUnavailable,
    InvalidPlan,
    ResultTooLarge,
)
from metricist.connectors.prometheus.compiler import compile_plan
from metricist.connectors.prometheus.results import parse_matrix, to_evidence
from metricist.domain.evidence import Evidence
from metricist.domain.plan import PrometheusFunction, PrometheusPlan, QueryPlan

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 5.0
QUERY_TIMEOUT_SECONDS = 30.0
MAX_CONNECTIONS = 10
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_RANGE_DAYS = 90
DEFAULT_MAX_SERIES = 500

# Histograms are stored as <name>_bucket, _count and _sum series; config
# names the histogram itself.
HISTOGRAM_SUFFIX = "_bucket"


def build_discovery(
    source: PrometheusSource, present: Mapping[str, set[str]]
) -> Discovery:
    """The configured metrics that have series, with the labels they carry.

    `present` maps each configured metric name to its label names, or
    leaves it out when Prometheus has no series for it.
    """
    entities: list[DiscoveredEntity] = []
    for metric in source.metrics:
        labels = present.get(metric.name)
        if labels is None:
            logger.warning(
                "configured metric has no series",
                extra={"source": source.name, "metric": metric.name},
            )
            continue
        fields = [
            DiscoveredField(name=label.name, sensitive=label.sensitive)
            for label in metric.labels
            if label.name in labels
        ]
        missing = [label.name for label in metric.labels if label.name not in labels]
        if missing:
            logger.warning(
                "configured labels are missing",
                extra={"source": source.name, "metric": metric.name, "labels": missing},
            )
        entities.append(DiscoveredEntity(name=metric.name, fields=fields))
    return Discovery(source=source.name, entities=entities)


def server_timeout(seconds: float) -> str:
    """A duration Prometheus accepts: it has no fractional units."""
    return f"{max(1, math.ceil(seconds * 1000))}ms"


def json_object(content: bytes) -> dict[str, Any] | None:
    """The body as a JSON object, or None if it isn't one."""
    try:
        body: object = json.loads(content)
    except ValueError:
        return None
    return cast(dict[str, Any], body) if isinstance(body, dict) else None


def translate_response(
    source: str, status: int, body: dict[str, Any] | None
) -> ConnectorError:
    """A typed error for a failed Prometheus API response."""
    body = body or {}
    error_type = str(body.get("errorType", ""))
    detail = str(body.get("error", ""))
    # The status and Prometheus's error type are safe to log; the error
    # text can echo the query, so it isn't.
    logger.warning(
        "prometheus error",
        extra={
            "source": source,
            "status": status,
            "error_type": error_type,
        },
    )
    if error_type == "timeout" or status == 504:
        return ConnectorTimeout(source, "the query exceeded its time limit")
    if "too many samples" in detail:
        return ResultTooLarge(source, "the query would load too many samples")
    if status in (401, 403):
        return AccessDenied(source, "Prometheus refused the request")
    if status in (400, 422):
        return InvalidPlan(source, "Prometheus rejected the query")
    return ConnectorUnavailable(source, "Prometheus returned an error")


class PrometheusConnector(Connector):
    def __init__(
        self,
        source: PrometheusSource,
        *,
        max_range_days: int = DEFAULT_MAX_RANGE_DAYS,
        max_series: int = DEFAULT_MAX_SERIES,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        """Limits come from policy config. `transport` replaces the network in tests."""
        self._source = source
        self._max_range = timedelta(days=max_range_days)
        self._max_series = max_series
        self._max_response_bytes = max_response_bytes
        self._discovery = build_discovery(
            source, {m.name: {label.name for label in m.labels} for m in source.metrics}
        )
        # Filled by discover(); until then no metric counts as a histogram,
        # so quantile plans are refused.
        self._histograms: frozenset[str] = frozenset()
        self._client = httpx2.AsyncClient(
            base_url=str(source.url),
            timeout=httpx2.Timeout(
                QUERY_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS
            ),
            limits=httpx2.Limits(max_connections=MAX_CONNECTIONS),
            follow_redirects=False,
            transport=transport,
        )

    @property
    def name(self) -> str:
        return self._source.name

    @property
    def histograms(self) -> frozenset[str]:
        """Configured metrics that discovery found stored as histograms."""
        return self._histograms

    def capabilities(self) -> Capabilities:
        return Capabilities(
            kind="prometheus",
            operations=frozenset(get_args(PrometheusFunction)),
            time_buckets=True,
        )

    async def health(self) -> Health:
        try:
            await self._get("/-/ready", {}, api=False)
        except ConnectorError as error:
            return Health(ok=False, detail=error.message)
        return Health(ok=True)

    async def discover(self) -> Discovery:
        metrics = [metric.name for metric in self._source.metrics]
        found = await asyncio.gather(*(self._labels(name) for name in metrics))
        present: dict[str, set[str]] = {}
        histograms: set[str] = set()
        for name, (labels, histogram) in zip(metrics, found, strict=True):
            if labels is not None:
                present[name] = labels
            if histogram:
                histograms.add(name)
        self._discovery = build_discovery(self._source, present)
        self._histograms = frozenset(histograms)
        return self._discovery

    def compile(self, plan: QueryPlan) -> NativeQuery:
        check_plan(plan, source=self.name, kind="prometheus", discovery=self._discovery)
        if not isinstance(plan, PrometheusPlan):  # check_plan already ensures this
            raise InvalidPlan(self.name, "not a Prometheus plan")
        if plan.time_range.duration > self._max_range:
            raise InvalidPlan(
                self.name, f"time range is longer than {self._max_range.days} days"
            )
        return compile_plan(
            plan,
            histogram=plan.metric in self._histograms,
            scrape_interval=self._source.scrape_interval_seconds,
        )

    async def execute(self, query: NativeQuery, ctx: ExecutionContext) -> Evidence:
        """Run a compiled range query and keep the largest series within limits."""
        if query.source != self.name:
            raise InvalidPlan(self.name, f"query is for source {query.source!r}")
        start, end, step, limit = (
            query.params.get(key) for key in ("start", "end", "step", "limit")
        )
        if not (
            isinstance(start, str)
            and isinstance(end, str)
            and isinstance(step, int)
            and isinstance(limit, int)
        ):
            raise InvalidPlan(self.name, "query has no time range, step or limit")
        data = await self.query_range(
            query.text,
            datetime.fromisoformat(start),
            datetime.fromisoformat(end),
            step,
            timeout=min(ctx.timeout_seconds, QUERY_TIMEOUT_SECONDS),
        )
        try:
            series = parse_matrix(data)
        except ValueError, TypeError, KeyError, IndexError:
            raise ConnectorUnavailable(
                self.name, "Prometheus returned an unreadable result"
            ) from None
        return to_evidence(
            self.name,
            self.explain(query),
            query.unit,
            series,
            max_series=min(limit, self._max_series),
            max_points=ctx.max_rows,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def query(
        self, promql: str, time: datetime, *, timeout: float = QUERY_TIMEOUT_SECONDS
    ) -> Any:
        """The `data` block of an instant query."""
        params = {
            "query": promql,
            "time": time.isoformat(),
            "timeout": server_timeout(timeout),
        }
        return await self._get("/api/v1/query", params, timeout=timeout)

    async def query_range(
        self,
        promql: str,
        start: datetime,
        end: datetime,
        step_seconds: int,
        *,
        timeout: float = QUERY_TIMEOUT_SECONDS,
    ) -> Any:
        """The `data` block of a range query."""
        params = {
            "query": promql,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "step": f"{step_seconds}s",
            "timeout": server_timeout(timeout),
        }
        return await self._get("/api/v1/query_range", params, timeout=timeout)

    async def _labels(self, metric: str) -> tuple[set[str] | None, bool]:
        """Label names on the metric's series, and whether it's a histogram."""
        selectors = [metric, f"{metric}{HISTOGRAM_SUFFIX}"]
        names = await self._get("/api/v1/labels", {"match[]": selectors})
        if not isinstance(names, list) or not names:
            return None, False
        labels = {str(name) for name in cast(list[object], names)}
        histogram = bool(
            await self._get(
                "/api/v1/series",
                {"match[]": f"{metric}{HISTOGRAM_SUFFIX}", "limit": "1"},
            )
        )
        return labels - {"__name__", "le"}, histogram

    async def _get(
        self,
        path: str,
        params: Mapping[str, str | list[str]],
        *,
        api: bool = True,
        timeout: float = QUERY_TIMEOUT_SECONDS,
    ) -> Any:
        # The client's read timeout allows a little longer than the
        # server-side one, so Prometheus usually answers with its own error.
        client_timeout = httpx2.Timeout(timeout + 1, connect=CONNECT_TIMEOUT_SECONDS)
        try:
            async with self._client.stream(
                "GET", path, params=params, timeout=client_timeout
            ) as response:
                status = response.status_code
                content = await self._read(response)
        except httpx2.TimeoutException:
            raise ConnectorTimeout(
                self.name, "Prometheus didn't answer in time"
            ) from None
        except httpx2.TransportError as error:
            logger.warning(
                "prometheus unreachable",
                extra={"source": self.name, "error": type(error).__name__},
            )
            raise ConnectorUnavailable(self.name, "Prometheus is unreachable") from None
        body = json_object(content)
        if status != 200:
            raise translate_response(self.name, status, body)
        if not api:
            return None
        if body is None:
            raise ConnectorUnavailable(
                self.name, "Prometheus returned an unreadable response"
            )
        if body.get("status") != "success":
            raise translate_response(self.name, status, body)
        return body.get("data")

    async def _read(self, response: httpx2.Response) -> bytes:
        """The body, or ResultTooLarge as soon as it passes the size cap."""
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > self._max_response_bytes:
                raise ResultTooLarge(
                    self.name, "the result is too large; narrow the question"
                )
            chunks.append(chunk)
        return b"".join(chunks)
