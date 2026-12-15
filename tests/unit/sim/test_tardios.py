"""The late data of a step (02 §7.2.6, C1/C2; F5E2A-12): released after the previous step and
not known, by the order rules that form the components, to come after the last booked event.
Legitimate evidence opens a revision, or changes nothing, but never fails."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

from kbot.sim.motor import TasaFunding, ValorMark
from kbot.sim.ordenes import Operacion, VelaLast
from kbot.sim.posicion import Posicion
from kbot.sim.vivo import _tardios
from tests.unit.sim.test_motor import T0, TIEMPOS, at, market, position
from tests.unit.sim.test_vivo import SHORT, balances, first, followed, ledger, short_market, step

DELTA = TIEMPOS.delta


def _op(tau: float, released: float) -> Operacion:
    return Operacion(at(tau), D("100"), int(tau * 10), at(released), at(released))


def _late(datos, last: float, desde: float = 30) -> set:
    m = market(
        [d for d in datos if isinstance(d, Operacion)],
        marks=[d for d in datos if isinstance(d, ValorMark)],
        funding=[d for d in datos if isinstance(d, TasaFunding)],
    )
    return set(_tardios(m, at(desde), at(last), DELTA))


def test_the_same_minute_competes_however_far_from_the_booked_event() -> None:
    far = _op(55, 56)
    assert _late([far], last=22.3) == {far}, "S25 | the order inside a minute is not known"


def test_both_sides_of_a_minute_change() -> None:
    # Booked at 59.5 s: widened by delta, it touches the first two minutes.
    before, after, beyond = _op(58, 61), _op(61.5, 62), _op(121, 122)
    assert _late([before, after, beyond], last=59.5) == {before, after}, (
        "S25 | within the widened minutes, unknown; two minutes on, known after"
    )


def test_data_known_after_or_released_before_are_not_late() -> None:
    old, later = _op(10, 12), _op(130, 131)
    assert _late([old, later], last=20, desde=30) == set(), "S25 | known since, or after it"


def test_a_rate_of_a_t_k_already_past_arrives_later() -> None:
    rate = TasaFunding(at(10), D("0.0001"), at(45))
    on_time = TasaFunding(at(5), D("0.0001"), at(6))
    assert _late([rate, on_time], last=50) == {rate}, "S25 | a rate released late is late data"


def test_a_candle_of_the_minute_of_the_booked_event_is_late_data() -> None:
    vela = VelaLast(T0, D("101"), D("99"), T0 + timedelta(seconds=61), T0 + timedelta(seconds=61))
    m = market()
    m = type(m)(velas=(vela,), libros=m.libros, pruebas_libro=m.pruebas_libro)
    assert set(_tardios(m, at(30), at(40), DELTA)) == {vela}, "S25 | a candle of its minute"


def test_a_late_mark_of_the_same_minute_opens_a_revision_instead_of_failing() -> None:
    p: Posicion = position(direction=-1)
    one = first(p, SHORT, short_market(), 30)
    mark = ValorMark(at(40), D("199.8"), at(42))
    two = step(one, p, SHORT, short_market(marks=[mark]), 50)
    assert two.revision is not None, "S25 | the mark of the same minute reopens what is booked"
    assert balances(ledger(p, one, two)) == balances(followed(two)), "S24 | booked = followed"
