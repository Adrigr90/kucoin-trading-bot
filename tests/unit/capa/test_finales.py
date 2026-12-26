"""What a step knows of how its life may end (02 §7.6.6): the worst end, and how many of its
continuations have none yet. It is what the owner sees before giving up a bound: rule R19."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from kbot.capa.cierre import finales
from kbot.sim.motor import TasaFunding, ValorMark
from kbot.sim.vivo import Paso, avanzar, iniciar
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
    two = avanzar(one.vivo, c, m, at(137))
    same("without the second one", two, (D("19.8"), 1))
    same("with both", avanzar(two.vivo, c, m, at(260)), (D("19.8"), 0))


def test_a_line_that_is_still_open_has_no_end() -> None:
    """A precautionary exit: the other line did not leave."""
    m = candles([vela(0, "101", "94", 62)], [received("C1", 0), received("C2", 50, bid="94.5")])
    paso = first(position(), plan(), m, 100)
    assert paso.linea.posicion.cerrada and paso.vivo.bloqueada, "it is not the case"
    same("with the other line open", paso, (D("-11"), 1))
