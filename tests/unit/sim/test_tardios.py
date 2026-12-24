"""Late evidence in the live mode (02 §7.2.6, C1; §7.2.12; F5E2A-12): what is released after what
was booked, about before it or about its same minute. It opens a revision or changes nothing,
but a step never fails for it, and a step only uses what is released by its ``hasta``."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

from kbot.sim.motor import TasaFunding, ValorMark
from kbot.sim.posicion import Posicion
from tests.unit.sim.test_motor import at, market, op, plan, position, received
from tests.unit.sim.test_vivo import (
    SHORT,
    balances,
    booked,
    first,
    followed,
    ledger,
    short_market,
    step,
)

FUNDED = TasaFunding(at(60), D("0.0001"), at(61))
MARKED = ValorMark(at(60), D("100"), at(61))


def _paso(compute, *args):
    """What a step raises is a failure of S25, not a bare crash."""
    try:
        return compute(*args)
    except AssertionError:
        raise
    except Exception as error:
        raise AssertionError(f"S25 | it fails: {type(error).__name__}: {error}") from error


def test_a_late_mark_of_the_same_minute_opens_a_revision_instead_of_failing() -> None:
    p: Posicion = position(direction=-1)
    one = first(p, SHORT, short_market(), 30)
    mark = ValorMark(at(40), D("199.8"), at(42))
    two = _paso(step, one, p, SHORT, short_market(marks=[mark]), 50)
    assert two.revision is not None, "S25 | the mark of the same minute reopens what is booked"
    assert balances(ledger(p, one, two)) == balances(followed(two)), "S24 | booked = settled"


def test_what_follows_a_booked_funding_in_its_minute_reopens_nothing() -> None:
    """The defect 1 of the approved live mode: the stop decided 35 s after a T_k that it had
    observed comes after it, though they share the minute."""
    p: Posicion = position()
    books = [received("C1", 0), received("C2", 96, bid="94.5"), received("C3", 100)]
    m = replace(
        market([op(1, 93, "94")], books), marks=(MARKED,), funding=(FUNDED,), tks=(FUNDED.t_k,)
    )
    one = _paso(first, p, plan(), m, 70)
    assert booked(one)[1:] == ["funding:20261211T120100000000Z"], "S25 | the funding, alone"
    two = _paso(step, one, p, plan(), m, 98)
    assert booked(two)[2:] == ["stop:1"], "S25 | and then the exit of the stop, alone"
    assert two.revision is None and not two.vivo.bloqueada, "S25 | nothing is uncertain"
    assert balances(ledger(p, one, two)) == balances(followed(two)), "S24 | booked = settled"


def test_a_step_does_not_use_what_it_does_not_know_yet() -> None:
    """F5E2A-12: the history given whole and the history given as it comes give the same."""
    p: Posicion = position(direction=-1)
    pl = replace(plan(), stop=D(105), objetivo=D(90))
    target = replace(op(2, 15, "89"), disponible_en=at(160), t_lib=at(160))
    future = ValorMark(at(100), D("199.8"), at(190))
    books = [received("C1", 0), received("C2", 141, ask="104.5"), received("C3", 145)]
    whole = market([op(1, 140, "105"), target], books, marks=[future])
    prefix = replace(whole, marks=())
    lines = []
    for early in (whole, prefix):
        one = _paso(first, p, pl, early, 150)
        two = _paso(step, one, p, pl, early, 170)
        three = _paso(step, two, p, pl, whole, 210)
        lines.append((one, two, three))
    assert lines[0] == lines[1], "S25 | the whole history = the history as it comes"
