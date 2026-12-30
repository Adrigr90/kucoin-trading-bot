"""The cycle of ``svc-strategy`` by groups, and its loop as a service (``02`` §7.8.4; F5-E7a).

Rules, as "SE n | what failed":
  SE1 what expires first is written first: the day in progress before the others, and in a day the
      ficha with the shortest execution candle;
  SE2 each group, a day and a ficha, is written whole when it is finished, and all of them come
      from the same view: a whole cycle writes the signals of the engine;
  SE3 its state changes after its confirmation, never before: a cycle that is cut, wherever it is,
      leaves the groups that it finished, and the next one the others and nothing else;
  SE4 systemd is told at the end of each cycle, good or bad, and never in the middle; after three
      bad ones in a row the service ends with an error.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from kbot.core.systemd import VIVO
from kbot.strategies.__main__ import girar
from kbot.strategies.breakout import Breakout
from kbot.strategies.ficha import Ficha
from kbot.strategies.service import Cycle, Service, View
from kbot.strategies.trend import Trend
from tests.unit.procesos.reloj import T0, RelojFalso
from tests.unit.strategies.recorder import COMMIT, Recorder, written_rows
from tests.unit.strategies.support import short_fichas
from tests.unit.strategies.test_service import BTC, D2, D3, ETH, at, expected, recorder_with

DAY = timedelta(days=1)
LONGER = {"context": "4h", "signal": "1h", "execution": "15m", "trigger_candles": 4}
Order = list[tuple[date, str]]


def fichas() -> list[Ficha]:
    """In the order of the service: the one of 5 min is the last one."""
    trend, breakout, reversion = short_fichas()
    return [
        Trend(replace(trend.params, **LONGER)),
        Breakout(replace(breakout.params, **LONGER)),
        reversion,
    ]


@pytest.fixture(scope="module")
def whole() -> tuple[Recorder, dict[Any, Any]]:
    """What there is, and what a whole cycle writes of it."""
    recorder = recorder_with(fichas())
    Service(fichas(), COMMIT).cycle(recorder.open_view, recorder.write, NOW)
    written, recorder.written = recorder.written, {}
    return recorder, written


NOW = at(D3, 21, 1, 30)
CORTE = NOW - timedelta(minutes=1)
TODAY, YESTERDAY, BEFORE = (day.date() for day in (D3, D2, D2 - DAY))
TREND, BREAKOUT, REVERSION = (f.family for f in fichas())
LAST = [REVERSION, TREND, BREAKOUT]


class Escritor:
    """What is written, group after group; it fails at one of them, before or after writing it."""

    def __init__(self, recorder: Recorder, service: Service) -> None:
        self.recorder, self.service = recorder, service
        self.groups: list[list[dict[str, Any]]] = []
        self.known: list[set[tuple[str, date]]] = []  # the states that there were at each one
        self.views = 0
        self.falla: int | None = None
        self.escrito = False

    @contextmanager
    def open_view(self, corte: datetime) -> Iterator[View]:
        self.views += 1
        with self.recorder.open_view(corte) as view:
            yield view

    def write(self, rows: list[dict[str, Any]]) -> None:
        self.known.append({(key[0], key[3]) for key in self.service.done})
        here = len(self.groups) == self.falla
        if not here or self.escrito:
            self.recorder.write(rows)
        self.groups.append(rows)
        if here:
            raise RuntimeError("cut")

    def orden(self) -> Order:
        """The day and the ficha of each group with signals."""
        found = [{(r["signal_at"].date(), r["family"]) for r in rows} for rows in self.groups]
        assert all(len(one) <= 1 for one in found), f"SE2 | a group of several: {found}"
        return [next(iter(one)) for one in found if one]


def cycle(recorder: Recorder, now: datetime = NOW, **cut: Any) -> tuple[Service, Escritor]:
    service = Service(fichas(), COMMIT)
    writer = Escritor(recorder, service)
    for name, value in cut.items():
        setattr(writer, name, value)
    run(service, writer, now)
    return service, writer


def run(service: Service, writer: Escritor, now: datetime = NOW) -> Cycle | None:
    try:
        return service.cycle(writer.open_view, writer.write, now)
    except RuntimeError as error:
        assert str(error) == "cut", f"SE3 | {error}"
        return None


def test_what_expires_first_is_written_first(whole: tuple[Recorder, dict[Any, Any]]) -> None:
    recorder, written = whole
    recorder.written = {}
    _, writer = cycle(recorder)
    want = [(day, f) for day in (TODAY, YESTERDAY, BEFORE) for f in LAST]
    signals = {(r["signal_at"].date(), r["family"]) for r in written.values()}
    assert {f for _, f in signals} == set(LAST) and len(signals) >= 6, "the case needs them all"
    assert writer.orden() == [x for x in want if x in signals], f"SE1 | {writer.orden()}"
    assert len(writer.groups) == len(want), f"SE2 | {len(writer.groups)} groups"
    assert writer.views == 1, f"SE2 | they come from {writer.views} views"


def test_the_first_cycle_of_a_day_begins_with_the_one_that_ended(
    whole: tuple[Recorder, dict[Any, Any]],
) -> None:
    """At 00:01:30 there is nothing of the new day yet."""
    recorder, _ = whole
    recorder.written = {}
    _, writer = cycle(recorder, at(D3, 0, 1, 30))
    order = writer.orden()
    want = [(day, f) for day in (YESTERDAY, BEFORE) for f in LAST]
    assert order[0][0] == YESTERDAY, f"SE1 | {order}"
    assert order == [x for x in want if x in order], f"SE1 | {order}"


def test_a_whole_cycle_writes_the_signals_of_the_engine(
    whole: tuple[Recorder, dict[Any, Any]],
) -> None:
    recorder, _ = whole
    recorder.written = {}
    service, _ = cycle(recorder)
    for day in (D2, D3):
        want = expected(recorder, fichas(), day, CORTE, (ETH, BTC))
        assert want, "the synthetic minutes must give signals"
        assert written_rows(recorder, day=day) == want, f"SE2 | {day}"
    assert {held.corte for held in service.done.values()} == {CORTE}, "SE2 | another cut"


@pytest.mark.parametrize("escrito", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("n", range(9))
def test_a_cycle_that_is_cut_keeps_what_it_finished(
    whole: tuple[Recorder, dict[Any, Any]], n: int, escrito: bool
) -> None:
    """Before the ``COMMIT`` of the group ``n``, and between it and its state."""
    recorder, written = whole
    recorder.written = {}
    service, writer = cycle(recorder, falla=n, escrito=escrito)
    want = [(f, day) for day in (TODAY, YESTERDAY, BEFORE) for f in LAST]
    said = [set(want[:k]) for k in range(n + 1)]
    assert writer.known == said, f"SE3 | a state before its confirmation: {writer.known}"
    kept = {(key[0], key[3]) for key in service.done}
    assert kept == set(want[:n]), f"SE3 | the states that stay: {kept}"
    left = {key: row for key, row in recorder.written.items()}
    finished = want[: n + escrito]
    some = {k: r for k, r in written.items() if (r["family"], r["signal_at"].date()) in finished}
    assert left.keys() == some.keys(), "SE3 | what it finished is not what stays"

    writer.falla = None
    done = run(service, writer, NOW + timedelta(minutes=15))
    assert done is not None
    old = {k: r for k, r in recorder.written.items() if r["signal_at"] <= CORTE}
    assert old.keys() == written.keys(), "SE3 | the next cycle does not write the others"
    assert all(recorder.written[k] is r for k, r in left.items()), "SE3 | one is written again"
    # the day in progress, always; of the others, only the groups that were not finished
    pairs = 2
    assert done.computed == pairs * (3 + len([x for x in want[n:] if x[1] != TODAY])), (
        f"SE3 | it computed {done.computed}"
    )


class Ciclos:
    """Each cycle: how long it takes, and whether it ends well."""

    def __init__(self, reloj: RelojFalso, *plan: tuple[float, bool]) -> None:
        self.reloj, self.plan = reloj, list(plan)
        self.inicios: list[datetime] = []
        self.avisos: list[tuple[str, datetime]] = []

    def __call__(self) -> Cycle:
        if not self.plan:
            raise SystemExit(7)
        self.inicios.append(self.reloj.ahora())
        lasts, good = self.plan.pop(0)
        self.reloj.t += lasts
        if not good:
            raise RuntimeError("the base is down")
        return Cycle(self.reloj.ahora(), 1, 0)

    def avisa(self, texto: str) -> None:
        self.avisos.append((texto, self.reloj.ahora()))

    def gira(self, una_vez: bool = False) -> int:
        try:
            return girar(self, self.reloj, self.avisa, una_vez)
        except SystemExit as error:
            return int(str(error.code))
        except RuntimeError as error:
            raise AssertionError(f"SE4 | a bad cycle ends the service: {error}") from error


BIEN, MAL = (100.0, True), (100.0, False)


@pytest.mark.parametrize(
    ("plan", "code", "cycles"),
    [
        ([MAL, MAL, MAL, BIEN], 1, 3),
        ([BIEN, MAL, MAL, BIEN, MAL, MAL, BIEN], 7, 7),
        ([MAL, MAL, BIEN, MAL, MAL, MAL, BIEN], 1, 6),
    ],
)
def test_three_bad_ones_in_a_row_end_it(
    plan: list[tuple[float, bool]], code: int, cycles: int
) -> None:
    many = Ciclos(RelojFalso(), *plan)
    got = many.gira()
    assert got == code, f"SE4 | it ended with {got}"
    assert len(many.inicios) == cycles, f"SE4 | after {len(many.inicios)} cycles"
    ends = [(VIVO, at + timedelta(seconds=100)) for at in many.inicios]
    assert many.avisos == ends, f"SE4 | systemd was told {many.avisos}"


def test_each_cycle_at_its_instant() -> None:
    """At once, and then a minute and a half after each quarter; one that takes longer than the
    quarter loses the instants that it steps on."""
    many = Ciclos(RelojFalso(), (512.0, True), (167.0, True), (2000.0, True), (1.0, True))
    many.gira()
    want = [timedelta(0), *(timedelta(minutes=m, seconds=30) for m in (16, 31, 76))]
    assert [x - T0 for x in many.inicios] == want, f"SE4 | {many.inicios}"


@pytest.mark.parametrize(("good", "code"), [(True, 0), (False, 1)])
def test_only_once(good: bool, code: int) -> None:
    many = Ciclos(RelojFalso(), (1.0, good), BIEN)
    assert many.gira(una_vez=True) == code, "SE4 | its end"
    assert len(many.inicios) == 1, "SE4 | several cycles"
