"""The limit of work of a result (02 §7.2.12, point 13; S46). It is counted in events played, and
it reaches the branches inside the worlds. Tried with every limit from 1 to what the whole result
needs: either the result is the whole one, or nothing of a part of it is used."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from typing import ClassVar

import pytest

from kbot.sim import alternativas, motor
from kbot.sim.alternativas import Mundos, mundos
from kbot.sim.clasificador import Criterio
from kbot.sim.motor import TasaFunding, ValorMark
from kbot.sim.resultado import evaluar
from kbot.sim.trabajo import B_TRABAJO, SinTrabajo, Trabajo
from kbot.sim.vivo import Caso, Paso, avanzar, clasificar, iniciar, retomar
from tests.unit.sim.test_alternativas import discrepant
from tests.unit.sim.test_motor import TIEMPOS, Q, at, market, op, plan, position, received
from tests.unit.sim.test_resultado import minute, series

# The stop crossed in the minute of a T_k (a component of two events), with the target in doubt
# in the first minute: worlds with branches inside.
MARKET = market(
    [op(1, 10, "96"), op(4, 118.5, "95")],
    [received("C1", 0), received("C2", 119.5, bid="94.5"), received("C3", 190)],
    marks=[ValorMark(at(120), D(100), at(122))],
    funding=[TasaFunding(at(120), D(".005"), at(122))],
)
SERIES = series({minute(0): discrepant(maximos=("101", "111"))})
BOOKS = dict.fromkeys(("C1", "C2", "C3"), "valida")
STEPS = (30, 100, 121, 126, 200, 300)


class Contado(Trabajo):
    """One that tells how many it did."""

    todos: ClassVar[list[Contado]] = []

    def __post_init__(self) -> None:
        super().__post_init__()
        Contado.todos.append(self)


def result(limit: int) -> Mundos | None:
    """The worlds with that limit; None if there is no result at all."""
    try:
        return mundos(position(), plan(), MARKET, TIEMPOS, Q, at(300), 24, SERIES, limit)
    except SinTrabajo:
        return None


def ends(found: Mundos) -> list:
    return [(w.versiones, w.linea.posicion, w.linea.asentados) for w in found.mundos]


def needs(monkeypatch: pytest.MonkeyPatch, compute) -> int:
    """The least limit that is enough for all that ``compute`` works out."""
    Contado.todos = []
    monkeypatch.setattr(alternativas, "Trabajo", Contado)
    compute()
    monkeypatch.setattr(alternativas, "Trabajo", Trabajo)
    return max(t.hecho for t in Contado.todos)


def test_with_less_work_there_is_no_bound_and_nothing_of_a_part() -> None:
    whole = result(B_TRABAJO)
    assert whole is not None and whole.acotados and whole.rango == (D(20), D(-12)), "S46 | whole"
    kinds = []
    for limit in range(1, 2000):
        found = result(limit)
        if found is None:
            kinds.append("nothing")
            continue
        if found.acotados:
            assert ends(found) == ends(whole), f"S46 | {limit}: bounded, and not the whole one"
            kinds.append("whole")
            break
        kinds.append("observed")
        assert len(found.mundos) == 1 and ends(found) == ends(whole)[:1], (
            f"S46 | {limit}: only the observed one, complete"
        )
        assert found.falta == f"more than {limit} events played", f"S46 | {limit}: {found.falta}"
        w = found.peor
        ev = evaluar(
            w.linea, plan(), TIEMPOS, True, at(300), SERIES, BOOKS, w.mercado, mundos=found
        )
        assert ev.criterios.f2v is Criterio.FALLA and ev.rango is None, f"S46 | {limit}: a range"
    order = sorted(set(kinds), key=("nothing", "observed", "whole").index)
    assert order == ["nothing", "observed", "whole"], f"S46 | each happens: {order}"
    assert kinds == sorted(kinds, key=order.index), "S46 | more work never gives less"


def test_the_branches_inside_the_worlds_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every event of every branch of every component of each world is in the count."""
    original, played = motor.resolver, []

    def counted(*args):
        res = original(*args)
        played.append(sum(len(r.orden) for r in res.ramas or ()))
        return res

    monkeypatch.setattr(motor, "resolver", counted)
    total = needs(monkeypatch, lambda: result(B_TRABAJO))
    monkeypatch.setattr(motor, "resolver", lambda *args: original(*args[:-1]))
    without = needs(monkeypatch, lambda: result(B_TRABAJO))
    assert len(played) > 1 and total - without == sum(played) > 0, (
        f"S46 | {total} in all, {without} without the branches, which are {played}"
    )


@pytest.mark.parametrize("n", [0, 1, 4])
def test_what_comes_by_itself_counts_too(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    """One for each event that competes with none, and one for what the target does at first."""
    tks = [60 * k for k in range(1, n + 1)]
    m = market(
        marks=[ValorMark(at(t), D(100), at(t + 2)) for t in tks],
        funding=[TasaFunding(at(t), D(".001"), at(t + 2)) for t in tks],
    )
    got = needs(
        monkeypatch, lambda: mundos(position(), plan(), m, TIEMPOS, Q, at(300), 24, series(), 500)
    )
    assert got == n + 1, f"S46 | {n} fundings: {got}"


def test_the_count_is_the_same_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = {needs(monkeypatch, lambda: result(B_TRABAJO)) for _ in range(3)}
    assert len(counts) == 1, f"S46 | {counts}"


def test_a_limit_is_at_least_one() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Trabajo(0)


def live(limit: int) -> tuple[list[Paso | None], int]:
    """The steps with that limit (None: a step refused, and nothing of it is kept), and how many
    were compared with the free line."""
    case = Caso(position(), plan(), TIEMPOS, Q, 24, "r-p", limit)
    vivo, out, compared = None, [], 0
    for t in STEPS:
        now = MARKET.conocido(at(t))
        try:
            paso = (
                iniciar(case, now, at(t), SERIES)
                if vivo is None
                else avanzar(vivo, case, now, at(t), SERIES)
            )
        except SinTrabajo:
            out.append(None)
            continue
        vivo = paso.vivo
        compared += paso.mundos.falta is None or "events played" not in paso.mundos.falta
        out.append(paso)
    return out, compared


def test_in_live_mode_what_is_booked_does_not_depend_on_the_worlds() -> None:
    """With little work: a step books whole groups of the settled line, the same as with all of
    it, or nothing; without the comparison, the account is blocked and nothing is corrected."""
    whole, _ = live(B_TRABAJO)
    assert not whole[-1].vivo.bloqueada, "S46 | with all the work, there is a bound"
    settled = [f for p in whole for a in p.asentados for f in a.eventos]
    seen = set()
    for limit in (*range(1, 40, 3), 60, 100, 1000):
        steps, compared = live(limit)
        seen.add((None in steps, compared == len(STEPS)))
        events = [e for p in steps if p is not None for a in p.asentados for e in a.eventos]
        assert [e.key for e in events] == [e.key for e in settled][: len(events)], (
            f"S46 | {limit}: a group half booked, or another"
        )
        for paso in steps:
            if paso is None or "events played" not in (paso.mundos.falta or ""):
                continue
            assert paso.vivo.bloqueada, f"S46 | {limit}: without the comparison, no risk"
            assert paso.revision is None or paso.revision.correccion is None, f"S46 | {limit}"
            assert not paso.mundos.acotados and len(paso.mundos.mundos) == 1, f"S46 | {limit}"
    assert (True, False) in seen and (False, False) in seen and (False, True) in seen, (
        f"S46 | a step refused, one not compared and all of them: {seen}"
    )


@pytest.mark.parametrize("bloqueada", [True, False])
def test_without_work_what_was_known_of_the_difference_stays(bloqueada: bool) -> None:
    """The free line runs out of work after the step that found it different: the difference is
    not forgotten, and with enough again it is compared as if nothing had happened."""
    case = Caso(position(), plan(), TIEMPOS, Q, 24, "r-p")
    one = iniciar(case, MARKET.conocido(at(200)), at(200), SERIES)
    other = replace(one.vivo, distinta=True, bloqueada=bloqueada)
    now = MARKET.conocido(at(300))
    for least in range(1, 500):
        try:
            two = avanzar(other, replace(case, b_trabajo=least), now, at(300), SERIES)
            break
        except SinTrabajo:
            continue
    assert two.libre is two.linea, "S46 | the free line had no work"
    assert two.vivo.distinta and two.vivo.bloqueada and two.revision is None, "S46 | kept"
    assert two.vivo.fijado == avanzar(other, case, now, at(300), SERIES).vivo.fijado, "S46 | same"
    again = retomar(
        case, now, at(300), two.vivo.entrada, two.vivo.fijado, two.vivo.correcciones, series=SERIES
    )
    assert not again.bloqueada and not again.distinta, "S46 | and with work, the bound"
    judged = clasificar(two, case, SERIES, BOOKS)
    assert judged.rango is None and judged.criterios.f2v is Criterio.FALLA, "S46 | no range"
