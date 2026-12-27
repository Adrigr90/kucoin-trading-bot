"""What a step knows of how its life may end (02 §7.6.6): the worst end, and how many of its
continuations have none yet. It is what the owner sees before giving up a bound: rule R19."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import MappingProxyType

import pytest

from kbot.capa.cierre import finales
from kbot.ledger import accounts as acc
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import Mercado, TasaFunding, ValorMark, Variante
from kbot.sim.posicion import liquida
from kbot.sim.ramas import Resolucion
from kbot.sim.resultado import Series
from kbot.sim.vivo import Caso, Paso, avanzar, iniciar
from tests.unit.sim.test_index_5 import CORTO, Q, corto
from tests.unit.sim.test_motor import (
    TIEMPOS,
    at,
    candles,
    market,
    op,
    plan,
    position,
    received,
    vela,
)
from tests.unit.sim.test_vivo import SHORT, caso, first, short_market, step

pytestmark = pytest.mark.regla("R19")


def same(what: str, paso: Paso, want: tuple[D | None, int]) -> None:
    found = finales(paso)
    if found != want:
        raise AssertionError(f"{what}: {found}, and not {want}")


def test_an_open_life_has_no_end_yet() -> None:
    same("open", first(position(), plan(), market(), 60), (None, 1))


def test_two_lines_that_did_the_same_are_one() -> None:
    p, m = position(), market([op(1, 20, "95")], [received("C1", 0), received("C2", 21, bid="94")])
    paso = first(p, plan(), m, 60)
    assert paso.linea.posicion.cerrada, "the stop does not close it"
    same("closed, and nothing else", paso, (paso.retenido, 0))


def test_the_worst_end_is_not_the_one_booked() -> None:
    """The exit is booked at 160, and a mark that comes late had liquidated it before. Once the
    correction is booked, its end is that one."""
    p, m = position(direction=-1), short_market([ValorMark(at(15), D("199.8"), at(25))])
    one = first(p, SHORT, m, 24)
    same("before the mark", one, (D("-60"), 0))
    two = step(one, p, SHORT, m, 28)
    assert two.retenido == D("-60") and two.vivo.bloqueada, "it has a bound"
    same("with the mark", two, (D("-100"), 0))
    three = step(two, p, SHORT, m, 32)
    same("corrected", three, (D("-100"), 0))
    same("and no world says it any more", replace(three, mundos=one.mundos), (D("-100"), 0))


def test_a_branch_that_lacks_something_has_no_end() -> None:
    """The target and a funding whose rate does not come: the branch that pays it first cannot end,
    and then there is another one that waits for the next funding."""
    marks = [ValorMark(at(t), D("100"), at(t + 3)) for t in (60, 120)]
    funding = [TasaFunding(at(60), D("0.001"), at(130)), TasaFunding(at(120), D("0"), at(250))]
    m = market([op(1, 60, "111")], [received("C1", 0)], marks=marks, funding=funding)
    c = replace(caso(position(), plan()), tiempos=replace(TIEMPOS, delta=timedelta(seconds=20)))
    one = iniciar(c, m, at(72))
    same("without the first rate", one, (D("20"), 1))
    line, last = one.linea, one.linea.asentados[-1]
    more = replace(last.partes[0], suceso=replace(last.partes[0].suceso, id="otro"))
    longer = replace(line, asentados=(*line.asentados, replace(last, partes=(more,))))
    worlds = replace(one.mundos, mundos=(replace(one.mundos.mundos[0], linea=longer),))
    same("of what two lines share", replace(one, mundos=worlds), (D("20"), 1))
    two = avanzar(one.vivo, c, m, at(137))
    same("without the second one", two, (D("19.8"), 1))
    same("with both", avanzar(two.vivo, c, m, at(260)), (D("19.8"), 0))


def test_a_line_that_is_still_open_has_no_end() -> None:
    """A precautionary exit: the other line did not leave."""
    m = candles([vela(0, "101", "94", 62)], [received("C1", 0), received("C2", 50, bid="94.5")])
    paso = first(position(), plan(), m, 100)
    assert paso.linea.posicion.cerrada and paso.vivo.bloqueada, "it is not the case"
    same("with the other line open", paso, (D("-11"), 1))


# The same events with other money (F5E5C-02): a funding supposed from the index, whose true mark
# comes later. What is booked keeps the one supposed, and the other line has the true one.


def later(m: Mercado, value: str, when: int) -> Mercado:
    marks = (*m.marks, ValorMark(at(60), D(value), at(when)))
    return replace(m, marks=tuple(sorted(marks, key=lambda x: x.tau)))


def test_a_worse_end_with_the_same_events_is_known() -> None:
    """The stop is crossed by an operation that comes in two versions, so nothing is corrected."""
    m = corto(ops=(op(1, 250, "105"),))
    who, series = Caso(position(direction=-1), CORTO, TIEMPOS, Q, 24, "r-p"), Series({}, {})
    one = iniciar(who, m, at(285), series)
    same("before the true mark", one, (D("-7.05"), 0))
    first = m.operaciones[0]
    two = replace(
        later(m, "106", 290),
        variantes=(
            Variante(first.tau, first.precio, first.secuencia, first.disponible_en),
            Variante(first.tau, D("100"), first.secuencia, at(290)),
        ),
    )
    paso = avanzar(one.vivo, who, two, at(300), series)
    did = [[p.suceso.id for a in line.asentados for p in a.partes]
           for line in (paso.linea, paso.libre)]  # fmt: skip
    assert did[0] == did[1] and paso.vivo.bloqueada, f"it is not the case: {did}"
    same("with it", paso, (D("-7.06"), 0))
    assert paso.retenido == D("-7.05"), f"what is booked moved: {paso.retenido}"
    again = avanzar(paso.vivo, who, two, at(301), series)
    same("in the next step", again, (D("-7.06"), 0))


def test_what_goes_on_with_other_money_is_another_one() -> None:
    """The two lines go on, open, and then each one waits for the branch that pays the next funding
    before its target, whose rate has not come."""
    base = corto(ops=(op(1, 180, "94"),), marks=((180, "100"),))
    base = replace(base, funding=(*base.funding, TasaFunding(at(180), D("-0.01"), at(400))))
    p = plan(contracts=1, stop="105", target="95")
    times = replace(TIEMPOS, delta=timedelta(seconds=20))
    who, series = Caso(position(direction=-1), p, times, Q, 24, "r-p"), Series({}, {})
    paso = iniciar(who, base, at(150), series)
    same("the two ends of the index, and the worst is the one booked", paso, (None, 2))
    m = later(base, "106", 170)
    paso = avanzar(paso.vivo, who, m, at(175), series)
    same("the one booked and the one with the true mark", paso, (None, 2))
    paso = avanzar(paso.vivo, who, m, at(195), series)
    same("closed, and a branch of each is without its rate", paso, (D("3.94"), 2))
    same("with the rate", avanzar(paso.vivo, who, m, at(420), series), (D("2.94"), 0))


def test_what_is_left_open_is_not_what_closed() -> None:
    """The same events and the same money, and in one of the two something is still open."""
    p, m = position(), market([op(1, 20, "95")], [received("C1", 0), received("C2", 21, bid="94")])
    paso = first(p, plan(), m, 60)
    line, open_ = paso.linea, paso.linea.asentados[0].posicion
    assert line.posicion.cerrada and open_ is not None and not open_.cerrada, "it is not the case"
    held = MappingProxyType({open_.id: paso.retenido})
    other = replace(line, posicion=replace(open_, book=replace(open_.book, res=held)))
    worlds = replace(paso.mundos, mundos=(replace(paso.mundos.mundos[0], linea=other),))
    same("one of them open", replace(paso, mundos=worlds), (paso.retenido, 1))


def test_what_goes_on_with_another_margin_is_another_one() -> None:
    """The same events, result, contracts and notional, and a cent of margin more in one of them:
    a mark liquidates only the other. It takes a funding on each side of a partial exit."""
    m = corto(
        ops=(op(1, 250, "105"),), marks=((271, "100"),), rates=((270, "0.01"),), sin=(60, 270)
    )
    thin = Libro("C2", (Nivel(D(105), D(50)),), (Nivel(D(106), D(1)),))
    m = replace(
        m, libros=(received("C1", 0, bid="100", ask="101"), LibroRecibido(thin, at(251), True))
    )
    p = plan(contracts=2, stop="105", target=None)
    who, series = Caso(position(direction=-1), p, TIEMPOS, Q, 24, "r-p"), Series({}, {})
    one = iniciar(who, m, at(380), series)
    true = [ValorMark(at(60), D("106"), at(500)), ValorMark(at(270), D("97"), at(500))]
    m = replace(m, marks=tuple(sorted((*m.marks, *true), key=lambda x: x.tau)))
    paso = avanzar(one.vivo, who, m, at(520), series)
    booked, free = paso.linea.posicion, paso.libre.posicion
    margins = [a.book.balance(acc.margin(a.id)) for a in (booked, free)]
    if margins != [D("99.90"), D("99.91")]:
        raise AssertionError(f"it is not the case: {margins}")
    assert (booked.abierto, booked.res, booked.book.futures) == (
        free.abierto, free.res, free.book.futures
    ), "they differ in something else"  # fmt: skip
    mark = D("199.6654")
    assert liquida(booked, mark, p.r_mod) and not liquida(free, mark, p.r_mod)
    same("two that go on", paso, (None, 2))
    same("in the next step", avanzar(paso.vivo, who, m, at(521), series), (None, 2))
    # and what each one had done when it came to a component that nobody enumerated
    lost = Resolucion(None, False, None, None, None, clave="otro")
    line = replace(paso.linea, resoluciones=(lost,))
    worlds = [replace(w, linea=replace(w.linea, resoluciones=(lost,))) for w in paso.mundos.mundos]
    there = replace(paso, linea=line, mundos=replace(paso.mundos, mundos=tuple(worlds)))
    same("two prefixes, and what goes on", there, (None, 4))
