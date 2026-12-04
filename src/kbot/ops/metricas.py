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
over 7 days, so the memory alone at 25 % is enough. Whether it holds is decided minute by
minute, not by a percentile (E4D-01): of the 10,080 minutes of the window, at least 95 % must
have a value of at least 25 %, a minute without a value counts against, and no run of bad
minutes may pass 6 hours. The 95th percentile, the mean and the extremes are kept as
information. The network is kept in bytes: Oracle does not document how it turns it into a
percentage.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

DIRECTORY = Path("/var/lib/kbot-metricas")
REGION = "eu-frankfurt-1"
NAMESPACE = "oci_computeagent"
MEMORY = "MemoryUtilization"
METRICS = ("CpuUtilization", MEMORY, "NetworksBytesIn", "NetworksBytesOut")
WINDOW = timedelta(days=7)  # by the minute, Monitoring returns up to 7 days
MINUTES = 7 * 24 * 60
MEMORY_FLOOR = 25.0  # a good minute: at least this, with margin over the 20 % of Oracle
GOOD_SHARE = 0.95  # of the minutes of the window
LONGEST_BAD = 6 * 60  # minutes in a row without a good value, at most
FRESH = timedelta(hours=36)
KEEP_DAYS = 90
METADATA = "http://169.254.169.254/opc/v2/instance/"
POLICY = (
    "Allow dynamic-group 'Default'/'kbot-servidor' to read metrics in tenancy "
    "where target.metrics.namespace='oci_computeagent'"
)

Point = tuple[datetime, float]
Fetch = Callable[[str, str, datetime, datetime], list[list[Point]]]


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


def summarize(points: list[Point]) -> Summary | None:
    values = [value for _, value in points]
    if not values:
        return None
    return Summary(
        minutos=len(values),
        p95=percentile(values, 0.95),
        media=sum(values) / len(values),
        minimo=min(values),
        maximo=max(values),
    )


@dataclass(frozen=True)
class Sustained:
    """The memory minute by minute over the window (E4D-01)."""

    buenos: int  # with a value of at least the floor
    bajos: int  # with a value under the floor
    sin_dato: int  # without any value
    tramo_malo_mas_largo: int  # minutes in a row that are low or without a value
    cumple: bool


def sustained(points: list[Point], start: datetime) -> Sustained:
    """Each minute of the window that begins at ``start`` is good only with a value of at least
    the floor: a minute without a value counts against, like a low one."""
    values: dict[int, float] = {}
    for instant, value in points:
        slot = int((instant - start).total_seconds() // 60)
        if 0 <= slot < MINUTES:
            values[slot] = value
    good = low = longest = run = 0
    for slot in range(MINUTES):
        value = values.get(slot)
        if value is not None and value >= MEMORY_FLOOR:
            good += 1
            run = 0
            continue
        if value is not None:
            low += 1
        run += 1
        longest = max(longest, run)
    return Sustained(
        buenos=good,
        bajos=low,
        sin_dato=MINUTES - good - low,
        tramo_malo_mas_largo=longest,
        cumple=good >= math.ceil(GOOD_SHARE * MINUTES) and longest <= LONGEST_BAD,
    )


def series(points: list[Point], start: datetime) -> list[float | None]:
    """One slot per minute of the window, in order, with its value or None."""
    slots: list[float | None] = [None] * MINUTES
    for instant, value in points:
        slot = int((instant - start).total_seconds() // 60)
        if 0 <= slot < MINUTES:
            slots[slot] = value
    return slots


def metadata(path: str, opener: Callable[..., Any] = urllib.request.urlopen) -> str:
    """One text value of the instance metadata (version 2, with its header)."""
    request = urllib.request.Request(  # noqa: S310 - the fixed link-local address
        METADATA + path, headers={"Authorization": "Bearer Oracle"}
    )
    with opener(request, timeout=10) as answer:
        return str(answer.read().decode("ascii")).strip()


def query(metric: str, instance: str) -> str:
    return f'{metric}[1m]{{resourceId = "{instance}"}}.mean()'


def combine(metric: str, series: list[list[Point]]) -> list[Point]:
    """One value per minute: the bytes of several series (one per network interface, if
    Oracle gives them apart) are added; a percentage is averaged."""
    minutes: dict[datetime, list[float]] = {}
    for points in series:
        for instant, value in points:
            minutes.setdefault(instant, []).append(value)
    add = metric.startswith("NetworksBytes")
    return [
        (instant, sum(values) if add else sum(values) / len(values))
        for instant, values in sorted(minutes.items())
    ]


def per_minute(points: list[Point]) -> list[Point]:
    """Oracle gives NetworksBytesIn and NetworksBytesOut as counters that only grow
    (observed when E4d was installed: hundreds of GB). Each minute keeps what the counter
    grew since the minute before; a pair that is not one minute apart, or where the
    counter went down (a restart), gives nothing."""
    return [
        (after, value - before_value)
        for (before, before_value), (after, value) in itertools.pairwise(points)
        if after - before == timedelta(minutes=1) and value >= before_value
    ]


def fetch(fetcher: Fetch, compartment: str, instance: str, end: datetime) -> dict[str, list[Point]]:
    """Each metric's minutes of the window that ends at ``end``."""
    start = end - WINDOW
    return {
        metric: (per_minute if metric.startswith("NetworksBytes") else list)(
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


def record(read_at: datetime, instance: str, found: dict[str, list[Point]]) -> dict[str, Any]:
    """What a reading keeps: each metric summarized, and the memory minute by minute."""
    start = read_at - WINDOW
    summaries = {name: summarize(points) for name, points in found.items()}
    return {
        "leida": read_at.isoformat(),
        "desde": start.isoformat(),
        "hasta": read_at.isoformat(),
        "instancia": instance,
        "minutos_de_la_ventana": MINUTES,
        "metricas": {
            name: None if summary is None else asdict(summary)
            for name, summary in summaries.items()
        },
        "memoria_sostenida": asdict(sustained(found.get(MEMORY, []), start)),
        # The series itself, for the correlation of E5 with /proc (E4D-03): one value per
        # minute of the window from its start, None where Oracle gave none.
        "serie_memoria": {
            "desde": start.isoformat(),
            "paso_s": 60,
            "valores": series(found.get(MEMORY, []), start),
        },
    }


def _filename(day: date) -> str:
    return f"{day.isoformat()}.json"


def write(directory: Path, reading: dict[str, Any]) -> Path:
    """The reading of the day, written to a temporary file, synced and renamed."""
    path = directory / _filename(datetime.fromisoformat(reading["leida"]).date())
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(reading, handle, indent=2, sort_keys=True)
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
    found: dict[str, Any] = json.loads(max(readings).read_text(encoding="utf-8"))
    return found


def check(directory: Path, now: datetime) -> list[str]:
    """The problems the check of 04_verificar.sh reports: an old reading, or memory that was
    not sustained over its 7 days."""
    reading = newest(directory)
    if reading is None:
        return [f"no reading of Oracle's metrics in {directory}"]
    problems = []
    read_at = datetime.fromisoformat(reading["leida"])
    if now - read_at > FRESH:
        problems.append(f"the newest reading is from {read_at.isoformat()}, {now - read_at} ago")
    memory = reading["memoria_sostenida"]
    if not memory["cumple"]:
        problems.append(
            f"{MEMORY} was not sustained over 7 days: {memory['buenos']} of {MINUTES} minutes "
            f"at {MEMORY_FLOOR:.0f} % or more (at least {GOOD_SHARE:.0%}), {memory['bajos']} "
            f"under it, {memory['sin_dato']} without a value, and the longest run of bad "
            f"minutes {memory['tramo_malo_mas_largo']} (at most {LONGEST_BAD}). B30: never "
            "artificial load; D01 applies"
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Oracle's metrics of the instance (E4d, B30)")
    parser.add_argument("--dir", type=Path, default=DIRECTORY)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("leer", help="read the last 7 days and write the reading of the day")
    commands.add_parser("comprobar", help="the check of 04_verificar.sh")
    arguments = parser.parse_args(argv)
    if arguments.command == "leer":
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        try:
            instance = metadata("id")
            compartment = metadata("compartmentId")
            found = fetch(oracle_client(), compartment, instance, now)
        except MetricsError as error:
            print(f"FAIL {error}", file=sys.stderr)
            return 1
        reading = record(now, instance, found)
        path = write(arguments.dir, reading)
        prune(arguments.dir, now.date())
        for name, summary in reading["metricas"].items():
            text = (
                "no data"
                if summary is None
                else (
                    f"{summary['minutos']} min, p95 {summary['p95']:.2f}, "
                    f"media {summary['media']:.2f}, mínimo {summary['minimo']:.2f}"
                )
            )
            print(f"{name}: {text}")
        print(f"memoria sostenida: {reading['memoria_sostenida']}")
        print(f"written: {path}")
        return 0
    problems = check(arguments.dir, datetime.now(UTC))
    for problem in problems:
        print(f"FAIL {problem}")
    if not problems:
        print("OK   Oracle's memory of the instance, sustained over 7 days at 25 % or more")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
