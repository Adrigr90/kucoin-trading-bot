"""The invariants of E4d under random inputs and faults (02 §13.1, point 5), with Hypothesis.

* The sustained memory (E4D-01) equals an independent reference written differently, for
  any mix of good, low and missing minutes; and a missing minute never helps.
* A consumption file cut at any byte (a crash in the middle of a write) reads as a prefix
  of what was written: never a row that was not written.
* The CPU of the summary is never negative and never more than the elapsed time allows,
  whatever the counters do between samples (restarts included).
* The disk growth of the summary is the free space at the start minus at the end.
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from pathlib import Path

import hypothesis.strategies as st
from hypothesis import HealthCheck, given, settings

from kbot.ops import consumo, metricas
from kbot.ops.consumo import MACHINE, Row

START = datetime(2026, 11, 27, 5, 15, tzinfo=UTC)
MINUTES = metricas.MINUTES

# A week as runs of (kind, length): kind 0 good, 1 low, 2 missing.
runs = st.lists(st.tuples(st.integers(0, 2), st.integers(1, 2000)), min_size=1, max_size=30)


def _week(spec: list[tuple[int, int]]) -> list[int]:
    kinds = [kind for kind, length in spec for _ in range(length)]
    return (kinds + [0] * MINUTES)[:MINUTES]


def _points(kinds: list[int]) -> list[metricas.Point]:
    value = {0: 25.0, 1: 24.99}
    return [
        (START + timedelta(minutes=i), value[kind]) for i, kind in enumerate(kinds) if kind != 2
    ]


def _reference(kinds: list[int]) -> tuple[int, int, int, int, bool]:
    good = kinds.count(0)
    bad_runs = [
        len(list(group)) for is_bad, group in itertools.groupby(k != 0 for k in kinds) if is_bad
    ]
    longest = max(bad_runs, default=0)
    holds = good * 100 >= 95 * MINUTES and longest <= 360
    return good, kinds.count(1), kinds.count(2), longest, holds


@settings(max_examples=150, deadline=None)
@given(runs)
def test_sustained_memory_matches_an_independent_reference(spec: list[tuple[int, int]]) -> None:
    kinds = _week(spec)
    judged = metricas.sustained(_points(kinds), START)
    assert (
        judged.buenos,
        judged.bajos,
        judged.sin_dato,
        judged.tramo_malo_mas_largo,
        judged.cumple,
    ) == _reference(kinds)


@settings(max_examples=100, deadline=None)
@given(runs, st.integers(0, MINUTES - 1))
def test_a_missing_minute_never_helps(spec: list[tuple[int, int]], where: int) -> None:
    """Turning a good minute into a missing one never makes the week pass."""
    kinds = _week(spec)
    if kinds[where] != 0:
        return
    before = metricas.sustained(_points(kinds), START)
    kinds[where] = 2
    after = metricas.sustained(_points(kinds), START)
    assert after.buenos == before.buenos - 1
    assert after.tramo_malo_mas_largo >= before.tramo_malo_mas_largo
    assert not (after.cumple and not before.cumple)


@settings(
    max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(st.integers(1, 4), st.data())
def test_a_file_cut_at_any_byte_reads_as_a_prefix(
    tmp_path_factory: object, samples: int, data: st.DataObject
) -> None:
    directory = Path(tmp_path_factory.mktemp("cut"))  # type: ignore[attr-defined]
    written: list[Row] = []
    for n in range(samples):
        instant = START + timedelta(minutes=5 * n)
        rows = [Row(instant, MACHINE, "cpu_ticks", 1000 * n + i) for i in range(3)]
        consumo.append(directory, rows)
        written += rows
    (path,) = directory.iterdir()
    content = path.read_bytes()
    cut = data.draw(st.integers(0, len(content)))
    path.write_bytes(content[:cut])
    read = list(consumo.read([path]))
    assert read == written[: len(read)]


counters = st.lists(
    st.tuples(st.integers(1, 3600), st.integers(0, 10**12)), min_size=2, max_size=12
)


@settings(max_examples=150, deadline=None)
@given(counters)
def test_the_cpu_of_the_summary_is_never_negative_nor_impossible(
    steps: list[tuple[int, int]],
) -> None:
    rows: list[Row] = []
    instant = START
    total = idle = 0
    for seconds, usage in steps:
        instant += timedelta(seconds=seconds)
        total += seconds * 100
        idle += seconds * 50
        rows += [
            Row(instant, "svc-ingest", "activo", 1),
            Row(instant, "svc-ingest", "cpu_usec", usage),
            Row(instant, MACHINE, "cpu_ticks", total),
            Row(instant, MACHINE, "cpu_ticks_inactiva", idle),
            Row(instant, MACHINE, "memoria_total", 100),
            Row(instant, MACHINE, "memoria_disponible", 40),
        ]
    scopes = consumo.summarize(rows)
    expected = []
    for (_, before), (seconds, after) in itertools.pairwise(steps):
        if after >= before:
            expected.append(100 * (after - before) / (seconds * 1_000_000))
    assert scopes["svc-ingest"].cpu == expected
    assert all(value >= 0 for value in scopes["svc-ingest"].cpu)
    assert scopes[MACHINE].cpu == [50.0] * (len(steps) - 1)


@settings(max_examples=100, deadline=None)
@given(st.lists(st.integers(0, 10**12), min_size=1, max_size=10))
def test_the_disk_growth_is_the_free_space_at_the_start_minus_at_the_end(
    free: list[int],
) -> None:
    rows = [
        Row(START + timedelta(minutes=5 * i), MACHINE, "libre_datos_bytes", value)
        for i, value in enumerate(free)
    ]
    scope = consumo.summarize(rows)[MACHINE]
    assert scope.libre_inicio["libre_datos_bytes"] == free[0]
    assert scope.libre_fin["libre_datos_bytes"] == free[-1]
    text = consumo.report(consumo.summarize(rows), START, START + timedelta(hours=1))
    assert f"datos {(free[0] - free[-1]) / 2**20:+.0f} MiB" in text
