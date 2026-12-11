"""Write synthetic Prometheus metrics as OpenMetrics text for promtool.

The same anchor always gives the same output. Traffic shape and incident
windows match deploy/demo/postgres/seed.sql; see deploy/demo/DATA.md.

Usage: python generate.py OUTPUT_FILE   (DEMO_ANCHOR=YYYY-MM-DD optional)
"""

import math
import os
import random
import sys
from array import array
from datetime import UTC, date, datetime, timedelta
from typing import TextIO

SEED = 42
DAYS = 120
STEP = 300  # seconds between samples
SIGMA = 0.5  # log-normal latency spread
BUCKETS = (0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)
ERROR_KINDS = ("internal", "timeout", "upstream")

# (service, method): peak requests per second, median latency in seconds,
# success status, client error status.
ROUTES = {
    ("api", "GET"): (24.0, 0.08, "200", "404"),
    ("api", "POST"): (12.0, 0.08, "201", "400"),
    ("auth", "POST"): (12.0, 0.12, "200", "401"),
    ("billing", "GET"): (4.0, 0.20, "200", "404"),
    ("billing", "POST"): (4.0, 0.20, "201", "400"),
}
SERVICES = ("api", "auth", "billing")

# Offsets from the anchor; must match meta.incidents in the Postgres seed.
INCIDENTS = {
    "sso_outage": (timedelta(days=-40, hours=13), timedelta(days=-40, hours=16)),
    "api_errors": (
        timedelta(days=-3, hours=9),
        timedelta(days=-3, hours=10, minutes=30),
    ),
}


def anchor_from_env() -> datetime:
    value = os.environ.get("DEMO_ANCHOR") or datetime.now(UTC).date().isoformat()
    return datetime.combine(date.fromisoformat(value), datetime.min.time(), UTC)


def shape(at: datetime, progress: float) -> float:
    """Daily peak near 15:00 UTC, quieter weekends, 50% growth."""
    hour = at.hour + at.minute / 60
    daily = 0.35 + 0.65 * (0.5 - 0.5 * math.cos(2 * math.pi * (hour - 3) / 24))
    weekly = 0.6 if at.isoweekday() >= 6 else 1.0
    return daily * weekly * (1 + 0.5 * progress)


def normal_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


class Series:
    """Cumulative values for one series, one per sample time."""

    def __init__(self, labels: str) -> None:
        self.labels = labels
        self.values = array("d")
        self.total = 0.0

    def add(self, amount: float) -> None:
        self.total += amount
        self.values.append(self.total)


def labels(**pairs: str) -> str:
    return ",".join(f'{key}="{value}"' for key, value in pairs.items())


def generate(anchor: datetime, out: TextIO) -> None:
    rng = random.Random(SEED)
    start = anchor - timedelta(days=DAYS)
    count = DAYS * 24 * 3600 // STEP
    times = [start + timedelta(seconds=STEP * i) for i in range(count)]
    windows = {
        name: (anchor + begin, anchor + end) for name, (begin, end) in INCIDENTS.items()
    }

    def in_incident(name: str, at: datetime) -> bool:
        begin, end = windows[name]
        return begin <= at < end

    requests: dict[tuple[str, str, str], Series] = {}
    buckets: dict[tuple[str, str], list[Series]] = {}
    sums: dict[tuple[str, str], Series] = {}
    for (service, method), (_, _, ok, client_error) in ROUTES.items():
        for status in (ok, client_error, "500"):
            requests[service, method, status] = Series(
                labels(service=service, method=method, status=status)
            )
        buckets[service, method] = [
            Series(labels(service=service, method=method, le=str(le)))
            for le in (*BUCKETS, "+Inf")
        ]
        sums[service, method] = Series(labels(service=service, method=method))
    errors = {
        (service, kind): Series(labels(service=service, kind=kind))
        for service in SERVICES
        for kind in ERROR_KINDS
    }

    for i, at in enumerate(times):
        load = shape(at, i / count)
        server_errors: dict[str, int] = dict.fromkeys(SERVICES, 0)
        for (service, method), (rps, median, ok, client_error) in ROUTES.items():
            total = round(rps * STEP * load * (0.9 + 0.2 * rng.random()))
            error_rate, slowdown = 0.005, 1.0
            if service == "api" and in_incident("api_errors", at):
                error_rate, slowdown = 0.25, 6.0
            elif service == "auth" and in_incident("sso_outage", at):
                error_rate = 0.08
            n5xx = round(total * error_rate * (0.5 + rng.random()))
            n4xx = round(total * 0.03 * (0.8 + 0.4 * rng.random()))
            requests[service, method, ok].add(total - n5xx - n4xx)
            requests[service, method, client_error].add(n4xx)
            requests[service, method, "500"].add(n5xx)
            server_errors[service] += n5xx

            # Buckets are cumulative: le="0.5" counts every request <= 0.5s.
            # Latency is log-normal around the route's median.
            mid = median * slowdown * (0.9 + 0.2 * rng.random())
            for series, le in zip(buckets[service, method], BUCKETS, strict=False):
                series.add(round(total * normal_cdf(math.log(le / mid) / SIGMA)))
            buckets[service, method][-1].add(total)
            sums[service, method].add(total * mid * math.exp(SIGMA**2 / 2))

        for service, n5xx in server_errors.items():
            # During the SSO outage, auth errors are mostly upstream (the IdP).
            outage = service == "auth" and in_incident("sso_outage", at)
            internal_share, timeout_share = (0.05, 0.05) if outage else (0.6, 0.3)
            internal = round(n5xx * internal_share)
            timeout = min(n5xx - internal, round(n5xx * timeout_share))
            errors[service, "internal"].add(internal)
            errors[service, "timeout"].add(timeout)
            errors[service, "upstream"].add(n5xx - internal - timeout)

    stamps = [int(at.timestamp()) for at in times]
    seed_anchor = int(anchor.timestamp())

    out.write(
        "# HELP demo_seed_anchor_timestamp_seconds Anchor the data was built for.\n"
        "# TYPE demo_seed_anchor_timestamp_seconds gauge\n"
    )
    out.writelines(
        f"demo_seed_anchor_timestamp_seconds {seed_anchor} {ts}\n" for ts in stamps
    )

    out.write("# HELP http_requests Requests handled.\n# TYPE http_requests counter\n")
    for series in requests.values():
        write_series(out, "http_requests_total", series, stamps)

    out.write(
        "# HELP http_request_duration_seconds Request latency.\n"
        "# TYPE http_request_duration_seconds histogram\n"
    )
    for key, route_buckets in buckets.items():
        # Each histogram point is its buckets, count and sum at one time.
        for i, ts in enumerate(stamps):
            for series in route_buckets:
                out.write(
                    f"http_request_duration_seconds_bucket{{{series.labels}}}"
                    f" {series.values[i]:.0f} {ts}\n"
                )
            series_labels = sums[key].labels
            out.write(
                f"http_request_duration_seconds_count{{{series_labels}}}"
                f" {route_buckets[-1].values[i]:.0f} {ts}\n"
            )
            out.write(
                f"http_request_duration_seconds_sum{{{series_labels}}}"
                f" {sums[key].values[i]:.3f} {ts}\n"
            )

    out.write("# HELP errors Server errors by cause.\n# TYPE errors counter\n")
    for series in errors.values():
        write_series(out, "errors_total", series, stamps)
    out.write("# EOF\n")


def write_series(out: TextIO, name: str, series: Series, stamps: list[int]) -> None:
    out.writelines(
        f"{name}{{{series.labels}}} {value:.0f} {ts}\n"
        for value, ts in zip(series.values, stamps, strict=True)
    )


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    with open(sys.argv[1], "w", encoding="utf-8", buffering=1 << 20) as out:
        generate(anchor_from_env(), out)


if __name__ == "__main__":
    main()
