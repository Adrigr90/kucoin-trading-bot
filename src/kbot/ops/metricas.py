"""Oracle's metrics of the instance, read by the server every day (02 §13.1, point 5, E4d;
B30, F2-A13).

    python -m kbot.ops.metricas leer        the last 7 days, by the minute, to a JSON file
    python -m kbot.ops.metricas comprobar   the check of 04_verificar.sh

``kbot-metricas.service`` runs it as kbot_upload, the only service user the metadata guard
lets reach the instance metadata (E4-D04): from there it takes the instance and its
compartment, and the SDK the instance principal. The policy gives that principal
``read metrics`` on the namespace ``oci_computeagent`` only; nothing is written to Oracle.

The rule of B30 stays: the memory according to Oracle, at least 25 %, never with artificial
load. Oracle reclaims an idle instance only when CPU, network and memory are all below 20 %
over 7 days, so the memory alone at 25 % is enough. The network is kept in bytes: Oracle
does not document how it turns it into a percentage.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

DIRECTORY = Path("/var/lib/kbot-metricas")
REGION = "eu-frankfurt-1"
NAMESPACE = "oci_computeagent"
METRICS = ("CpuUtilization", "MemoryUtilization", "NetworksBytesIn", "NetworksBytesOut")
WINDOW = timedelta(days=7)  # by the minute, Monitoring returns up to 7 days
MINUTES = 7 * 24 * 60
COVERAGE = 0.9  # the check: at least this share of the minutes of the memory
MEMORY_FLOOR = 25.0  # the rule of B30, with margin over the 20 % of Oracle
FRESH = timedelta(hours=36)
KEEP_DAYS = 90
METADATA = "http://169.254.169.254/opc/v2/instance/"
POLICY = (
    "Allow dynamic-group 'Default'/'kbot-servidor' to read metrics in tenancy "
    "where target.metrics.namespace='oci_computeagent'"
)


class MetricsError(Exception):
    """The reading could not be made; the message says why and what to do."""


def percentile(values: list[float], fraction: float) -> float:
    """Nearest rank: the smallest value with at least ``fraction`` of them at or below it."""
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


@dataclass(frozen=True)
class Summary:
    minutos: int
    p95: float
    media: float
    minimo: float
    maximo: float


def summarize(values: list[float]) -> Summary | None:
    if not values:
        return None
    return Summary(
        minutos=len(values),
        p95=percentile(values, 0.95),
        media=sum(values) / len(values),
        minimo=min(values),
        maximo=max(values),
    )


def metadata(path: str, opener: Callable[..., Any] = urllib.request.urlopen) -> str:
    """One text value of the instance metadata (version 2, with its header)."""
    request = urllib.request.Request(  # noqa: S310 - the fixed link-local address
        METADATA + path, headers={"Authorization": "Bearer Oracle"}
    )
    with opener(request, timeout=10) as answer:
        return str(answer.read().decode("ascii")).strip()


def query(metric: str, instance: str) -> str:
    return f'{metric}[1m]{{resourceId = "{instance}"}}.mean()'


Point = tuple[datetime, float]
Fetch = Callable[[str, str, datetime, datetime], list[list[Point]]]


def combine(metric: str, series: list[list[Point]]) -> list[float]:
    """One value per minute: the bytes of several series (one per network interface, if
    Oracle gives them apart) are added; a percentage is averaged."""
    minutes: dict[datetime, list[float]] = {}
    for points in series:
        for instant, value in points:
            minutes.setdefault(instant, []).append(value)
    add = metric.startswith("NetworksBytes")
    return [
        sum(values) if add else sum(values) / len(values) for _, values in sorted(minutes.items())
    ]


def fetch(
    fetcher: Fetch, compartment: str, instance: str, end: datetime
) -> dict[str, Summary | None]:
    """Each metric's minutes of the window that ends at ``end``, summarized."""
    start = end - WINDOW
    return {
        metric: summarize(
            combine(metric, fetcher(compartment, query(metric, instance), start, end))
        )
        for metric in METRICS
    }


def oracle_client() -> Fetch:
    """``SummarizeMetricsData`` as the instance principal, without retries of the SDK."""
    import oci  # the SDK, as in kbot.upload

    signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
    none = oci.retry.NoneRetryStrategy()
    client = oci.monitoring.MonitoringClient(
        {"region": REGION}, signer=signer, retry_strategy=none, timeout=(10.0, 120.0)
    )

    def call(compartment: str, mql: str, start: datetime, end: datetime) -> list[list[Point]]:
        details = oci.monitoring.models.SummarizeMetricsDataDetails(
            namespace=NAMESPACE, query=mql, start_time=start, end_time=end, resolution="1m"
        )
        try:
            answer = client.summarize_metrics_data(compartment, details, retry_strategy=none)
        except oci.exceptions.ServiceError as error:
            if error.status in (401, 403, 404):
                raise MetricsError(
                    f"Monitoring refused the reading ({error.status} {error.code}): the policy "
                    f"of the dynamic group needs the statement: {POLICY}"
                ) from error
            raise MetricsError(f"Monitoring failed: {error.status} {error.code}") from error
        return [
            [(point.timestamp, float(point.value)) for point in series.aggregated_datapoints]
            for series in answer.data
        ]

    return call


def _filename(day: date) -> str:
    return f"{day.isoformat()}.json"


def write(
    directory: Path, read_at: datetime, instance: str, found: dict[str, Summary | None]
) -> Path:
    """The reading of the day, written to a temporary file, synced and renamed."""
    record = {
        "leida": read_at.isoformat(),
        "desde": (read_at - WINDOW).isoformat(),
        "hasta": read_at.isoformat(),
        "instancia": instance,
        "minutos_de_la_ventana": MINUTES,
        "metricas": {
            name: None if summary is None else summary.__dict__ for name, summary in found.items()
        },
    }
    path = directory / _filename(read_at.date())
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    return path


def prune(directory: Path, today: date, keep: int = KEEP_DAYS) -> list[Path]:
    removed = []
    for path in sorted(directory.glob("*.json")):
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if day < today - timedelta(days=keep):
            path.unlink()
            removed.append(path)
    return removed


def newest(directory: Path) -> dict[str, Any] | None:
    readings = []
    for path in directory.glob("*.json") if directory.is_dir() else []:
        try:
            date.fromisoformat(path.stem)
        except ValueError:
            continue
        readings.append(path)
    if not readings:
        return None
    record: dict[str, Any] = json.loads(max(readings).read_text(encoding="utf-8"))
    return record


def check(directory: Path, now: datetime) -> list[str]:
    """The problems the check of 04_verificar.sh reports."""
    record = newest(directory)
    if record is None:
        return [f"no reading of Oracle's metrics in {directory}"]
    problems = []
    read_at = datetime.fromisoformat(record["leida"])
    if now - read_at > FRESH:
        problems.append(f"the newest reading is from {read_at.isoformat()}, {now - read_at} ago")
    memory = record["metricas"].get("MemoryUtilization")
    if memory is None:
        problems.append("the newest reading has no minute of MemoryUtilization")
        return problems
    if memory["minutos"] < COVERAGE * MINUTES:
        problems.append(
            f"MemoryUtilization covers {memory['minutos']} of the {MINUTES} minutes of 7 days "
            f"(at least {COVERAGE:.0%})"
        )
    if memory["p95"] < MEMORY_FLOOR:
        problems.append(
            f"the 95th percentile of MemoryUtilization over 7 days is {memory['p95']:.1f} %, "
            f"under {MEMORY_FLOOR:.0f} % (B30: never artificial load; D01 applies)"
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Oracle's metrics of the instance (E4d, B30)")
    parser.add_argument("--dir", type=Path, default=DIRECTORY)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("leer", help="read the last 7 days and write the reading of the day")
    commands.add_parser("comprobar", help="the check of 04_verificar.sh")
    arguments = parser.parse_args(argv)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    if arguments.command == "leer":
        try:
            instance = metadata("id")
            compartment = metadata("compartmentId")
            found = fetch(oracle_client(), compartment, instance, now)
        except MetricsError as error:
            print(f"FAIL {error}", file=sys.stderr)
            return 1
        path = write(arguments.dir, now, instance, found)
        prune(arguments.dir, now.date())
        for name, summary in found.items():
            text = (
                "no data"
                if summary is None
                else (f"{summary.minutos} min, p95 {summary.p95:.2f}, media {summary.media:.2f}")
            )
            print(f"{name}: {text}")
        print(f"written: {path}")
        return 0
    problems = check(arguments.dir, datetime.now(UTC))
    for problem in problems:
        print(f"FAIL {problem}")
    if not problems:
        print("OK   Oracle's memory of the instance, 95th percentile of 7 days, at least 25 %")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
