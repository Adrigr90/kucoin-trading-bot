"""What contradicts what a life supposes while it is not released (``02`` §7.6.6, R20): each kind,
with its confirmations, that are of nobody: rule R20."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import pytest

from kbot.capa.acreditados import ACREDITADOS, DECLARADOS
from kbot.capa.desmentidos import Llegado, desmentidos, llegados, por_index
from kbot.sim.motor import SinMark
from kbot.sim.resultado import Series
from kbot.sim.ventanas import MinutoMark, VelaIndex

pytestmark = pytest.mark.regla("R20")

T0 = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
MIN, SEC = timedelta(minutes=1), timedelta(seconds=1)
T_K = T0 + 5 * MIN
VELA = VelaIndex(D("99"), D("101"), T0 + 10 * MIN)  # index_25: 74.25 to 126.25; index_5: 94.05 to
SIN_VELA = MinutoMark(False, None, True, VELA)  # 106.05
HASTA = T0 + 20 * MIN


def check(ok: bool, what: str) -> None:
    assert ok, what


def linea(
    end: datetime | None = None,
    supposed: dict[datetime, str] | None = None,
    declared: dict[datetime, str] | None = None,
) -> Any:
    """A line that enters in the first minute, with what it settled its fundings with."""

    def event(at: datetime, *, mark: str | None = None, rate: str | None = None) -> Any:
        s = SimpleNamespace(instante=at, mark=mark and D(mark), tasa=rate and D(rate))
        return SimpleNamespace(t_eco=at, supuestos=[s][: bool(mark)], declaradas=[s][: bool(rate)])

    booked = [
        event(T0 + 30 * SEC),
        *(event(at, mark=value) for at, value in (supposed or {}).items()),
        *(event(at, rate=value) for at, value in (declared or {}).items()),
        *([event(end)] if end else []),
    ]
    vida = SimpleNamespace(asentados=booked)
    held = SimpleNamespace(cerrada=end is not None)
    return SimpleNamespace(asentados=booked, vidas=[vida], posicion=held)


def paso(line: Any, *worlds: Any) -> Any:
    return SimpleNamespace(
        linea=line, mundos=SimpleNamespace(todos=[SimpleNamespace(linea=w) for w in worlds])
    )


def alimento(*marks: tuple[datetime, str], rates: dict[datetime, str] | None = None) -> Any:
    return SimpleNamespace(
        vistos=tuple((at, D(value)) for at, value in marks),
        mercado=SimpleNamespace(
            sin_mark=(SinMark(T_K, (VELA, VELA)),),
            funding=[SimpleNamespace(t_k=t, tasa=D(rate)) for t, rate in (rates or {}).items()],
        ),
    )


class Minutos:
    """The credits and the declarations of a cut: minute, since when, and until when."""

    def __init__(self, credited: Any = (), declared: Any = ()) -> None:
        self.given = {"hasta": HASTA}
        self.found = {ACREDITADOS: credited, DECLARADOS: declared}

    def rows(self, sql: str, primero: datetime, ultimo: datetime, **more: Any) -> list[Any]:
        if sql == DECLARADOS:
            check(more == {"posicion": "p"}, f"the declarations of {more}")
        return [row for row in self.found[sql] if primero <= row[0] <= ultimo]


VIDA: Any = SimpleNamespace(caso=SimpleNamespace(posicion=SimpleNamespace(id="p")))


def looks(line: Any, feed: Any = None, minutes: Any = None, marks: Any = None) -> list[Any]:
    given = (minutes or Minutos(), VIDA, feed or alimento(), Series({}, marks or {}))
    return [(x.supuesto, x.instante, x.valor) for x in desmentidos(*given, line)]


@pytest.mark.parametrize(
    ("came", "value", "confirms"),
    [
        (["94.05"], "94.05", True),
        (["106.05"], "106.05", True),
        (["94.04"], "94.04", False),
        (["106.06"], "106.06", False),
        (["100", "101"], "100", True),  # the first one that came
        (["100", "200"], "200", False),  # and any that is out of it
    ],
)
def test_the_true_mark_of_a_funding(came: list[str], value: str, confirms: bool) -> None:
    line = paso(linea(supposed={T_K: "106.05"}))
    feed = alimento((T_K - SEC, "1"), *((T_K, one) for one in came), (T_K + SEC, "1"))
    want = Llegado("index_5", T_K, D(value), confirms, D("106.05"))
    check(llegados(line, feed) == (want,), f"{came}: {llegados(line, feed)}")
    told = [] if confirms else [("index_5", T_K, D(value))]
    check(looks(line, feed) == told, f"{came}: {looks(line, feed)}")
    said = {"supuesto": "index_5", "instante": T_K.isoformat(), "usado": D("106.05")}
    check(want.dicho() == said | {"valor": D(value), "confirma": confirms}, f"{want.dicho()}")


def test_only_of_what_was_supposed() -> None:
    """A mark that has not come says nothing, and one of a T_k settled with its own neither."""
    check(llegados(paso(linea(supposed={T_K: "106.05"})), alimento()) == (), "without the mark")
    own = llegados(paso(linea()), alimento((T_K, "1"), rates={T_K: "0.01"}))
    check(own == (), f"of a T_k that supposed nothing: {own}")


@pytest.mark.parametrize(("rate", "confirms"), [("0.00020", True), ("0.0009", False)])
def test_the_true_rate_of_a_funding(rate: str, confirms: bool) -> None:
    line = paso(linea(declared={T_K: "0.0002"}))
    other = alimento(rates={T_K + 60 * MIN: "0.5"})
    check(llegados(line, other) == (), "the rate of another T_k")
    feed = alimento(rates={T_K: rate})
    want = Llegado("tasa", T_K, D(rate), confirms, D("0.0002"))
    check(llegados(line, feed) == (want,), f"{rate}: {llegados(line, feed)}")
    told = [] if confirms else [("tasa", T_K, D(rate))]
    check(looks(line, feed) == told, f"{rate}: {looks(line, feed)}")


def test_a_trade_in_a_minute_without_them() -> None:
    """Only of one that counted, from the entry of the life to its end."""
    at, late = T0 + 9 * MIN, T0 + 12 * MIN
    rows = [
        (T0 - MIN, at, late), (T0, at, late), (T0 + 2 * MIN, at, None), (T0 + 3 * MIN, late, at),
        (T0 + 7 * MIN, at, late), (T0 + 8 * MIN, at, late),
    ]  # fmt: skip
    minutes = Minutos(rows, [(T0 + 4 * MIN, at, late), (T0 + 6 * MIN, at, None)])
    listed, said = "lista_sin_saltos", "minuto_vacio"
    first, seven = (listed, T0, None), (listed, T0 + 7 * MIN, None)
    eight, four = (listed, T0 + 8 * MIN, None), (said, T0 + 4 * MIN, None)
    goes_on = looks(paso(linea()), minutes=minutes)
    check(goes_on == [first, seven, eight, four], f"while it goes on: {goes_on}")
    ends = linea(T0 + 7 * MIN + 30 * SEC)
    found = looks(paso(ends), minutes=minutes)
    check(found == [first, seven, four], f"after its end: {found}")
    longer = looks(paso(ends, linea(T0 + 8 * MIN + SEC)), minutes=minutes)
    check(longer == goes_on, f"with a world that ends later: {longer}")
    open_ = looks(paso(ends, linea()), minutes=minutes)
    check(open_ == goes_on, f"with a world that goes on: {open_}")
    nothing = SimpleNamespace(asentados=[], vidas=[], posicion=None)
    check(looks(paso(nothing), minutes=minutes) == [], "before its entry")


def test_a_mark_in_a_minute_that_the_index_bounds() -> None:
    s1 = MinutoMark(True, "S1", True, VELA)
    bare = MinutoMark(False, None, True)
    marks = {
        T0 - MIN: SIN_VELA, T0: SIN_VELA, T0 + MIN: s1, T0 + 2 * MIN: bare,
        T0 + 3 * MIN: SIN_VELA, T0 + 4 * MIN: MinutoMark(True, "S2", True, VELA),
        T0 + 9 * MIN: SIN_VELA,
    }  # fmt: skip
    asked = por_index(Series({}, marks))
    want = (D("74.25"), D("126.25"))
    minutes = [T0 - MIN, T0, T0 + 3 * MIN, T0 + 4 * MIN, T0 + 9 * MIN]
    check(asked == dict.fromkeys(minutes, want), f"the minutes that it supposes: {asked}")
    feed = alimento(
        (T0 - SEC, "1"), (T0, "74.25"), (T0 + 59 * SEC, "126.25"), (T0 + MIN, "1"),
        (T0 + 2 * MIN, "1"), (T0 + 3 * MIN, "126.26"), (T0 + 3 * MIN + SEC, "500"),
        (T0 + 4 * MIN + 59 * SEC, "74.24"), (T0 + 9 * MIN, "1"),
    )  # fmt: skip
    line = linea(T0 + 6 * MIN)
    found = looks(paso(line), feed, marks=marks)
    want_ = [("index_25", T0 + 3 * MIN, D("126.26")), ("index_25", T0 + 4 * MIN, D("74.24"))]
    check(found == want_, f"{found}")
