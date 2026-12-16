"""An own oracle of the engine (02 §7.2.10, «Un oráculo propio»): written apart, from the
rules of the model and never from the decisions of the components, it redoes one Futures
position in its own way and compares it with ``kbot.sim.motor``.

The world is built so that the minutes order every event (C2): trades at even minutes
(second 30, released 2 s later, each with a book at second 31), liquidation marks at the
minutes 3, 7, 11... (second 45) and each ``T_k`` at the minutes 1, 5, 9... (second 15, with
its mark of 100). The oracle redoes, with exact fractions:

* the entry at ``t_x = t_d + lambda`` with the book of 0, known at ``t_con = t_x + c``; the
  target active from ``t_act = t_con + lambda``;
* the stop triggered at the release of the first trade after ``t_con`` that reaches it,
  decided at ``t_lib + q`` and acting at ``t_d + lambda`` with the book of its minute; the
  target crossed strictly by a trade at its ``tau`` while active (touching it is not enough);
  each ``T_k`` after the entry paying
  ``rate * mark * X`` out of the margin; a mark liquidating a short when the isolated equity
  ``M + d X (P - P_bar)`` is at most ``X P r``;
* the first that closes, in economic order, and the result: what the funding moved plus the
  close (the target or the book at its price, or the whole margin left).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction

from hypothesis import example, given, settings
from hypothesis import strategies as st

from kbot.ledger.book import Book, LedgerError
from kbot.ledger.entries import EntryError
from kbot.ledger.events import Apertura, Reserva
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Comision, Futuros, Libro, Nivel
from kbot.sim.motor import Mercado, Plan, TasaFunding, ValorMark, simular
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import Posicion
from kbot.sim.tiempos import Tiempos
from tests.unit.sim.test_motor import T0, book_

S = timedelta(seconds=1)
TIEMPOS = Tiempos(L=2 * S, V=5 * S, lam=S / 5, c=S / 2, delta=S, ejecucion=10 * S)
Q = S / 10
R = Fraction(12, 10000)  # r^mod
ENTRY = 100
HASTA = 30 * 60
NO_FEE = Comision(D("0"), "conjunto:prueba")


@dataclass(frozen=True)
class Mundo:
    direction: int
    contracts: int
    stop: int
    target: int | None
    trades: tuple[tuple[int, int], ...]  # (price, exit book price) at minutes 2, 4, 6...
    marks: tuple[int | None, ...]  # at minutes 3, 7, 11...
    funding: tuple[int | None, ...]  # the rate in units of 0.0001, at minutes 1, 5, 9...


def sec(minute: int, second: float) -> float:
    return minute * 60 + second


@st.composite
def mundos(draw) -> Mundo:
    d = draw(st.sampled_from((1, -1)))
    stop = draw(st.integers(80, 99)) if d == 1 else draw(st.integers(101, 190))
    if draw(st.booleans()):
        target = draw(st.integers(101, 130)) if d == 1 else draw(st.integers(70, 99))
    else:
        target = None
    trades = draw(st.lists(st.tuples(st.integers(60, 220), st.integers(50, 230)), max_size=6))
    marks = draw(st.lists(st.one_of(st.none(), st.integers(150, 260)), max_size=4))
    funding = draw(st.lists(st.one_of(st.none(), st.integers(-3, 3)), max_size=4))
    return Mundo(
        d, draw(st.integers(1, 3)), stop, target, tuple(trades), tuple(marks), tuple(funding)
    )


def mercado(w: Mundo) -> Mercado:
    entry_book = Libro("C0", (Nivel(D(ENTRY), D("50")),), (Nivel(D(ENTRY), D("50")),))
    books = [LibroRecibido(entry_book, T0, True)]
    ops = []
    for j, (price, book) in enumerate(w.trades):
        minute = 2 * (j + 1)
        tau = T0 + timedelta(seconds=sec(minute, 30))
        ops.append(Operacion(tau, D(price), j + 1, tau + 2 * S, tau + 2 * S))
        level = (Nivel(D(book), D("50")),)
        books.append(LibroRecibido(Libro(f"C{j + 1}", level, level), tau + S, True))
    marks = []
    for j, value in enumerate(w.marks):
        if value is not None:
            tau = T0 + timedelta(seconds=sec(4 * j + 3, 45))
            marks.append(ValorMark(tau, D(value), tau + S))
    funding = []
    for j, rate in enumerate(w.funding):
        if rate is not None:
            t_k = T0 + timedelta(seconds=sec(4 * j + 1, 15))
            funding.append(TasaFunding(t_k, D(rate) / 10000))
            marks.append(ValorMark(t_k, D(ENTRY), t_k + 2 * S))
    return Mercado(
        operaciones=tuple(ops),
        marks=tuple(sorted(marks, key=lambda m: m.tau)),
        libros=tuple(books),
        pruebas_libro=tuple(T0 + k * S for k in range(HASTA + 1)),
        funding=tuple(funding),
    )


def oraculo(w: Mundo) -> tuple[Fraction, str]:
    """The result and how the position ended: «objetivo», «stop», «liquidacion» or open."""
    d, n = w.direction, w.contracts
    x = Fraction(n)
    notional = x * ENTRY
    margin = notional  # one contract of multiplier 1 at 100: lambda = 1
    t_x0 = 1 + 0.2
    t_con0 = t_x0 + 0.5
    t_act = t_con0 + 0.2
    events: list[tuple[float, str, object]] = []
    for j, (price, book) in enumerate(w.trades):
        tau, released = sec(2 * (j + 1), 30), sec(2 * (j + 1), 32)
        if w.target is not None and tau >= t_act and (price - w.target) * d > 0:
            events.append((tau, "objetivo", None))
        if released > t_con0 and (w.stop - price) * d >= 0:
            events.append((released + 0.1 + 0.2, "stop", book))
    for j, value in enumerate(w.marks):
        if value is not None:
            events.append((sec(4 * j + 3, 45), "mark", value))
    for j, rate in enumerate(w.funding):
        if rate is not None:
            events.append((sec(4 * j + 1, 15), "funding", rate))
    stop_seen = False
    res = Fraction(0)
    for _, kind, value in sorted(events, key=lambda e: e[0]):
        if kind == "stop":
            if stop_seen:
                continue  # the stop triggers once, at the first crossing released
            stop_seen = True
            return res + d * x * (Fraction(value) - ENTRY), "stop"
        if kind == "objetivo":
            if stop_seen:
                continue
            return res + d * x * (Fraction(w.target) - ENTRY), "objetivo"
        if kind == "funding":
            paid = d * Fraction(value, 10000) * ENTRY * x
            res -= paid
            margin -= paid
            continue
        price = Fraction(value)
        if margin + d * (x * price - notional) <= x * price * R:
            return res - margin, "liquidacion"
    return res, "abierta"


def replay(w: Mundo):
    book = book_(Book(), Apertura(T0, "apertura", D("10000")))
    reserved = D(ENTRY * w.contracts)
    book = book_(book, Reserva(T0, "reserva", "o1", "p", reserved))
    p = Posicion("p", Futuros("TESTUSDTM", D("1")), w.direction, book)
    plan = Plan(
        entrada="o1",
        stop_id="s1",
        t_d=T0 + S,
        aprobada=D(w.contracts),
        reservada=reserved,
        stop=D(w.stop),
        comision=NO_FEE,
        objetivo_id="t1" if w.target is not None else None,
        objetivo=D(w.target) if w.target is not None else None,
        r_mod=D(R.numerator) / D(R.denominator),
    )
    try:
        return simular(p, plan, mercado(w), TIEMPOS, Q, T0 + HASTA * S, 24)
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S24 | el ledger rechaza: {error}") from error


def check(w: Mundo) -> None:
    expected, how = oraculo(w)
    sim = replay(w)
    assert not sim.resoluciones and sim.suspenso is None, "S24 | the minutes order everything"
    assert sim.posicion.res == expected, f"S24 | the result of the oracle ({how})"
    assert sim.posicion.cerrada == (how != "abierta"), f"S24 | closed by {how}"
    names = {e.name for a in sim.asentados for e in a.eventos}
    assert ("liquidacion" in names) == (how == "liquidacion"), "S21 | liquidated or not"
    if how == "stop":
        path = sim.recorrido
        assert path is not None and path.t_lib is not None and path.t_x is not None, (
            "S24 | the path of the stop exit"
        )
        assert path.t_x - path.t_lib == Q + TIEMPOS.lam, "S24 | t_x = t_lib + q + lambda"


@settings(max_examples=300, deadline=None)
@given(mundos())
@example(Mundo(1, 2, 95, 110, ((96, 99), (94, 93), (120, 120)), (), ()))  # the stop at 93
@example(Mundo(1, 1, 95, 110, ((111, 99), (94, 93)), (), ()))  # the target first
@example(Mundo(-1, 1, 150, None, ((140, 140), (160, 170)), (210,), ()))  # liquidated at 3:45
@example(Mundo(-1, 2, 150, None, ((160, 170),), (210,), (2,)))  # the stop before the mark
@example(Mundo(1, 3, 90, None, (), (), (1, -2, None, 3)))  # open, paying and receiving
@example(Mundo(-1, 1, 190, 95, ((100, 100), (96, 98)), (199, 200), (3,)))  # 200 liquidates
def test_the_engine_agrees_with_its_oracle(w: Mundo) -> None:
    check(w)
