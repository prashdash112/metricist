"""Prometheus plans to PromQL range queries.

Only allowlisted metric and label names, fixed functions and numbers the
code chose appear unquoted. Every label value is escaped as a PromQL
string, and values for `in` and `not_in` are regex-escaped first, since
those become regex matchers.
"""

import json
import math
import re
from datetime import timedelta

from metricist.connectors.base import NativeQuery
from metricist.connectors.errors import InvalidPlan
from metricist.domain.plan import LabelMatcher, PrometheusPlan

# Points per series stay at or under this.
MAX_POINTS = 300
# Steps are picked from this list so they read well on a chart.
STEPS = tuple(
    int(timedelta(**{unit: n}).total_seconds())
    for unit, n in [
        ("minutes", 1),
        ("minutes", 5),
        ("minutes", 15),
        ("minutes", 30),
        ("hours", 1),
        ("hours", 3),
        ("hours", 6),
        ("hours", 12),
        ("days", 1),
        ("weeks", 1),
    ]
)
# Prometheus's guidance: a rate window should span at least four scrapes.
SCRAPES_PER_WINDOW = 4

# Base units Prometheus naming conventions put at the end of a metric name.
UNITS = (
    "seconds",
    "bytes",
    "ratio",
    "percent",
    "celsius",
    "meters",
    "volts",
    "amperes",
    "joules",
    "grams",
)

_OPS = {"eq": "=", "neq": "!=", "in": "=~", "not_in": "!~"}
# Everything RE2 treats as special, as Go's regexp.QuoteMeta escapes it.
_REGEX_SPECIAL = re.compile(r"([\\.+*?()|\[\]{}^$])")


def compile_plan(
    plan: PrometheusPlan, *, histogram: bool, scrape_interval: int
) -> NativeQuery:
    """Compile a plan already checked against the allowlist. Pure."""
    step = choose_step(plan.time_range.duration, scrape_interval)
    window = duration(max(step, SCRAPES_PER_WINDOW * scrape_interval))
    selector = matchers(plan.matchers)
    groups = ", ".join(plan.group_by)

    match plan.function:
        case "value":
            if histogram:
                raise InvalidPlan(
                    plan.source, f"{plan.metric} is a histogram; ask for a quantile"
                )
            text = _sum(groups, f"{plan.metric}{selector}")
        case "rate" | "increase":
            # A histogram's own rate is the rate of observations.
            series = f"{plan.metric}_count" if histogram else plan.metric
            text = _sum(groups, f"{plan.function}({series}{selector}[{window}])")
        case "quantile":
            if not histogram:
                raise InvalidPlan(plan.source, f"{plan.metric} is not a histogram")
            buckets = _sum(
                ", ".join(["le", *plan.group_by]),
                f"rate({plan.metric}_bucket{selector}[{window}])",
            )
            text = f"histogram_quantile({plan.quantile!r}, {buckets})"

    return NativeQuery(
        source=plan.source,
        text=text,
        params={
            "start": plan.time_range.start.isoformat(),
            "end": plan.time_range.end.isoformat(),
            "step": step,
            "limit": plan.limit,
        },
        unit=unit(plan, histogram=histogram),
    )


def unit(plan: PrometheusPlan, *, histogram: bool) -> str | None:
    """The result's unit, from the metric name's suffix."""
    name = plan.metric.removesuffix("_total")
    base = next((u for u in UNITS if name.endswith(f"_{u}")), None)
    if plan.function == "rate":
        # A histogram's rate counts observations, whatever they measure.
        return f"{base}/s" if base and not histogram else "per second"
    if plan.function == "increase" and histogram:
        return None
    return base


def choose_step(span: timedelta, scrape_interval: int) -> int:
    """The smallest listed step that keeps a series under MAX_POINTS."""
    needed = max(math.ceil(span.total_seconds() / MAX_POINTS), scrape_interval)
    return next((step for step in STEPS if step >= needed), needed)


def duration(seconds: int) -> str:
    """Seconds as a PromQL duration, in the largest whole unit."""
    for unit, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def matchers(conditions: list[LabelMatcher]) -> str:
    if not conditions:
        return ""
    return "{" + ", ".join(_matcher(c) for c in conditions) + "}"


def string(value: str) -> str:
    """A PromQL string literal. JSON's escapes are a subset of PromQL's."""
    return json.dumps(value, ensure_ascii=False)


def regex_literal(value: str) -> str:
    """`value` as a regex that matches only itself."""
    return _REGEX_SPECIAL.sub(r"\\\1", value)


def _matcher(condition: LabelMatcher) -> str:
    op = _OPS[condition.op]
    if isinstance(condition.value, list):
        pattern = "|".join(regex_literal(v) for v in condition.value)
        return f"{condition.label}{op}{string(pattern)}"
    return f"{condition.label}{op}{string(condition.value)}"


def _sum(groups: str, inner: str) -> str:
    return f"sum by ({groups}) ({inner})" if groups else f"sum({inner})"
