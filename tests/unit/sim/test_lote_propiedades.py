"""Random books and orders against the rules of a lot (02 §7.2.5) and an oracle of its own.

Each check names its rule, for the mutants tool: S1 the keys of a lot are its order, its
trigger and 1..n; S2 the quantities are multiples of the step (whole contracts in Futures)
and never more than approved or open; S3 an entry spends at most its reservation, with the
very amounts the ledger books, and its last event closes it; S4 a lot never takes more of a
level than the level has, across attempts on the same book; S5 the ledger accepts every lot
and ends as the rules say; S6 the quantity of an entry and of an exit is the oracle's; S7 the
last sale that ends an exit carries u, the others the least minimum; S8 the same inputs give
the same lot.

The oracle walks the book with ``fractions.Fraction`` and its own rounding to 18 decimals; it
never calls ``kbot.sim``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal as D
from fractions import Fraction as F
from math import ceil, floor

import hypothesis.strategies as st
from hypothesis import HealthCheck, Phase, given, settings

from kbot.ledger import accounts as acc
from kbot.ledger.book import LedgerError
from kbot.ledger.events import (
    CierreFutures,
    CierrePolvo,
    CompraSpot,
    Liberacion,
    MargenFutures,
    Reserva,
    VentaSpot,
)
from kbot.sim.lote import (
    ASK,
    BID,
    TINY,
    Comision,
    Futuros,
    Libro,
    Lote,
    Nivel,
    Spot,
    entrada_futuros,
    entrada_spot,
    salida_futuros,
    salida_spot,
)
from tests.unit.ledger.escenarios import Libro as Cuenta
from tests.unit.ledger.escenarios import day

AT = day(0)
SCALE = F(1, 10**18)
SHRINK = os.environ.get("KBOT_SIM_SHRINK", "1") == "1"
SETTINGS = settings(
    max_examples=int(os.environ.get("KBOT_SIM_EXAMPLES", "300")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    phases=tuple(p for p in Phase if SHRINK or p not in (Phase.shrink, Phase.explain)),
)


# the oracle's rounding -------------------------------------------------------------------------


def q_half_even(x: F) -> F:
    n = x / SCALE
    lo = floor(n)
    rest = n - lo
    if rest > F(1, 2) or (rest == F(1, 2) and lo % 2 == 1):
        lo += 1
    return lo * SCALE


def q_ceil(x: F) -> F:
    return ceil(x / SCALE) * SCALE


def u_oracle(step: F, min_base: F, min_funds: F, bid: F) -> F:
    k = 1
    while k * step < min_base or k * step * bid < min_funds:
        k += 1
    return k * step


# strategies ----------------------------------------------------------------------------------

STEPS = [D("1"), D("0.1"), D("0.01"), D("0.001"), D("0.00001")]
RATES = [D("0"), D("0.001"), D("0.0015"), D("0.0006")]


@st.composite
def prices(draw: st.DrawFn, n: int, rising: bool) -> list[D]:
    start = draw(st.integers(1, 5000))
    cents = draw(st.sampled_from([1, 10, 100, 10**4]))
    out, value = [], start * cents
    for _ in range(n):
        out.append(D(value) / cents)
        gap = draw(st.integers(1, 3 * cents))
        value = value + gap if rising else max(1, value - gap)
    # strictly monotone, best first
    seen: list[D] = []
    for p in out:
        if not seen or (p > seen[-1] if rising else p < seen[-1]):
            seen.append(p)
    return seen


@st.composite
def levels(draw: st.DrawFn, step: D, rising: bool, whole: bool = False) -> tuple[Nivel, ...]:
    n = draw(st.integers(0, 5))
    out = []
    for price in draw(prices(n, rising)):
        units = draw(st.integers(1, 400))
        qty = D(units) if whole else step * units + draw(st.sampled_from([D(0), step / 4]))
        out.append(Nivel(price, qty))
    return tuple(out)


@st.composite
def spots(draw: st.DrawFn) -> Spot:
    step = draw(st.sampled_from(STEPS))
    return Spot(
        "X",
        step,
        step * draw(st.integers(1, 20)),
        draw(st.sampled_from([D("0"), D("0.1"), D("1"), D("10")])),
    )


def fee(draw: st.DrawFn) -> Comision:
    return Comision(draw(st.sampled_from(RATES)), "conjunto:prueba")


# common checks -------------------------------------------------------------------------------


def check_keys(lote: Lote, order: str, trigger: str) -> None:
    keys = [event.key for event in lote.events]
    assert keys == [f"{order}:{trigger}:{n}" for n in range(1, len(keys) + 1)], (
        "S1 | las claves del lote"
    )


def check_consumption(libro: Libro, lote: Lote) -> None:
    for side, lv in ((BID, libro.bids), (ASK, libro.asks)):
        for level in lv:
            taken = lote.consumo.get((libro.book_id, side, level.price), D(0))
            assert 0 <= taken <= level.qty, "S4 | la liquidez consumida"


def post_all(cuenta: Cuenta, lote: Lote) -> None:
    """The lot posted to the ledger; a refusal is a broken rule (S5), not a harness error."""
    for event in lote.events:
        try:
            cuenta.post(event)
        except LedgerError as error:
            raise AssertionError(f"S5 | el ledger rechaza el lote: {error}") from error


# Spot entry ----------------------------------------------------------------------------------


@dataclass
class EntryOracle:
    taken: F
    spent: F
    cancelled: bool


def spot_entry_oracle(asks, spot: Spot, approved: F, reserved: F, rate: F) -> EntryOracle:
    step = F(spot.step)
    taken, spent, depth_ended = F(0), F(0), True
    for level in asks:
        avail = floor(F(level.qty) / step) * step
        if avail <= 0:
            continue
        room = reserved - spent
        k = min(avail, approved - taken) / step
        q = floor(k) * step
        while q > 0 and q_half_even(q * F(level.price)) > room:
            q -= step
        if q <= 0 or q_half_even(q * F(level.price)) == 0:
            depth_ended = False
            break
        if q_ceil(q * rate) >= q:
            depth_ended = False
            break
        taken, spent = taken + q, spent + q_half_even(q * F(level.price))
        if q < avail or taken == approved:
            depth_ended = False
            break
    below = taken < F(spot.min_base) or spent < F(spot.min_funds)
    cancelled = taken == 0 or (below and not depth_ended)
    return EntryOracle(F(0) if cancelled else taken, F(0) if cancelled else spent, cancelled)


@st.composite
def spot_entries(draw: st.DrawFn) -> tuple:
    spot = draw(spots())
    asks = draw(levels(spot.step, rising=True))
    approved = spot.step * draw(st.integers(1, 2000))
    reserved = D(draw(st.integers(1, 9000))) + D(draw(st.integers(0, 99))) / 100
    return spot, Libro("C1", (), asks), approved, reserved, fee(draw)


@SETTINGS
@given(spot_entries())
def test_a_spot_entry_against_the_oracle_and_the_ledger(case: tuple) -> None:
    spot, libro, approved, reserved, comision = case
    lote = entrada_spot("o1", "p", AT, libro, {}, spot, approved, reserved, comision)
    again = entrada_spot("o1", "p", AT, libro, {}, spot, approved, reserved, comision)
    assert again == lote, "S8 | las mismas entradas"
    check_keys(lote, "o1", "entrada")
    check_consumption(libro, lote)
    buys = [e for e in lote.events if isinstance(e, CompraSpot)]
    for e in buys:
        assert e.q > 0 and (e.q / spot.step) % 1 == 0, "S2 | las cantidades"
    assert sum((e.q for e in buys), D(0)) == lote.taken <= approved, "S2 | las cantidades"
    spent = sum((F(e.q) * F(e.price) for e in buys), F(0))
    spent_q = sum((q_half_even(F(e.q) * F(e.price)) for e in buys), F(0))
    assert spent_q <= F(reserved), "S3 | la reserva"
    last = lote.events[-1]
    if lote.cancelled:
        assert lote.events == (Liberacion(AT, "o1:entrada:1", "o1", "p", reserved, True),), (
            "S3 | la reserva"
        )
    elif isinstance(last, Liberacion):
        assert last.final and F(last.amount) == F(reserved) - spent_q and last.amount > 0, (
            "S3 | la reserva"
        )
    else:
        assert isinstance(last, CompraSpot) and last.final and spent_q == F(reserved), (
            "S3 | la reserva"
        )
    assert all(not e.final for e in lote.events[:-1]), "S3 | la reserva"
    oracle = spot_entry_oracle(libro.asks, spot, F(approved), F(reserved), F(comision.rate))
    assert (F(lote.taken), spent_q, lote.cancelled) == (
        oracle.taken,
        oracle.spent,
        oracle.cancelled,
    ), "S6 | el oráculo"
    del spent
    cuenta = Cuenta("pe")
    cuenta.post(Reserva(AT, "reserva", "o1", "p", reserved))
    post_all(cuenta, lote)
    assert acc.reserved("o1") in cuenta.book.closed, "S5 | el ledger"
    if buys:
        fees = sum((e.fee.amount for e in buys), D(0))
        assert cuenta.book.balance(acc.spot_qty("X", "p")) == lote.taken - fees, "S5 | el ledger"


# Futures entry and exit ----------------------------------------------------------------------


@st.composite
def futures_cases(draw: st.DrawFn) -> tuple:
    m = draw(st.sampled_from([D("1"), D("0.1"), D("0.001"), D("10")]))
    direction = draw(st.sampled_from([1, -1]))
    asks = draw(levels(D(1), rising=True, whole=True))
    bids = draw(levels(D(1), rising=False, whole=True))
    approved = draw(st.integers(1, 500))
    reserved = D(draw(st.integers(1, 9000))) + D(draw(st.integers(0, 99))) / 100
    return Futuros("XUSDTM", m), direction, Libro("C1", bids, asks), approved, reserved, fee(draw)


def futures_entry_oracle(levels_, m: F, approved: int, reserved: F, rate: F) -> int:
    taken, spent = 0, F(0)
    for level in levels_:
        avail = int(level.qty)
        room = reserved - spent
        n = 0
        while n + 1 <= min(avail, approved - taken):
            nxt = n + 1
            cost = q_half_even(nxt * m * F(level.price)) + q_ceil(nxt * m * F(level.price) * rate)
            if cost > room:
                break
            n = nxt
        if n <= 0 or q_half_even(n * m * F(level.price)) == 0:
            break
        cost = q_half_even(n * m * F(level.price)) + q_ceil(n * m * F(level.price) * rate)
        taken, spent = taken + n, spent + cost
        if n < avail or taken == approved:
            break
    return taken


@SETTINGS
@given(futures_cases())
def test_a_futures_entry_and_its_close_against_the_oracle_and_the_ledger(case: tuple) -> None:
    fut, direction, libro, approved, reserved, comision = case
    lote = entrada_futuros("o1", "p", AT, libro, {}, fut, direction, approved, reserved, comision)
    assert lote == entrada_futuros(
        "o1", "p", AT, libro, {}, fut, direction, approved, reserved, comision
    ), "S8 | las mismas entradas"
    check_keys(lote, "o1", "entrada")
    check_consumption(libro, lote)
    margins = [e for e in lote.events if isinstance(e, MargenFutures)]
    m, rate = F(fut.multiplier), F(comision.rate)
    for e in margins:
        assert isinstance(e.contracts, int) and e.contracts > 0 and e.direction == direction, (
            "S2 | las cantidades"
        )
        assert F(e.margin) == q_half_even(e.contracts * m * F(e.price)) > 0, "S3 | la reserva"
        assert F(e.fee.amount) == q_ceil(e.contracts * m * F(e.price) * rate), "S3 | la reserva"
    assert sum(e.contracts for e in margins) == lote.taken <= approved, "S2 | las cantidades"
    spent = sum((F(e.margin) + F(e.fee.amount) for e in margins), F(0))
    assert spent <= F(reserved), "S3 | la reserva"
    side = libro.asks if direction == 1 else libro.bids
    expected = futures_entry_oracle(side, m, approved, F(reserved), rate)
    assert lote.taken == expected, "S6 | el oráculo"
    cuenta = Cuenta("pf")
    cuenta.post(Reserva(AT, "reserva", "o1", "p", reserved))
    post_all(cuenta, lote)
    assert acc.reserved("o1") in cuenta.book.closed, "S5 | el ledger"
    if not margins:
        assert lote.cancelled, "S3 | la reserva"
        return
    # The close takes the other side of the same book; what the entry took is not shared.
    exit_lote = salida_futuros(
        "x1", "p", AT, libro, lote.consumo, fut, direction, int(lote.taken), comision
    )
    check_keys(exit_lote, "x1", "libro:C1")
    check_consumption(libro, exit_lote)
    closes = [e for e in exit_lote.events if isinstance(e, CierreFutures)]
    assert sum(e.contracts for e in closes) == exit_lote.taken <= lote.taken, "S2 | las cantidades"
    other = libro.bids if direction == 1 else libro.asks
    assert exit_lote.taken == min(lote.taken, sum(int(lv.qty) for lv in other)), "S6 | el oráculo"
    post_all(cuenta, exit_lote)
    if exit_lote.taken == lote.taken:
        assert "p" not in cuenta.book.futures or cuenta.book.futures["p"].contracts == 0, (
            "S5 | el ledger"
        )
        assert acc.margin("p") in cuenta.book.closed, "S5 | el ledger"


# Spot exit -----------------------------------------------------------------------------------


@st.composite
def spot_exits(draw: st.DrawFn) -> tuple:
    spot = draw(spots())
    bids = draw(levels(spot.step, rising=False))
    if not bids:
        bids = (Nivel(D(draw(st.integers(1, 5000))), spot.step * draw(st.integers(1, 50))),)
    open_units = draw(st.integers(1, 3000))
    extra = draw(st.sampled_from([D(0), spot.step / 8, spot.step / 2]))
    open_qty = spot.step * open_units + extra
    return spot, Libro("C1", bids, ()), open_qty, fee(draw), draw(st.integers(1, 3))


@SETTINGS
@given(spot_exits())
def test_a_spot_exit_sells_what_is_tradeable_across_attempts(case: tuple) -> None:
    spot, libro, open_qty, comision, attempts = case
    cuenta = Cuenta("ps")
    cuenta.post(Reserva(AT, "r", "o0", "p", open_qty))
    cuenta.post(CompraSpot(AT, "c", "o0", "p", "X", open_qty, D(1), None, True))
    step, bid = F(spot.step), F(libro.bids[0].price)
    u = u_oracle(step, F(spot.min_base), F(spot.min_funds), bid)
    consumo: dict = {}
    remaining = open_qty
    total_levels = sum((floor(F(lv.qty) / step) * step for lv in libro.bids), F(0))
    sold_total = F(0)
    for _ in range(attempts):
        if acc.spot_qty("X", "p") in cuenta.book.closed:
            break
        lote = salida_spot("x1", "p", AT, libro, consumo, spot, remaining, comision)
        assert lote == salida_spot("x1", "p", AT, libro, consumo, spot, remaining, comision), (
            "S8 | las mismas entradas"
        )
        check_keys(lote, "x1", "libro:C1")
        check_consumption(libro, lote)
        tradeable_o = floor(F(remaining) / step) * step
        tradeable_o = tradeable_o if tradeable_o >= u else F(0)
        if tradeable_o == 0:
            assert lote.events == (
                CierrePolvo(AT, "x1:libro:C1:1", "p", "X", libro.bids[0].price),
            ), "S7 | el mínimo de la venta"
        sales = [e for e in lote.events if isinstance(e, VentaSpot)]
        for e in sales:
            assert e.q > 0 and (F(e.q) / step).denominator == 1, "S2 | las cantidades"
        sold = sum((F(e.q) for e in sales), F(0))
        assert sold == F(lote.taken) <= tradeable_o, "S2 | las cantidades"
        left_in_book = total_levels - sold_total
        assert sold == min(tradeable_o, left_in_book), "S6 | el oráculo"
        if sales:
            ends = sold == tradeable_o
            assert [e.min_base for e in sales[:-1]] == [TINY] * (len(sales) - 1), (
                "S7 | el mínimo de la venta"
            )
            assert F(sales[-1].min_base) == (u if ends else F(TINY)), "S7 | el mínimo de la venta"
        post_all(cuenta, lote)
        sold_total += sold
        consumo = dict(lote.consumo)
        remaining = remaining - D(lote.taken)
        if tradeable_o and sold == tradeable_o:
            assert acc.spot_qty("X", "p") in cuenta.book.closed, "S5 | el ledger"
            assert cuenta.book.balance(acc.dust("X")) == remaining, "S5 | el ledger"
        elif tradeable_o == 0:
            assert acc.spot_qty("X", "p") in cuenta.book.closed, "S5 | el ledger"
        else:
            assert cuenta.book.balance(acc.spot_qty("X", "p")) == remaining > 0, "S5 | el ledger"
