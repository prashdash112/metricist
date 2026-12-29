"""HTTP client, health, discovery and compiling for one Prometheus source.

Every request has a connect and a read timeout, and instant and range
queries also send Prometheus's own `timeout` so the server stops working
when the client gives up. Failures become typed connector errors whose
messages never include the URL, which may carry credentials.
"""

import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime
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
from metricist.domain.evidence import Evidence
from metricist.domain.plan import PrometheusFunction, PrometheusPlan, QueryPlan

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 5.0
QUERY_TIMEOUT_SECONDS = 30.0
MAX_CONNECTIONS = 10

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


def json_object(response: httpx2.Response) -> dict[str, Any] | None:
    """The response body as a JSON object, or None if it isn't one."""
    try:
        body: object = response.json()
    except ValueError:
        return None
    return cast(dict[str, Any], body) if isinstance(body, dict) else None


def translate_response(source: str, response: httpx2.Response) -> ConnectorError:
    """A typed error for a failed Prometheus API response."""
    body = json_object(response) or {}
    error_type = str(body.get("errorType", ""))
    detail = str(body.get("error", ""))
    # The status and Prometheus's error type are safe to log; the error
    # text can echo the query, so it isn't.
    logger.warning(
        "prometheus error",
        extra={
            "source": source,
            "status": response.status_code,
            "error_type": error_type,
        },
    )
    if error_type == "timeout" or response.status_code == 504:
        return ConnectorTimeout(source, "the query exceeded its time limit")
    if "too many samples" in detail:
        return ResultTooLarge(source, "the query would load too many samples")
    if response.status_code in (401, 403):
        return AccessDenied(source, "Prometheus refused the request")
    if response.status_code in (400, 422):
        return InvalidPlan(source, "Prometheus rejected the query")
    return ConnectorUnavailable(source, "Prometheus returned an error")


class PrometheusConnector(Connector):
    def __init__(
        self,
        source: PrometheusSource,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        """`transport` replaces the network, for tests."""
        self._source = source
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
        return compile_plan(
            plan,
            histogram=plan.metric in self._histograms,
            scrape_interval=self._source.scrape_interval_seconds,
        )

    async def execute(self, query: NativeQuery, ctx: ExecutionContext) -> Evidence:
        """Not built yet: Prometheus queries can't be run."""
        raise NotImplementedError("Prometheus queries can't be run yet")

    async def close(self) -> None:
        await self._client.aclose()

    async def query(
        self, promql: str, time: datetime, *, timeout: float = QUERY_TIMEOUT_SECONDS
    ) -> Any:
        """The `data` block of an instant query."""
        params = {"query": promql, "time": time.isoformat(), "timeout": f"{timeout:g}s"}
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
            "timeout": f"{timeout:g}s",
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
            response = await self._client.get(
                path, params=params, timeout=client_timeout
            )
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
        if response.status_code != 200:
            raise translate_response(self.name, response)
        if not api:
            return None
        body = json_object(response)
        if body is None:
            raise ConnectorUnavailable(
                self.name, "Prometheus returned an unreadable response"
            )
        if body.get("status") != "success":
            raise translate_response(self.name, response)
        return body.get("data")
