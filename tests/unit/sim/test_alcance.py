"""The marks that can liquidate a position (02 §7.2.12, point 2, rule S36): with any fundings and
any partial closings before it, whatever their roundings add up to, a mark that liquidates is in the
reach, and one that the reach says that always does it, does it."""

from __future__ import annotations

import random
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, Inexact, localcontext
from decimal import Decimal as D
from fractions import Fraction

import pytest

from kbot.ledger import accounts as acc
from kbot.ledger.book import Book
from kbot.ledger.events import Apertura, CierreFutures, Funding, MargenFutures, Reserva
from kbot.sim.lote import Futuros
from kbot.sim.posicion import (
    Alcance,
    FundingTk,
    Posicion,
    alcance,
    cota,
    importe_funding,
    liquida,
    redondeos,
)
from tests.unit.sim.test_motor import T0, at, book_

STEP = D("1E-18")
R_MOD = D("0.0012")


def opened(contracts: int, multiplier: D, price: D, margin: D, direction: int = 1) -> Posicion:
    book = Book()
    for event in (
        Apertura(T0, "apertura", D("1E9")),
        Reserva(T0, "reserva", "o1", "p", margin),
        MargenFutures(
            T0, "lote", "o1", "p", "X", direction, multiplier, contracts, price, margin, True
        ),
    ):
        book = book_(book, event)
    return Posicion("p", Futuros("X", multiplier), direction, book)


def margin(p: Posicion) -> Fraction:
    return Fraction(p.book.balance(acc.margin(p.id)))


def cushion(p: Posicion) -> Fraction:
    """What keeps a contract from its liquidation, whatever the mark: M / N - d K / N."""
    memory = p.book.futures[p.id]
    return (margin(p) - memory.direction * Fraction(memory.notional)) / memory.contracts


def limit(p: Posicion, r_mod: D, over: Fraction = Fraction(0)) -> tuple[D, D]:
    """The two decimals of 40 digits around the price at which the position is liquidated."""
    memory = p.book.futures[p.id]
    d = memory.direction
    price = -d * (cushion(p) + over) / Fraction(memory.multiplier) / (1 - d * Fraction(r_mod))
    out = []
    for rounding in (ROUND_FLOOR, ROUND_CEILING):
        with localcontext() as ctx:
            ctx.prec, ctx.rounding, ctx.traps[Inexact] = 40, rounding, False
            out.append(Decimal(price.numerator) / Decimal(price.denominator))
    return out[0], out[1]


def inside(p: Posicion, reach: Alcance, r_mod: D, label: str) -> None:
    """No state that the ledger gives leaves the reach, and neither does any mark near it."""
    d = reach.direccion
    low, high = reach.bajo - d * reach.nocional, reach.alto - d * reach.nocional
    assert low <= cushion(p) <= high, f"S36 | {label}: the margin and the notional of a contract"
    top = reach.tope()
    for mark in {*limit(p, r_mod), *limit(p, r_mod, high - cushion(p))}:
        if mark <= 0:
            continue
        dies = liquida(p, mark, r_mod)
        assert reach.puede(mark) or not dies, f"S36 | {label}: {mark} liquidates, out of reach"
        assert dies or not reach.seguro(mark), f"S36 | {label}: {mark} should always liquidate"
        assert top is not None, f"S36 | {label}: there is a price that they all reach"
        assert not dies or (mark <= top if d == 1 else mark >= top), f"S36 | {label}: the top"


@pytest.mark.parametrize("direction", [1, -1])
def test_with_nothing_to_come_the_reach_of_a_contract_is_its_liquidation(direction: int) -> None:
    price, r_mod = D("100"), D("0.02")
    p = opened(1, D(1), price, D(2), direction)  # both at 100: 98 / 0.98 and 102 / 1.02
    reach = alcance(p, r_mod, ())
    assert reach is not None, "S36 | it is open"
    for mark, dies in ((price, True), (price + direction * STEP, False)):
        got = liquida(p, mark, r_mod), reach.puede(mark), reach.seguro(mark)
        assert got == (dies, dies, dies), f"S36 | {direction} at {mark}"


@pytest.mark.parametrize(
    ("rate", "mark"), [("5E-15", "2.0024036E-9"), ("1E-15", "2.0022035E-9"), ("0", "1.0E-10")]
)
def test_two_million_roundings_of_a_funding_stay_in_the_reach(rate: str, mark: str) -> None:
    """F5E2C-04: half a step, or a tenth, of funding is booked as a whole one, two million times."""
    p = opened(1, D("0.001"), D("100"), D("0.1"))
    cobro = FundingTk("funding:x", at(1), D(rate), D("0.1"))
    exact, paid = importe_funding(p, D(rate), D("0.1"))
    assert exact == D(rate).scaleb(-4), "S36 | the exact funding of a contract"
    assert paid == (STEP if exact else 0), "S36 | it rounds against the account"
    q = p
    for n in range(50):
        q = funded(q, cobro, n)
    assert margin(q) == margin(p) - 50 * Fraction(paid), "S36 | one after another"
    n = 2_000_001
    after = opened(1, D("0.001"), D("100"), D("0.1") - n * paid)
    reach = cota(p, R_MOD, n * Fraction(exact), Fraction(0), n)
    if exact:
        assert liquida(after, D(mark), R_MOD), "S36 | the ledger liquidates it"
        assert reach.puede(D(mark)), "S36 | the reach grows with the fundings to come"
    inside(after, reach, R_MOD, "two million fundings")


def test_the_closings_of_a_contract_at_a_time_stay_in_the_bound() -> None:
    """1 + 1/2 + ... + 1/(N - 1), against the binary digits of N - 1."""
    total = Fraction(0)
    for n in range(1, 2000):
        _, given = redondeos(n, 0)
        assert 2 * total * Fraction(STEP) <= given, f"S36 | the closings of {n} contracts"
        total += Fraction(1, n)


def funded(p: Posicion, cobro: FundingTk, n: int) -> Posicion:
    assert cobro.tasa is not None and cobro.mark is not None
    _, paid = importe_funding(p, cobro.tasa, cobro.mark)
    if paid == 0:
        return p
    return replace(p, book=book_(p.book, Funding(at(n + 1), f"f{n}", "p", paid)))


def test_no_fundings_and_closings_leave_the_reach() -> None:
    """Random lives in the ledger, with amounts of a few steps, where the roundings are all, and
    with ordinary ones."""
    rng = random.Random(4)
    closed = 0
    for case in range(400):
        tiny = rng.random() < 0.7
        contracts = rng.choice((1, 2, 3, 4, 5, 7, 8, 9, 16, 33, 100))
        multiplier = D(1) if tiny else D(rng.choice(("1", "0.001", "0.01", "10")))
        price = rng.randint(1, 40) * STEP if tiny else D(rng.randint(10**4, 10**7)).scaleb(-3)
        signs = rng.choice(((-1, 1), (1,), (-1,)))
        margin_ = (
            rng.randint(1, 40) * STEP * contracts
            if tiny
            else (price * multiplier * contracts / rng.randint(3, 40)).quantize(STEP)
        )
        p = start = opened(contracts, multiplier, price, margin_, rng.choice((1, -1)))
        cobros = [
            FundingTk(
                f"funding:{n}",
                at(n + 1),
                D(rng.choice(signs) * rng.randint(0, 60)).scaleb(
                    -19 if tiny else rng.choice((-19, -5))
                ),
                D(1) if tiny else price,
            )
            for n in range(rng.randint(0, 6))
        ]
        reach = alcance(start, R_MOD, cobros)
        assert reach is not None, "S36 | it is open"
        steps: list[FundingTk | None] = [*cobros, *[None] * rng.randint(0, contracts - 1)]
        rng.shuffle(steps)
        for n, step in enumerate(steps):
            left = p.book.futures["p"].contracts
            if step is not None:
                p = funded(p, step, n)
            elif left > 1:
                size = 1 if rng.random() < 0.7 else rng.randint(1, left - 1)
                event = CierreFutures(at(n + 1), f"c{n}", "p", size, price)
                p, closed = replace(p, book=book_(p.book, event)), closed + 1
            inside(p, reach, R_MOD, f"case {case}, step {n}")
    assert closed > 1000, "S36 | the lives close by parts"
