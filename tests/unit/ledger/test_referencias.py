"""The reference cases of 02 §15 that the ledger fixes exactly (F5-A1, F5-A2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from kbot.ledger import accounts as acc
from kbot.ledger.book import Book, LedgerError, aplicar, cantidades_venta_total
from kbot.ledger.entries import Template
from kbot.ledger.events import (
    Apertura,
    CierreFutures,
    Comision,
    CompraSpot,
    Event,
    Fee,
    Funding,
    Liberacion,
    Liquidacion,
    MargenFutures,
    Reserva,
    VentaSpot,
)
from kbot.ledger.measures import check_equity, pnl_diario, res, views

T0 = datetime(2026, 12, 1, tzinfo=UTC)
CAPITAL = D("10000")


def day(n: int, minute: int = 0) -> datetime:
    return T0 + timedelta(days=n, minutes=minute)


def fee(amount: str, currency: str = "USDT", rate: str = "0.0006") -> Fee:
    return Fee(D(amount), currency, D(rate), "modelo", T0)


class Run:
    def __init__(self) -> None:
        self.book = Book()
        self.entries: list = []
        self.n = 0
        self.post(Apertura(T0, "apertura", CAPITAL))

    def post(self, event: Event):
        entries, self.book = aplicar(self.book, event)
        self.entries.extend(entries)
        return entries

    def key(self) -> str:
        self.n += 1
        return f"k{self.n}"

    def bal(self, account: acc.Account) -> D:
        return self.book.balance(account)


def test_rc3_liquidation_loses_the_margin_and_its_fee() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o1", "p", D("300.36")))
    r.post(MargenFutures(day(0), r.key(), "o1", "p", "XBTUSDTM", 1, D("0.001"), 10, D("60000"), D("300"), False))
    r.post(Comision(day(0), r.key(), "p", fee("0.36"), "o1", True))
    r.post(Liquidacion(day(1), r.key(), "p"))
    assert res(r.book) == D("-300.36")
    assert r.book.res["p"] == D("-300.36")
    assert acc.margin("p") in r.book.closed


def test_rc4_the_twelve_steps_of_a_futures_cycle() -> None:
    r = Run()
    m = D("0.001")
    r.post(Reserva(day(0), r.key(), "o1", "p", D("302")))
    r.post(MargenFutures(day(0), r.key(), "o1", "p", "XBTUSDTM", 1, m, 5, D("60000"), D("150"), False))
    r.post(Comision(day(0), r.key(), "p", fee("0.18"), "o1", False))
    r.post(MargenFutures(day(0), r.key(), "o1", "p", "XBTUSDTM", 1, m, 5, D("60200"), D("150.5"), False))
    r.post(Comision(day(0), r.key(), "p", fee("0.1806"), "o1", False))
    assert r.bal(acc.reserved("o1")) == D("1.1394")
    r.post(Liberacion(day(0), r.key(), "o1", "p", D("1.1394"), True))
    r.post(Funding(day(0), r.key(), "p", D("0.06015")))
    assert r.bal(acc.margin("p")) == D("300.43985")
    r.post(Reserva(day(0), r.key(), "o2", "p", D("302.2")))
    r.post(MargenFutures(day(0), r.key(), "o2", "p", "XBTUSDTM", 1, m, 10, D("60300"), D("301.5"), False))
    r.post(Comision(day(0), r.key(), "p", fee("0.3618"), "o2", False))
    assert r.book.futures["p"].notional == D("1204")
    r.post(Liberacion(day(0), r.key(), "o2", "p", D("0.3382"), True))
    r.post(Funding(day(0), r.key(), "p", D("-0.0604")))
    assert r.bal(acc.margin("p")) == D("602.00025")
    r.post(CierreFutures(day(0), r.key(), "p", 5, D("60500")))
    r.post(Comision(day(0), r.key(), "p", fee("0.1815"), None, False))
    assert r.bal(acc.margin("p")) == D("451.5001875")
    assert r.book.futures["p"].notional == D("903")
    r.post(CierreFutures(day(0), r.key(), "p", 5, D("60000")))
    r.post(Comision(day(0), r.key(), "p", fee("0.18"), None, False))
    assert r.bal(acc.margin("p")) == D("301.000125")
    assert r.book.futures["p"].notional == D("602")
    r.post(CierreFutures(day(0), r.key(), "p", 10, D("60400")))
    r.post(Comision(day(0), r.key(), "p", fee("0.3624"), None, False))
    assert res(r.book) == D("1.05395")
    assert r.bal(acc.CASH_FREE) - CAPITAL == D("1.05395")
    assert acc.margin("p") in r.book.closed and "p" not in r.book.futures


def test_rc5_a_cancelled_rest_frees_exactly_what_is_left() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("151")))
    r.post(MargenFutures(day(0), r.key(), "o", "p", "XBTUSDTM", 1, D("0.001"), 2, D("60000"), D("60"), False))
    r.post(Comision(day(0), r.key(), "p", fee("0.072"), "o", False))
    assert r.bal(acc.reserved("o")) == D("90.928")
    r.post(Liberacion(day(0), r.key(), "o", "p", D("90.928"), True))
    assert acc.reserved("o") in r.book.closed


def test_rc6_rc7_spot_with_the_fee_in_the_base_asset() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("6000")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("0.1"), D("60000"), fee("0.0001", "BTC", "0.001"), True))
    assert r.bal(acc.spot_cost("BTC", "p")) == D("5994")
    assert r.bal(acc.FEES) == D("6")
    assert r.bal(acc.spot_qty("BTC", "p")) == D("0.0999")
    # RC7 uses a mean price of 60,000: a position bought without a fee.
    r.post(Reserva(day(0), r.key(), "o2", "q", D("3600")))
    r.post(CompraSpot(day(0), r.key(), "o2", "q", "BTC", D("0.06"), D("60000"), None, True))
    before = res(r.book)
    r.post(
        VentaSpot(day(0), r.key(), "q", "BTC", D("0.05"), D("63000"), fee("0.00005", "BTC", "0.001"), D("0.00001"), D("62990"))
    )
    assert res(r.book) - before == D("147")
    assert r.book.res["q"] == D("147")
    sale = r.entries[-1]
    realized = next(p.amount for p in sale.postings if p.account == acc.REALIZED_PNL)
    fees = next(p.amount for p in sale.postings if p.account == acc.FEES)
    assert (realized, fees) == (D("-150.15"), D("3.15"))


def test_rc8_the_quantities_of_a_total_sale() -> None:
    q, f_b, rounding = cantidades_venta_total(D("0.1"), D("0.001"), D("0.00000001"))
    assert (q, f_b) == (D("0.09990009"), D("0.00009991"))
    assert D("0.1") - q - f_b == 0
    assert [e.reason for e in rounding] == ["venta_total_cantidad", "venta_total_comision"]


@pytest.mark.parametrize(
    ("cash_free_left", "deficit"),
    [(D("9700"), D("0")), (D("10"), D("10")), (D("0"), D("20"))],
    ids=["a", "b", "c"],
)
def test_rc9_a_loss_beyond_the_margin_keeps_the_equity(cash_free_left: D, deficit: D) -> None:
    """Closing A (margin 300, U = -320) at the mark: E = 9,680 before and after each entry."""
    r = Run()
    m = D("0.001")
    # A: long 10 at 60,000 with margin 300; at the mark 28,000 U = -320.
    r.post(Reserva(day(0), r.key(), "oa", "a", D("300")))
    r.post(MargenFutures(day(0), r.key(), "oa", "a", "AUSDTM", 1, m, 10, D("60000"), D("300"), True))
    b_margin = D("9700") - cash_free_left
    if b_margin:
        r.post(Reserva(day(0), r.key(), "ob", "b", b_margin))
        r.post(MargenFutures(day(0), r.key(), "ob", "b", "BUSDTM", 1, m, 1, D("1000"), b_margin, True))
    marks = {"AUSDTM": D("28000"), "BUSDTM": D("1000")}
    assert check_equity(r.book, CAPITAL, {}, marks) == D("9680")
    entries = r.post(CierreFutures(day(0), r.key(), "a", 10, D("28000")))
    assert [e.template for e in entries] == [Template.CIERRE_CON_DEFICIT]
    assert entries[0].deficit == deficit
    assert check_equity(r.book, CAPITAL, {}, marks) == D("9680")
    assert views(r.book).deficit == deficit


def test_rc16_dust_and_the_next_day_of_the_residual_portfolio() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("600.6")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("0.01001"), D("60000"), None, True))
    entries = r.post(VentaSpot(day(0), r.key(), "p", "BTC", D("0.01"), D("60000"), None, D("0.0001"), D("63000")))
    assert [e.template for e in entries] == [Template.VENTA_SPOT, Template.TRASPASO_POLVO]
    dust_entry = entries[1]
    amounts = {p.account.key: p.amount for p in dust_entry.postings}
    assert amounts["dust_cost:BTC"] == D("0.63")
    assert amounts["spot_cost:BTC:p"] == D("-0.6")
    assert amounts["realized_pnl"] == D("-0.03")
    assert r.book.res["p"] == D("0.03")
    # The next day, bid 62,000: V_res goes from 0 to 0.62 - 0.63.
    first, second = T0.date(), (T0 + timedelta(days=1)).date()
    pnl = pnl_diario(r.book, [first, second], {first: {"residual": D("0")}, second: {"residual": D("-0.01")}})
    assert pnl[("residual", second)] == D("-0.01")


def test_the_two_forms_of_the_equity_with_dust() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("600.6")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("0.01001"), D("60000"), None, True))
    r.post(VentaSpot(day(0), r.key(), "p", "BTC", D("0.01"), D("60000"), None, D("0.0001"), D("63000")))
    assert check_equity(r.book, CAPITAL, {"BTC": D("62000")}, {}) == CAPITAL + D("0.03") + D("0.62") - D("0.63")


def test_an_event_that_breaks_a_rule_leaves_the_book_as_it_was() -> None:
    r = Run()
    before = r.book
    with pytest.raises(LedgerError):
        r.post(Reserva(day(0), r.key(), "o", "p", D("10000.01")))  # cash_free would be negative
    assert r.book is before
    with pytest.raises(LedgerError):
        r.post(Apertura(day(0), r.key(), CAPITAL))
