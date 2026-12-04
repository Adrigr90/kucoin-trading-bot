"""Oracle's metrics of the instance, read by the server (E4d; B30, F2-A13), with a fake
Monitoring."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from kbot.ops import metricas
from kbot.ops.metricas import MINUTES, Point

END = datetime(2026, 12, 4, 5, 15, tzinfo=UTC)
INSTANCE = "ocid1.instance.oc1.eu-frankfurt-1.x"
COMPARTMENT = "ocid1.tenancy.oc1..y"


def _minutes(values: list[float]) -> list[Point]:
    start = END - metricas.WINDOW
    return [(start + timedelta(minutes=i), value) for i, value in enumerate(values)]


def test_the_95th_percentile_is_the_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert metricas.percentile(values, 0.95) == 95.0
    assert metricas.percentile([3.0, 1.0, 2.0], 0.95) == 3.0
    assert metricas.percentile([7.0], 0.95) == 7.0


def test_bytes_of_several_series_add_up_and_percentages_average() -> None:
    first = _minutes([100.0, 200.0])
    second = _minutes([1.0, 2.0])
    assert metricas.combine("NetworksBytesIn", [first, second]) == [101.0, 202.0]
    assert metricas.combine("MemoryUtilization", [first, second]) == [50.5, 101.0]


def test_fetch_asks_each_metric_of_the_instance_over_7_days_by_the_minute() -> None:
    asked: list[tuple[str, str, datetime, datetime]] = []

    def fake(compartment: str, mql: str, start: datetime, end: datetime) -> list[list[Point]]:
        asked.append((compartment, mql, start, end))
        if mql.startswith("CpuUtilization"):
            return []
        return [_minutes([30.0] * 10_000)]

    found = metricas.fetch(fake, COMPARTMENT, INSTANCE, END)
    assert [a[1] for a in asked] == [
        f'{m}[1m]{{resourceId = "{INSTANCE}"}}.mean()' for m in metricas.METRICS
    ]
    assert {(a[0], a[2], a[3]) for a in asked} == {(COMPARTMENT, END - timedelta(days=7), END)}
    assert found["CpuUtilization"] is None
    memory = found["MemoryUtilization"]
    assert memory is not None and memory.minutos == 10_000 and memory.p95 == 30.0


def _write(directory: Path, read_at: datetime, memory: list[float]) -> Path:
    found = {name: None for name in metricas.METRICS}
    found["MemoryUtilization"] = metricas.summarize(memory)
    return metricas.write(directory, read_at, INSTANCE, found)


def test_the_reading_is_written_whole_and_the_check_accepts_it(tmp_path: Path) -> None:
    path = _write(tmp_path, END, [37.0] * MINUTES)
    assert path.name == "2026-12-04.json"
    assert not list(tmp_path.glob("*.tmp"))
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["instancia"] == INSTANCE
    assert record["metricas"]["MemoryUtilization"]["p95"] == 37.0
    assert record["metricas"]["CpuUtilization"] is None
    assert metricas.check(tmp_path, END + timedelta(hours=35)) == []


@pytest.mark.parametrize(
    ("memory", "late", "expected"),
    [
        ([37.0] * MINUTES, timedelta(hours=37), "newest reading is from"),
        ([37.0] * (MINUTES // 2), timedelta(0), "covers 5040 of the 10080 minutes"),
        ([24.0] * MINUTES, timedelta(0), "under 25 %"),
    ],
)
def test_the_check_wants_a_fresh_full_reading_over_the_floor(
    tmp_path: Path, memory: list[float], late: timedelta, expected: str
) -> None:
    _write(tmp_path, END, memory)
    problems = metricas.check(tmp_path, END + late)
    assert len(problems) == 1 and expected in problems[0]


def test_the_check_without_readings_or_without_memory(tmp_path: Path) -> None:
    assert metricas.check(tmp_path / "missing", END) == [
        f"no reading of Oracle's metrics in {tmp_path / 'missing'}"
    ]
    metricas.write(tmp_path, END, INSTANCE, {name: None for name in metricas.METRICS})
    assert metricas.check(tmp_path, END) == [
        "the newest reading has no minute of MemoryUtilization"
    ]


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
