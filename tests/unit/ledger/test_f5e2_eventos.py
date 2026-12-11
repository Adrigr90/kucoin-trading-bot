"""The two events F5-E2 adds to the ledger (02 §7.2.5 and §7.2.8).

``cierre_polvo`` moves all the open quantity of a Spot position to the residual portfolio,
without a sale (F5E2-04); ``correccion`` books the difference of the result accounts between
two branches, from cash_free and the rest to the deficit (F5E2-10). And the threshold ``u``
of the simulator reaches the dust through the ``min_base`` of an ordinary sale.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal as D

import pytest

from kbot.ledger import accounts as acc
from kbot.ledger.book import Book, LedgerError, aplicar
from kbot.ledger.entries import Template
from kbot.ledger.events import (
    CierreFutures,
    CierrePolvo,
    CompraSpot,
    Correccion,
    Event,
    MargenFutures,
    Reserva,
    VentaSpot,
)
from tests.unit.ledger.escenarios import Libro, day, fee


def bal(libro: Libro, account: acc.Account) -> D:
    return libro.book.balance(account)


def spot_bought(prefix: str, q: str = "0.01", fee_base: str = "0.00001") -> Libro:
    """0.01 BTC bought at 60000 with its fee in BTC: 0.00999 open (F5E2-04)."""
    r = Libro(prefix)
    paid = D(q) * D("60000")
    r.post(Reserva(day(0), r.key(), "o1", "p", paid))
    r.post(
        CompraSpot(day(0), r.key(), "o1", "p", "BTC", D(q), D("60000"), fee(fee_base, "BTC"), True)
    )
    return r


def correccion(
    r: Libro, position: str = "p", revision: int = 2, base: int = 1, **amounts: str
) -> Event:
    values = {"realized_pnl": "0", "fees": "0", "funding": "0", "liquidation_loss": "0"} | amounts
    return Correccion(
        day(2),
        r.key(),
        position,
        f"r-{position}",
        revision,
        base,
        D(values["realized_pnl"]),
        D(values["fees"]),
        D(values["funding"]),
        D(values["liquidation_loss"]),
    )


# cierre_polvo ------------------------------------------------------------------------------


def test_nothing_tradeable_goes_whole_to_dust_and_closes_the_position() -> None:
    r = spot_bought("cp")
    assert bal(r, acc.spot_qty("BTC", "p")) == D("0.00999")
    record = r.post(CierrePolvo(day(0, 1), r.key(), "p", "BTC", D("60000")))
    assert [e.template for e in record.entries] == [Template.TRASPASO_POLVO]
    assert bal(r, acc.spot_qty("BTC", "p")) == 0
    assert bal(r, acc.spot_cost("BTC", "p")) == 0
    assert acc.spot_qty("BTC", "p") in r.book.closed
    assert bal(r, acc.dust("BTC")) == D("0.00999")
    assert bal(r, acc.dust_cost("BTC")) == D("599.4")
    assert r.book.dust_origins["BTC"] == ("p",)


def test_a_dust_close_needs_an_open_position_and_a_bid() -> None:
    r = spot_bought("cpx")
    for wrong in (
        CierrePolvo(day(0, 1), r.key(), "otra", "BTC", D("60000")),
        CierrePolvo(day(0, 1), r.key(), "p", "BTC", D("0")),
        CierrePolvo(day(0, 1), r.key(), "p", "USDT", D("1")),
    ):
        with pytest.raises(LedgerError):
            aplicar(r.book, wrong)
    r.post(CierrePolvo(day(0, 1), r.key(), "p", "BTC", D("60000")))
    with pytest.raises(LedgerError):
        aplicar(r.book, CierrePolvo(day(0, 2), r.key(), "p", "BTC", D("60000")))


def test_the_threshold_u_moves_a_residue_above_the_minimum_to_dust() -> None:
    """0.999 with step 0.01 and minimum 0.001: u = 0.01, 0.99 sold, 0.009 to dust (F5E2-04)."""
    r = Libro("umbral")
    r.post(Reserva(day(0), r.key(), "o1", "p", D("999")))
    r.post(CompraSpot(day(0), r.key(), "o1", "p", "ETH", D("0.999"), D("1000"), None, True))
    sale = VentaSpot(
        day(0, 1), r.key(), "p", "ETH", D("0.99"), D("1000"), None, D("0.01"), D("1000")
    )
    record = r.post(sale)
    assert [e.template for e in record.entries] == [Template.VENTA_SPOT, Template.TRASPASO_POLVO]
    assert bal(r, acc.dust("ETH")) == D("0.009")
    assert acc.spot_qty("ETH", "p") in r.book.closed
    # With the real minimum, the same sale leaves 0.009 open that nobody can sell.
    other = Libro("minimo")
    other.post(Reserva(day(0), other.key(), "o1", "p", D("999")))
    other.post(CompraSpot(day(0), other.key(), "o1", "p", "ETH", D("0.999"), D("1000"), None, True))
    other.post(dataclasses.replace(sale, key=other.key(), min_base=D("0.001")))
    assert bal(other, acc.spot_qty("ETH", "p")) == D("0.009")


# correccion --------------------------------------------------------------------------------


def test_a_correction_with_cash_takes_it_from_cash_free() -> None:
    r = spot_bought("cc")
    r.post(CierrePolvo(day(0, 1), r.key(), "p", "BTC", D("60000")))
    cash, res = bal(r, acc.CASH_FREE), r.book.res.get("p", D(0))
    record = r.post(correccion(r, realized_pnl="5"))
    assert [e.template for e in record.entries] == [Template.CORRECCION]
    assert bal(r, acc.CASH_FREE) == cash - 5
    assert bal(r, acc.DEFICIT) == 0
    assert r.book.res["p"] == res - 5
    assert not record.entries[0].incident


def test_a_correction_without_cash_goes_to_the_deficit() -> None:
    """The review's case: with cash_free at 0, a delta of -100 is 100 more of deficit."""
    r = Libro("cd")
    r.post(Reserva(day(0), r.key(), "o1", "p", D("10000")))
    r.post(CompraSpot(day(0), r.key(), "o1", "p", "BTC", D("0.1"), D("100000"), None, True))
    assert bal(r, acc.CASH_FREE) == 0
    record = r.post(correccion(r, realized_pnl="100"))
    assert bal(r, acc.CASH_FREE) == 0
    assert bal(r, acc.DEFICIT) == D("-100")
    assert record.entries[0].deficit == 100 and record.entries[0].incident


def test_a_correction_splits_between_cash_and_deficit() -> None:
    r = Libro("cm")
    r.post(Reserva(day(0), r.key(), "o1", "p", D("9970")))
    r.post(CompraSpot(day(0), r.key(), "o1", "p", "BTC", D("0.0997"), D("100000"), None, True))
    assert bal(r, acc.CASH_FREE) == 30
    r.post(correccion(r, fees="40"))
    assert bal(r, acc.CASH_FREE) == 0
    assert bal(r, acc.DEFICIT) == D("-10")


def test_a_correction_of_delta_zero_moves_only_result_accounts() -> None:
    r = spot_bought("c0")
    cash = bal(r, acc.CASH_FREE)
    record = r.post(correccion(r, realized_pnl="3", fees="-3"))
    accounts = {p.account for p in record.entries[0].postings}
    assert accounts == {acc.REALIZED_PNL, acc.FEES}
    assert bal(r, acc.CASH_FREE) == cash


@pytest.mark.parametrize(
    ("revision", "base", "amounts"),
    [
        (2, 1, {"realized_pnl": "-1"}),  # an improvement
        (2, 1, {}),  # nothing to correct
        (1, 1, {"realized_pnl": "1"}),  # not after its base
        (3, 0, {"realized_pnl": "1"}),  # no base
        (2, 1, {"realized_pnl": "0.0000000000000000001"}),  # 19 decimals
    ],
)
def test_a_wrong_correction_is_refused(revision: int, base: int, amounts: dict[str, str]) -> None:
    r = spot_bought("cw")
    with pytest.raises(LedgerError):
        aplicar(r.book, correccion(r, revision=revision, base=base, **amounts))


def test_a_correction_never_touches_an_account_of_the_position() -> None:
    r = spot_bought("cn")
    r.post(CierrePolvo(day(0, 1), r.key(), "p", "BTC", D("60000")))
    record = r.post(correccion(r, realized_pnl="2", funding="1"))
    kinds = {p.account.kind for p in record.entries[0].postings}
    assert kinds <= {
        acc.Kind.REALIZED_PNL,
        acc.Kind.FEES,
        acc.Kind.FUNDING,
        acc.Kind.LIQUIDATION_LOSS,
        acc.Kind.CASH_FREE,
        acc.Kind.DEFICIT_SIMULADO,
    }


def test_the_book_is_untouched_when_an_event_is_refused() -> None:
    r = spot_bought("ci")
    before = r.book
    with pytest.raises(LedgerError):
        aplicar(r.book, correccion(r, realized_pnl="-1"))
    assert r.book is before
    assert isinstance(before, Book)


# the signs of a correction, between two real branches (F5E2-16) ----------------------------

RESULT = (acc.REALIZED_PNL, acc.FEES, acc.FUNDING, acc.LIQUIDATION_LOSS)


def futures_branch(prefix: str, direction: int, close: str, close_fee: str | None = None) -> Libro:
    """One contract of m = 1 at 100, with 1000 of capital, closed at ``close``."""
    r = Libro(prefix, capital=D("1000"))
    r.post(Reserva(day(0), r.key(), "o1", "p", D("100")))
    r.post(
        MargenFutures(
            day(0), r.key(), "o1", "p", "XUSDTM", direction, D(1), 1, D(100), D(100), True
        )
    )
    r.post(
        CierreFutures(
            day(1), r.key(), "p", 1, D(close), fee(close_fee) if close_fee is not None else None
        )
    )
    return r


@pytest.mark.parametrize(
    ("label", "booked", "new", "delta"),
    [
        ("de un beneficio de 10 a 0", (1, "110", None), (1, "100", None), "-10"),
        ("una pérdida que crece", (1, "95", None), (1, "90", None), "-5"),
        ("un original con déficit", (-1, "1200", None), (-1, "1300", None), "-100"),
        ("delta 0 repartido de otra forma", (1, "111", "1"), (1, "110", None), "0"),
    ],
)
def test_a_correction_books_the_signed_differences_of_the_balances(
    label: str, booked: tuple, new: tuple, delta: str
) -> None:
    a = futures_branch(f"a-{label}", *booked)
    b = futures_branch(f"b-{label}", *new)
    diffs = {account: bal(b, account) - bal(a, account) for account in RESULT}
    res_before, cash_before, deficit_before = (
        a.book.res.get("p", D(0)),
        bal(a, acc.CASH_FREE),
        bal(a, acc.DEFICIT),
    )
    assert b.book.res.get("p", D(0)) - res_before == D(delta)
    # The result differences add up to -delta; cash and deficit, to delta.
    assert sum(diffs.values()) == -D(delta)
    record = a.post(
        correccion(
            a,
            realized_pnl=str(diffs[acc.REALIZED_PNL]),
            fees=str(diffs[acc.FEES]),
            funding=str(diffs[acc.FUNDING]),
            liquidation_loss=str(diffs[acc.LIQUIDATION_LOSS]),
        )
    )
    (entry,) = record.entries
    legs = {p.account: p.amount for p in entry.postings}
    assert {k: v for k, v in legs.items() if k in RESULT} == {k: v for k, v in diffs.items() if v}
    cash_legs = legs.get(acc.CASH_FREE, D(0)) + legs.get(acc.DEFICIT, D(0))
    assert cash_legs == D(delta)
    assert sum(legs.values()) == 0
    assert a.book.res.get("p", D(0)) - res_before == D(delta)
    for account in RESULT:
        assert bal(a, account) == bal(b, account)
    # The net resources (cash minus deficit) are the new branch's, and the deficit never shrinks.
    assert bal(a, acc.CASH_FREE) + bal(a, acc.DEFICIT) == bal(b, acc.CASH_FREE) + bal(
        b, acc.DEFICIT
    )
    assert bal(a, acc.DEFICIT) <= deficit_before and bal(a, acc.CASH_FREE) <= cash_before
    if D(delta) == 0:
        assert acc.CASH_FREE not in legs and acc.DEFICIT not in legs
