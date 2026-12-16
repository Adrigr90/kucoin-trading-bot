"""The lot of an attempt (02 §7.2.5): its events, their keys, the financing of an entry, what
is tradeable and the dust, and the liquidity it takes. Every lot is applied to ``kbot.ledger``:
the lot computed is the one the ledger accepts and reproduces (F5E2-04, F5E2-05)."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from kbot.ledger import accounts as acc
from kbot.ledger.book import LedgerError
from kbot.ledger.entries import EntryError, Template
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
    TINY,
    Comision,
    Futuros,
    Libro,
    LoteError,
    Nivel,
    Spot,
    clave,
    entrada_futuros,
    entrada_spot,
    negociable,
    salida_futuros,
    salida_spot,
    umbral,
)
from tests.unit.ledger.escenarios import Libro as Cuenta
from tests.unit.ledger.escenarios import day
from tests.unit.sim.reglas import rechaza

AT = day(0)
FEE = Comision(D("0.001"), "conjunto:prueba")
NO_FEE = Comision(D("0"), "conjunto:prueba")
BTC = Spot("BTC", D("0.01"), D("0.01"), D("0.1"))


def book(
    bids: list[tuple[str, str]] = (), asks: list[tuple[str, str]] = (), c: str = "C1"
) -> Libro:
    return Libro(
        c,
        tuple(Nivel(D(p), D(q)) for p, q in bids),
        tuple(Nivel(D(p), D(q)) for p, q in asks),
    )


def apply(cuenta: Cuenta, lote) -> list:
    """The lot posted to the ledger; a refusal is a broken rule (S5), not a harness error."""
    records = []
    for event in lote.events:
        try:
            records.append(cuenta.post(event))
        except (LedgerError, EntryError) as error:
            raise AssertionError(f"S5 | el ledger rechaza el lote: {error}") from error
    return records


def bought(prefix: str, reserved: str, lote) -> Cuenta:
    cuenta = Cuenta(prefix)
    cuenta.post(Reserva(AT, "reserva", "o1", "p", D(reserved)))
    apply(cuenta, lote)
    return cuenta


# keys ----------------------------------------------------------------------------------------


def test_each_event_has_its_own_key() -> None:
    lote = entrada_spot(
        "o1", "p", AT, book(asks=[("100", "1"), ("101", "2")]), {}, BTC, D("2"), D("202"), FEE
    )
    keys = [event.key for event in lote.events]
    assert keys == ["o1:entrada:1", "o1:entrada:2", "o1:entrada:3"], (
        "S1 | each event has its own key"
    )
    assert len({(event.name, event.key) for event in lote.events}) == len(keys), (
        "S1 | each event has its own key"
    )
    with rechaza("S1", LoteError):
        clave("o1", "", 1)


def test_the_same_inputs_rebuild_the_same_lot() -> None:
    args = (
        "o1",
        "p",
        AT,
        book(asks=[("100", "1"), ("101", "2")]),
        {},
        BTC,
        D("2"),
        D("202"),
        FEE,
    )
    assert entrada_spot(*args) == entrada_spot(*args), "S8 | the same inputs rebuild the same lot"


def test_a_retry_rebuilds_the_same_keys_and_a_new_book_is_a_new_attempt() -> None:
    """The residual of F5E2-04: the attempt is its trigger, the book, never a counter."""
    libro = book(bids=[("100", "10")])
    first = salida_spot("x1", "p", AT, libro, {}, BTC, D("30"), FEE)
    # A lost response: the retry, from the same durable inputs, is the same request.
    retry = salida_spot("x1", "p", AT, libro, {}, BTC, D("30"), FEE)
    assert [e.key for e in retry.events] == [e.key for e in first.events] == ["x1:libro:C1:1"], (
        "S1 | a retry rebuilds the same keys"
    )
    assert retry == first, "S1 | a retry rebuilds the same lot"
    # Once booked, the same book gives nothing more, and a new book is a new trigger.
    again = salida_spot("x1", "p", AT, libro, first.consumo, BTC, D("20"), FEE)
    assert again.events == (), "S1 | the same book never acts twice"
    renewed = salida_spot(
        "x1", "p", AT, book(bids=[("99", "25")], c="C2"), first.consumo, BTC, D("20"), FEE
    )
    assert {e.key for e in renewed.events} == {"x1:libro:C2:1"}, "S1 | a new book, a new attempt"
    for wrong in ("", "intento:2", "libro:", "libro:C 1", "2"):
        with rechaza("S1", LoteError):
            clave("x1", wrong, 1)
    with rechaza("S1", LoteError):
        clave("x:1", "entrada", 1)


# Spot entries ---------------------------------------------------------------------------------


def test_a_two_level_entry_releases_what_it_did_not_spend() -> None:
    lote = entrada_spot(
        "o1", "p", AT, book(asks=[("100", "1"), ("101", "2")]), {}, BTC, D("2"), D("202"), FEE
    )
    buys = [e for e in lote.events if isinstance(e, CompraSpot)]
    assert [(e.q, e.price, e.final) for e in buys] == [
        (D("1"), D("100"), False),
        (D("1"), D("101"), False),
    ], "S3 | a two level entry releases what it did not spend"
    assert lote.events[-1] == Liberacion(AT, "o1:entrada:3", "o1", "p", D("1"), True), (
        "S3 | a two level entry releases what it did not spend"
    )
    cuenta = bought("e2", "202", lote)
    assert cuenta.book.balance(acc.spot_qty("BTC", "p")) == D("2") - D("0.002"), (
        "S3 | a two level entry releases what it did not spend"
    )
    assert acc.reserved("o1") in cuenta.book.closed, (
        "S3 | a two level entry releases what it did not spend"
    )


def test_an_entry_never_grows_with_a_better_price() -> None:
    lote = entrada_spot("o1", "p", AT, book(asks=[("50", "10")]), {}, BTC, D("2"), D("200"), FEE)
    assert lote.taken == D("2"), "S2 | an entry never grows with a better price"
    assert lote.events[-1] == Liberacion(AT, "o1:entrada:2", "o1", "p", D("100"), True), (
        "S2 | an entry never grows with a better price"
    )


def test_a_partial_entry_by_depth_cancels_the_rest_in_the_same_lot() -> None:
    lote = entrada_spot("o1", "p", AT, book(asks=[("100", "0.5")]), {}, BTC, D("2"), D("200"), FEE)
    assert lote.taken == D("0.5") and not lote.cancelled, (
        "S3 | a partial entry by depth cancels the rest in the same lot"
    )
    cuenta = bought("dp", "200", lote)
    assert cuenta.book.balance(acc.CASH_FREE) == D("10000") - D("50"), (
        "S3 | a partial entry by depth cancels the rest in the same lot"
    )


def test_an_entry_that_no_longer_fits_its_minimum_is_cancelled() -> None:
    expensive = Spot("BTC", D("0.01"), D("0.5"), D("0.1"))
    lote = entrada_spot(
        "o1", "p", AT, book(asks=[("1000", "5")]), {}, expensive, D("2"), D("200"), FEE
    )
    assert lote.cancelled and lote.taken == 0, (
        "S3 | an entry that no longer fits its minimum is cancelled"
    )
    assert lote.events == (Liberacion(AT, "o1:entrada:1", "o1", "p", D("200"), True),), (
        "S3 | an entry that no longer fits its minimum is cancelled"
    )
    bought("cancel", "200", lote)


def test_an_entry_whose_last_level_fits_exactly_uses_the_whole_reservation() -> None:
    lote = entrada_spot(
        "o1", "p", AT, book(asks=[("100", "1"), ("101", "1")]), {}, BTC, D("2"), D("201"), NO_FEE
    )
    assert isinstance(lote.events[-1], CompraSpot) and lote.events[-1].final, (
        "S3 | an entry whose last level fits exactly uses the whole reservation"
    )
    cuenta = bought("exacta", "201", lote)
    assert acc.reserved("o1") in cuenta.book.closed, (
        "S3 | an entry whose last level fits exactly uses the whole reservation"
    )


# Futures entries ------------------------------------------------------------------------------


def test_the_margin_is_the_notional_the_ledger_keeps() -> None:
    """The review's case: n = 1, m = 0.1, price 1.000000000000000001: a margin of 0.1."""
    fut = Futuros("AUSDTM", D("0.1"))
    lote = entrada_futuros(
        "o1", "p", AT, book(asks=[("1.000000000000000001", "5")]), {}, fut, 1, 1, D("1"), FEE
    )
    margin = lote.events[0]
    assert isinstance(margin, MargenFutures), "S3 | the margin is the notional the ledger keeps"
    assert margin.margin == D("0.1") and margin.fee.amount == D("0.000100000000000001"), (
        "S3 | the margin is the notional the ledger keeps"
    )
    cuenta = bought("m", "1", lote)
    assert cuenta.book.balance(acc.margin("p")) == D("0.1"), (
        "S3 | the margin is the notional the ledger keeps"
    )
    assert cuenta.book.futures["p"].notional == D("0.1"), (
        "S3 | the margin is the notional the ledger keeps"
    )


@pytest.mark.parametrize("direction", [1, -1])
def test_a_futures_entry_fits_its_reservation_to_the_unit(direction: int) -> None:
    fut = Futuros("XBTUSDTM", D("0.001"))
    side = (
        {"asks": [("60000", "2"), ("60010", "5")]}
        if direction == 1
        else {"bids": [("60000", "2"), ("59990", "5")]}
    )
    other = "60010" if direction == 1 else "59990"
    # Room for exactly three contracts: two at 60000 and one at the second level.
    exact = sum(
        (D(n) * D("0.001") * D(p) * (1 + D("0.001")) for n, p in (("2", "60000"), ("1", other))),
        D(0),
    )
    lote = entrada_futuros("o1", "p", AT, book(**side), {}, fut, direction, 10, exact, FEE)
    assert [e.contracts for e in lote.events if isinstance(e, MargenFutures)] == [2, 1], (
        "S6 | a futures entry fits its reservation to the unit"
    )
    assert lote.events[-1].final, "S6 | a futures entry fits its reservation to the unit"
    bought(f"f{direction}", str(exact), lote)


@pytest.mark.parametrize("direction", [1, -1])
def test_a_futures_entry_finances_its_fee_from_its_reservation(direction: int) -> None:
    """Room for the margins of three contracts but not for their fees: only two fit."""
    fut = Futuros("XBTUSDTM", D("0.001"))
    side = {"asks": [("60000", "5")]} if direction == 1 else {"bids": [("60000", "5")]}
    lote = entrada_futuros("o1", "p", AT, book(**side), {}, fut, direction, 10, D("180"), FEE)
    assert [e.contracts for e in lote.events if isinstance(e, MargenFutures)] == [2], (
        "S3 | the reservation pays the margin and its fee"
    )
    released = [e for e in lote.events if isinstance(e, Liberacion)]
    assert [e.amount for e in released] == [D("59.88")], (
        "S3 | the reservation pays the margin and its fee"
    )
    bought(f"fee{direction}", "180", lote)


# Spot exits -------------------------------------------------------------------------------------


def test_the_threshold_and_what_is_tradeable() -> None:
    eth = Spot("ETH", D("0.01"), D("0.001"), D("0"))
    assert umbral(eth, D("1000")) == D("0.01"), "S7 | the threshold and what is tradeable"
    assert negociable(D("0.999"), eth, D("1000")) == D("0.99"), (
        "S7 | the threshold and what is tradeable"
    )
    assert negociable(D("0.00999"), eth, D("1000")) == 0, "S7 | the threshold and what is tradeable"
    funds = Spot("X", D("1"), D("1"), D("10"))
    # 4 * 3 >= 10
    assert umbral(funds, D("3")) == D("4"), "S7 | the threshold and what is tradeable"
    assert negociable(D("3.5"), funds, D("3")) == 0, "S7 | the threshold and what is tradeable"


def test_an_exit_sells_what_is_tradeable_and_the_rest_goes_to_dust() -> None:
    """0.999 with step 0.01 and minimum 0.001: 0.99 sold, 0.009 to dust (F5E2-04)."""
    eth = Spot("ETH", D("0.01"), D("0.001"), D("0"))
    cuenta = Cuenta("dust")
    cuenta.post(Reserva(AT, "r", "o0", "p", D("999")))
    cuenta.post(CompraSpot(AT, "c", "o0", "p", "ETH", D("0.999"), D("1000"), None, True))
    lote = salida_spot("x1", "p", AT, book(bids=[("1000", "10")]), {}, eth, D("0.999"), FEE)
    (sale,) = lote.events
    assert isinstance(sale, VentaSpot) and sale.q == D("0.99") and sale.min_base == D("0.01"), (
        "S7 | an exit sells what is tradeable and the rest goes to dust"
    )
    records = apply(cuenta, lote)
    assert [e.template for e in records[0].entries] == [
        Template.VENTA_SPOT,
        Template.COMISION,
        Template.TRASPASO_POLVO,
    ], "S7 | an exit sells what is tradeable and the rest goes to dust"
    assert cuenta.book.balance(acc.dust("ETH")) == D("0.009"), (
        "S7 | an exit sells what is tradeable and the rest goes to dust"
    )
    assert acc.spot_qty("ETH", "p") in cuenta.book.closed, (
        "S7 | an exit sells what is tradeable and the rest goes to dust"
    )


def test_nothing_tradeable_is_a_single_dust_close() -> None:
    cuenta = Cuenta("nada")
    cuenta.post(Reserva(AT, "r", "o0", "p", D("600")))
    cuenta.post(CompraSpot(AT, "c", "o0", "p", "BTC", D("0.01"), D("60000"), None, True))
    cuenta.post(VentaSpot(AT, "v", "p", "BTC", D("0.00001"), D("60000"), None, TINY, D("60000")))
    lote = salida_spot("x1", "p", AT, book(bids=[("60000", "1")]), {}, BTC, D("0.00999"), FEE)
    assert lote.events == (CierrePolvo(AT, "x1:libro:C1:1", "p", "BTC", D("60000")),), (
        "S7 | nothing tradeable is a single dust close"
    )
    apply(cuenta, lote)
    assert acc.spot_qty("BTC", "p") in cuenta.book.closed, (
        "S7 | nothing tradeable is a single dust close"
    )


def test_no_dust_before_the_last_level() -> None:
    """The design's case: 0.02 with minimum 0.01 in two levels, 0.015 and 0.005."""
    coin = Spot("C", D("0.005"), D("0.01"), D("0"))
    cuenta = Cuenta("niveles")
    cuenta.post(Reserva(AT, "r", "o0", "p", D("2")))
    cuenta.post(CompraSpot(AT, "c", "o0", "p", "C", D("0.02"), D("100"), None, True))
    lote = salida_spot(
        "x1", "p", AT, book(bids=[("100", "0.015"), ("99", "1")]), {}, coin, D("0.02"), FEE
    )
    assert [(e.q, e.min_base) for e in lote.events] == [
        (D("0.015"), TINY),
        (D("0.005"), D("0.01")),
    ], "S7 | no dust before the last level"
    records = apply(cuenta, lote)
    assert Template.TRASPASO_POLVO not in {e.template for r in records for e in r.entries}, (
        "S7 | no dust before the last level"
    )
    assert acc.spot_qty("C", "p") in cuenta.book.closed, "S7 | no dust before the last level"


def test_a_partial_exit_keeps_the_rest_open_and_the_retry_does_not_recreate_liquidity() -> None:
    cuenta = Cuenta("parcial")
    cuenta.post(Reserva(AT, "r", "o0", "p", D("3000")))
    cuenta.post(CompraSpot(AT, "c", "o0", "p", "BTC", D("30"), D("100"), None, True))
    libro = book(bids=[("100", "10")])
    first = salida_spot("x1", "p", AT, libro, {}, BTC, D("30"), FEE)
    assert first.taken == D("10") and all(e.min_base == TINY for e in first.events), (
        "S4 | a partial exit keeps the rest open and the retry does not recreate liquidity"
    )
    apply(cuenta, first)
    again = salida_spot("x1", "p", AT, libro, first.consumo, BTC, D("20"), FEE)
    assert again.events == () and again.taken == 0, (
        "S4 | a partial exit keeps the rest open and the retry does not recreate liquidity"
    )
    renewed = salida_spot(
        "x1", "p", AT, book(bids=[("99", "25")], c="C2"), first.consumo, BTC, D("20"), FEE
    )
    assert renewed.taken == D("20"), (
        "S4 | a partial exit keeps the rest open and the retry does not recreate liquidity"
    )
    apply(cuenta, renewed)
    assert acc.spot_qty("BTC", "p") in cuenta.book.closed, (
        "S4 | a partial exit keeps the rest open and the retry does not recreate liquidity"
    )


# Futures exits ---------------------------------------------------------------------------------


@pytest.mark.parametrize("direction", [1, -1])
def test_a_futures_close_takes_the_other_side(direction: int) -> None:
    fut = Futuros("XBTUSDTM", D("0.001"))
    cuenta = Cuenta(f"cierre{direction}")
    cuenta.post(Reserva(AT, "r", "o0", "p", D("600")))
    cuenta.post(
        MargenFutures(
            AT, "m", "o0", "p", "XBTUSDTM", direction, D("0.001"), 10, D("60000"), D("600"), True
        )
    )
    libro = book(bids=[("60100", "4"), ("60000", "9")], asks=[("60200", "3"), ("60300", "9")])
    lote = salida_futuros("x1", "p", AT, libro, {}, fut, direction, 10, FEE)
    prices = [e.price for e in lote.events if isinstance(e, CierreFutures)]
    assert prices == ([D("60100"), D("60000")] if direction == 1 else [D("60200"), D("60300")]), (
        "S2 | a futures close takes the other side"
    )
    apply(cuenta, lote)
    assert acc.margin("p") in cuenta.book.closed, "S2 | a futures close takes the other side"
