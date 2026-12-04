"""Oracle's metrics of the instance, read by the server (E4d; B30, F2-A13), with a fake
Monitoring. The memory is judged minute by minute (E4D-01), never by a percentile alone."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from kbot.ops import metricas
from kbot.ops.metricas import MINUTES, Point

END = datetime(2026, 12, 4, 5, 15, tzinfo=UTC)
START = END - metricas.WINDOW
INSTANCE = "ocid1.instance.oc1.eu-frankfurt-1.x"
COMPARTMENT = "ocid1.tenancy.oc1..y"


def _minutes(values: list[float | None]) -> list[Point]:
    """One point per minute from the start of the window; None leaves the minute empty."""
    return [
        (START + timedelta(minutes=i), value) for i, value in enumerate(values) if value is not None
    ]


def test_the_95th_percentile_is_the_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert metricas.percentile(values, 0.95) == 95.0
    assert metricas.percentile([3.0, 1.0, 2.0], 0.95) == 3.0
    assert metricas.percentile([7.0], 0.95) == 7.0


def test_the_counterexample_of_the_review_is_not_sustained() -> None:
    """E4D-01: 9,475 minutes at 19 % and 605 at 30 % give a 95th percentile of 30 %, and
    the memory was low almost all week."""
    values: list[float | None] = [19.0] * 9475 + [30.0] * 605
    points = _minutes(values)
    summary = metricas.summarize(points)
    assert summary is not None and summary.p95 == 30.0
    judged = metricas.sustained(points, START)
    assert (judged.buenos, judged.bajos, judged.sin_dato) == (605, 9475, 0)
    assert not judged.cumple


@pytest.mark.parametrize(
    ("values", "good", "longest", "holds"),
    [
        ([30.0] * MINUTES, MINUTES, 0, True),
        # 504 bad minutes in runs of 252: 9,576 good, the 95 % exactly.
        ([30.0] * 4788 + [10.0] * 252 + [30.0] * 4788 + [10.0] * 252, 9576, 252, True),
        # One bad minute more: 9,575 good.
        ([30.0] * 4787 + [10.0] * 253 + [30.0] * 4788 + [10.0] * 252, 9575, 253, False),
        # A gap counts like low values: 360 minutes without data is the longest allowed.
        ([30.0] * 5000 + [None] * 360 + [30.0] * 4720, 9720, 360, True),
        ([30.0] * 5000 + [None] * 361 + [30.0] * 4719, 9719, 361, False),
        # Low and missing together make one run.
        ([30.0] * 5000 + [10.0] * 200 + [None] * 161 + [30.0] * 4719, 9719, 361, False),
        # 25 % exactly is good.
        ([25.0] * MINUTES, MINUTES, 0, True),
        # No data at all.
        ([None] * MINUTES, 0, MINUTES, False),
    ],
)
def test_sustained_memory_counts_each_minute(
    values: list[float | None], good: int, longest: int, holds: bool
) -> None:
    judged = metricas.sustained(_minutes(values), START)
    assert judged.buenos == good
    assert judged.tramo_malo_mas_largo == longest
    assert judged.buenos + judged.bajos + judged.sin_dato == MINUTES
    assert judged.cumple is holds


def test_points_outside_the_window_do_not_count() -> None:
    inside = _minutes([30.0] * MINUTES)
    outside = [(START - timedelta(minutes=1), 99.0), (END, 99.0)]
    judged = metricas.sustained(outside + inside, START)
    assert judged.buenos == MINUTES and judged.cumple


def test_bytes_of_several_series_add_up_and_percentages_average() -> None:
    first = _minutes([100.0, 200.0])
    second = _minutes([1.0, 2.0])
    assert [v for _, v in metricas.combine("NetworksBytesIn", [first, second])] == [101.0, 202.0]
    assert [v for _, v in metricas.combine("MemoryUtilization", [first, second])] == [50.5, 101.0]


def test_fetch_asks_each_metric_of_the_instance_over_7_days_by_the_minute() -> None:
    asked: list[tuple[str, str, datetime, datetime]] = []

    def fake(compartment: str, mql: str, start: datetime, end: datetime) -> list[list[Point]]:
        asked.append((compartment, mql, start, end))
        if mql.startswith("CpuUtilization"):
            return []
        return [_minutes([30.0] * 10)]

    found = metricas.fetch(fake, COMPARTMENT, INSTANCE, END)
    assert [a[1] for a in asked] == [
        f'{m}[1m]{{resourceId = "{INSTANCE}"}}.mean()' for m in metricas.METRICS
    ]
    assert {(a[0], a[2], a[3]) for a in asked} == {(COMPARTMENT, START, END)}
    assert found["CpuUtilization"] == [] and len(found["MemoryUtilization"]) == 10


def _write(directory: Path, read_at: datetime, memory: list[float | None]) -> Path:
    found = {name: [] for name in metricas.METRICS}
    start = read_at - metricas.WINDOW
    found["MemoryUtilization"] = [
        (start + timedelta(minutes=i), v) for i, v in enumerate(memory) if v is not None
    ]
    return metricas.write(directory, metricas.record(read_at, INSTANCE, found))


def test_the_reading_is_written_whole_and_the_check_accepts_it(tmp_path: Path) -> None:
    path = _write(tmp_path, END, [37.0] * MINUTES)
    assert path.name == "2026-12-04.json"
    assert not list(tmp_path.glob("*.tmp"))
    reading = json.loads(path.read_text(encoding="utf-8"))
    assert reading["instancia"] == INSTANCE
    assert reading["metricas"]["MemoryUtilization"]["p95"] == 37.0
    assert reading["metricas"]["CpuUtilization"] is None
    assert reading["memoria_sostenida"] == {
        "buenos": MINUTES,
        "bajos": 0,
        "sin_dato": 0,
        "tramo_malo_mas_largo": 0,
        "cumple": True,
    }
    assert metricas.check(tmp_path, END + timedelta(hours=35)) == []


def test_the_check_wants_a_fresh_reading(tmp_path: Path) -> None:
    _write(tmp_path, END, [37.0] * MINUTES)
    problems = metricas.check(tmp_path, END + timedelta(hours=37))
    assert len(problems) == 1 and "newest reading is from" in problems[0]


def test_the_check_fails_the_counterexample_and_says_why(tmp_path: Path) -> None:
    _write(tmp_path, END, [19.0] * 9475 + [30.0] * 605)
    (problem,) = metricas.check(tmp_path, END)
    assert "605 of 10080 minutes" in problem and "9475 under it" in problem
    assert "0 without a value" in problem and "longest run of bad minutes 9475" in problem


def test_the_check_without_readings_or_without_memory(tmp_path: Path) -> None:
    assert metricas.check(tmp_path / "missing", END) == [
        f"no reading of Oracle's metrics in {tmp_path / 'missing'}"
    ]
    _write(tmp_path, END, [])
    (problem,) = metricas.check(tmp_path, END)
    assert f"0 of {MINUTES} minutes" in problem and f"{MINUTES} without a value" in problem


def test_the_check_reads_the_newest_day_and_prune_keeps_90_days(tmp_path: Path) -> None:
    _write(tmp_path, END - timedelta(days=1), [10.0] * MINUTES)
    _write(tmp_path, END, [37.0] * MINUTES)
    assert metricas.check(tmp_path, END) == []
    old = tmp_path / f"{(date(2026, 12, 4) - timedelta(days=91)).isoformat()}.json"
    old.write_text("{}", encoding="utf-8")
    kept = tmp_path / f"{(date(2026, 12, 4) - timedelta(days=90)).isoformat()}.json"
    kept.write_text("{}", encoding="utf-8")
    assert metricas.prune(tmp_path, date(2026, 12, 4)) == [old]
    assert kept.exists()


def test_metadata_asks_version_2_with_its_header() -> None:
    seen = []

    class Answer:
        def __enter__(self) -> Answer:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return INSTANCE.encode("ascii") + b"\n"

    def opener(request: object, timeout: float) -> Answer:
        seen.append((request, timeout))
        return Answer()

    assert metricas.metadata("id", opener) == INSTANCE
    request, timeout = seen[0]
    assert request.full_url == "http://169.254.169.254/opc/v2/instance/id"  # type: ignore[attr-defined]
    assert request.get_header("Authorization") == "Bearer Oracle"  # type: ignore[attr-defined]
    assert timeout == 10


def test_network_counters_become_bytes_per_minute() -> None:
    """Oracle gives NetworksBytes* as counters that only grow: each minute keeps what it grew;
    a gap of more than one minute or a counter that goes down gives nothing."""
    points = [
        (START, 1000.0),
        (START + timedelta(minutes=1), 1600.0),
        (START + timedelta(minutes=2), 1700.0),
        (START + timedelta(minutes=4), 2000.0),  # two minutes after: skipped
        (START + timedelta(minutes=5), 50.0),  # went down, a restart: skipped
        (START + timedelta(minutes=6), 80.0),
    ]
    assert metricas.per_minute(points) == [
        (START + timedelta(minutes=1), 600.0),
        (START + timedelta(minutes=2), 100.0),
        (START + timedelta(minutes=6), 30.0),
    ]

    def fake(compartment: str, mql: str, start: datetime, end: datetime) -> list[list[Point]]:
        return [points] if mql.startswith("Networks") else [_minutes([30.0] * 3)]

    found = metricas.fetch(fake, COMPARTMENT, INSTANCE, END)
    assert [v for _, v in found["NetworksBytesIn"]] == [600.0, 100.0, 30.0]
    assert [v for _, v in found["MemoryUtilization"]] == [30.0] * 3


def test_the_reading_keeps_the_memory_series_minute_by_minute(tmp_path: Path) -> None:
    """E4D-03: the series itself, for the correlation with /proc."""
    path = _write(tmp_path, END, [37.0, None, 12.5] + [30.0] * (MINUTES - 3))
    reading = json.loads(path.read_text(encoding="utf-8"))
    serie = reading["serie_memoria"]
    assert serie["desde"] == START.isoformat() and serie["paso_s"] == 60
    assert len(serie["valores"]) == MINUTES
    assert serie["valores"][:4] == [37.0, None, 12.5, 30.0]
