"""What the system knew to have happened at each decision (02 §7.2.12, point 1, rule S35): an event
comes before what a decision does if, by then, an observation of its channel that is not before it
had been released. That one may do nothing at all."""

from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import (
    Mercado,
    SalidaPlan,
    Simulacion,
    TasaFunding,
    ValorMark,
    simular,
    visto_last,
)
from kbot.sim.ordenes import Operacion, VelaLast
from kbot.sim.vivo import Caso, avanzar, iniciar
from tests.unit.sim.reglas import admite, sola
from tests.unit.sim.test_motor import T0, TIEMPOS, Q, at, market, plan, position, received

simular, iniciar, avanzar = (admite("S35")(f) for f in (simular, iniciar, avanzar))
US = timedelta(microseconds=1)
CIERRE = replace(plan(), salidas=(SalidaPlan("cierre", at(20), "tiempo", D("2")),))
LATE = Operacion(at(10), D("111"), 1, at(50), at(50))  # crosses the target at 10, known at 50


def op(seq: int, tau: float, released: float, price: str = "100") -> Operacion:
    return Operacion(at(tau), D(price), seq, at(released), at(released))


def closed(*ops: Operacion) -> Simulacion:
    """A long of two at 100, its target at 110 and a cierre decided at 20 that sells at 99."""
    return simular(position(), CIERRE, market(ops), TIEMPOS, Q, at(100), 24)


@pytest.mark.parametrize("price", ["100", "111"])
def test_a_later_operation_shows_that_a_late_crossing_came_before_the_exit(price: str) -> None:
    s = closed(LATE, op(2, 11, 13, price))
    assert not s.sin_cota and s.posicion.res == D("20"), (
        "S35 | the target, known at 50, had happened when the exit was decided: one branch"
    )
    alone = closed(LATE)
    assert alone.sin_cota, "S35 | with nothing that shows it, their order is not known"
    before = closed(LATE, op(0, 9, 11, price="100"))
    assert before.sin_cota, "S35 | an operation before the crossing shows nothing of it"


def test_what_is_released_at_the_instant_of_the_decision_is_known_to_it() -> None:
    for shown, bounded in ((at(20) - US, True), (at(20), True), (at(20) + US, False)):
        witness = Operacion(at(11), D("100"), 2, shown, shown)
        assert closed(LATE, witness).sin_cota is not bounded, f"S35 | released at {shown}"


def test_the_order_in_which_the_same_instant_released_them_does_not_count() -> None:
    same = [LATE, op(2, 11, 20), op(3, 12, 20), op(4, 12, 20)]
    for ops in itertools.permutations(same):
        assert closed(*ops) == closed(*same), "S35 | the order of the channel, not of emission"


def test_each_attempt_knows_what_its_own_decision_knew() -> None:
    thin = Libro("C1", (Nivel(D("99"), D("1")),), (Nivel(D("100"), D("50")),))
    books = [LibroRecibido(thin, at(0), True), received("C2", 30, bid="98")]
    late = op(1, 10, 50, "111")
    s = simular(position(), CIERRE, market((late, op(2, 11, 25)), books), TIEMPOS, Q, at(100), 24)
    # The first attempt sells one at 99, decided at 20; the second, decided at 30, knew it.
    component = sola("S35", s.resoluciones)
    names = {tuple(p.suceso.id for p in rama.pasos) for rama in component.ramas or ()}
    assert all(n.index("objetivo:op:1") < n.index("cierre:2") for n in names if "cierre:2" in n), (
        "S35 | the crossing goes before the second attempt in every branch"
    )
    assert any(n.index("cierre:1") < n.index("objetivo:op:1") for n in names), (
        "S35 | and on either side of the first"
    )


def futures(marks: tuple[ValorMark, ...], funding: tuple[TasaFunding, ...] = ()) -> Simulacion:
    """A short of two at 99, without a target, and a cierre decided at 63."""
    pl = plan(stop="150", target=None)
    pl = replace(pl, salidas=(SalidaPlan("cierre", at(63), "tiempo", D("2")),))
    m = replace(market(()), marks=marks, funding=funding)
    return simular(position(direction=-1), pl, m, TIEMPOS, Q, at(130), 24)


def test_a_later_mark_shows_that_a_tk_had_passed_without_its_own_mark() -> None:
    own = ValorMark(at(60), D("100"), at(100))
    rate = TasaFunding(at(60), D("-0.001"), at(90))  # a short pays a negative one
    paid = futures((own, ValorMark(at(61), D("100"), at(62))), (rate,))
    assert all(r.mejor == r.peor for r in paid.resoluciones), (
        "S35 | T_k had passed when the exit was decided: it pays, in every branch"
    )
    either = futures((own, ValorMark(at(61), D("100"), at(64))), (rate,))
    component = sola("S35", either.resoluciones)
    assert component.mejor != component.peor, "S35 | the mark came after the decision: either"
    assert paid.posicion.res == component.peor, "S35 | the branch where it pays"
    early = TasaFunding(at(60), D("-0.001"), at(61))
    component = sola("S35", futures((own,), (early,)).resoluciones)
    assert component.mejor != component.peor, "S35 | the arrival of its rate shows nothing"


def test_a_later_mark_shows_that_a_late_one_had_liquidated_before_the_exit() -> None:
    hit = ValorMark(at(61), D("250"), at(100))
    sure = futures((hit, ValorMark(at(62), D("100"), at(63))))
    assert not sure.resoluciones and [a.suceso.partition(":")[0] for a in sure.asentados] == [
        "entrada",
        "mark",
    ], "S35 | liquidated before the exit was decided"
    component = sola("S35", futures((hit, ValorMark(at(62), D("100"), at(64)))).resoluciones)
    assert len(component.ramas or ()) == 2, "S35 | known after the decision: either"


def test_what_shows_a_crossing_of_an_operation_and_of_a_candle() -> None:
    def candle(k: int, released: float) -> VelaLast:
        end = at(released)
        return VelaLast(T0 + timedelta(minutes=k), D("111"), D("100"), end, end)

    crossing = op(1, 10, 90, "111")
    late = candle(0, 100)
    ops = (crossing, op(2, 59, 64), op(3, 60, 66))
    m = Mercado(operaciones=ops, velas=(late, candle(1, 125)))
    assert visto_last(crossing, m, at(200)) == at(64), "S35 | the first released after it"
    assert visto_last(late, m, at(200)) == at(66), (
        "S35 | a crossing of a candle may be at the end of its minute: 59 shows nothing"
    )
    m = replace(m, velas=(candle(0, 63), candle(1, 125)))
    assert visto_last(crossing, m, at(200)) == at(63), "S35 | the candle of its own minute"
    assert visto_last(crossing, m, at(62)) == at(90), "S35 | only what is known by then"
    taken = replace(m, operaciones=ops[:1], sin_confirmar=ops[1:], velas=())
    assert visto_last(crossing, taken, at(200)) == at(64), (
        "S35 | an operation that a version does not confirm was received all the same"
    )


def test_a_late_crossing_shown_before_the_exit_opens_a_revision_with_its_bound() -> None:
    caso = Caso(position(), CIERRE, TIEMPOS, Q, 24, "r-p")
    books = [received("C1", 0), received("C2", 40)]  # the first is no longer in force at the end
    m = market((LATE, op(2, 11, 13)), books)
    one = iniciar(caso, m, at(30))
    assert one.retenido == D("-2"), "S38 | the exit is booked before the crossing is released"
    two = avanzar(one.vivo, caso, m, at(60))
    assert two.libre.posicion.res == D("20"), "S35 | the free line knows that it came before"
    assert two.revision is not None and two.revision.desenlace == "conservada", (
        "S39 | better: what is retained never improves"
    )
    assert not two.vivo.bloqueada, "S38 | with its bound, nothing is blocked"
    m = market((LATE,), books)
    blind = avanzar(iniciar(caso, m, at(30)).vivo, caso, m, at(60))
    component = sola("S35", blind.libre.resoluciones)
    assert (component.mejor, component.peor) == (D("20"), D("-2")), "S35 | without it, either"
    assert blind.revision is None, "S38 | and the worst of them is what is settled"
