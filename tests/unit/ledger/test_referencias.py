"""The reference cases of 02 §15 and the examples of the design review, exactly (F5-A1, F5-A2).

Every assertion names its rule for ``tools/mutantes_ledger.py``: L10 the reference values,
L11 an event that breaks a rule changes nothing, L12 no silent rounding, L13 the traced
quantizations, L14 the context of each entry, L15 the reconciliation, L16 the daily identity.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN
from decimal import Decimal as D
from fractions import Fraction as F
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from kbot.ledger import accounts as acc
from kbot.ledger.book import Book, LedgerError, aplicar, cantidades_venta_total
from kbot.ledger.entries import EntryError, EventRecord, Template, check_entry, of
from kbot.ledger.events import (
    Apertura,
    CierreFutures,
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
from kbot.ledger.measures import (
    MeasureError,
    equity,
    identidad_diaria,
    pnl_diario,
    res,
    views,
)
from kbot.ledger.reconcile import reconciliar, stored
from kbot.risk.snapshot import Positive

T0 = datetime(2026, 12, 1, tzinfo=UTC)
CAPITAL = D("10000")
M = D("0.001")


def day(n: int, minute: int = 0) -> datetime:
    return T0 + timedelta(days=n, minutes=minute)


def fee(amount: str, currency: str = "USDT", rate: str = "0.0006") -> Fee:
    return Fee(D(amount), currency, D(rate), "modelo", T0)


def half_even(value: F) -> D:
    """The oracle's own quantization: the exact fraction to scale 18, ROUND_HALF_EVEN."""
    scaled = value * 10**18
    floor = scaled.numerator // scaled.denominator
    rest = scaled - floor
    if rest > F(1, 2) or (rest == F(1, 2) and floor % 2 == 1):
        floor += 1
    return D(floor).scaleb(-18)


def exact(value: F) -> str:
    """The oracle's exact decimal text of a product of decimals (a power of ten below)."""
    places = 0
    while (value * 10**places).denominator != 1:
        places += 1
    digits = str(abs(value.numerator * 10**places // value.denominator)).rjust(places + 1, "0")
    sign = "-" if value < 0 else ""
    whole, frac = digits[: len(digits) - places], digits[len(digits) - places :].rstrip("0")
    return f"{sign}{whole}.{frac}" if frac else f"{sign}{whole}"


def holds(rule: str, *args, **kwargs) -> None:
    """The telescoping identity, as a failure of its rule (never a bare MeasureError)."""
    try:
        identidad_diaria(*args, **kwargs)
    except MeasureError as error:
        raise AssertionError(f"{rule} | {error}") from None


class Run:
    def __init__(self) -> None:
        self.book = Book()
        self.records: list[EventRecord] = []
        self.n = 0
        self.post(Apertura(T0, "apertura", CAPITAL))

    def _apply(self, event: Event):
        self.n += 1
        record, self.book = aplicar(self.book, dataclasses.replace(event, event_id=f"e{self.n}"))
        self.records.append(record)
        return record.entries

    def post(self, event: Event):
        """A valid event: if the library refuses it, the reference fails by L10, never as a
        bare error of the library."""
        try:
            return self._apply(event)
        except (LedgerError, EntryError) as error:
            raise AssertionError(f"L10 | a valid event was refused: {error}") from None

    def refuses(self, event: Event, rule: str = "L11") -> None:
        """An event that breaks a rule: refused, and the book as it was."""
        before = self.book
        try:
            self._apply(event)
        except (LedgerError, EntryError):
            pass
        else:
            raise AssertionError(f"{rule} | {type(event).__name__} was booked")
        assert self.book is before, f"{rule} | the book changed"

    def key(self) -> str:
        return f"k{self.n + 1}"

    def bal(self, account: acc.Account) -> D:
        return self.book.balance(account)


def market_equity(book: Book, bids: dict, marks: dict) -> D:
    """L10: both forms of the market equity, equal (an error of either fails by the rule)."""
    value = equity(book, CAPITAL, bids, marks)
    assert value.by_result == value.direct, f"L10 | forms {value.by_result} and {value.direct}"
    return value.direct


def long_futures(r: Run, position: str, margin: str, *, contracts: int = 10) -> None:
    r.post(Reserva(day(0), r.key(), f"o{position}", position, D(margin)))
    r.post(
        MargenFutures(
            day(0),
            r.key(),
            f"o{position}",
            position,
            "XBTUSDTM",
            1,
            M,
            contracts,
            D("60000"),
            D(margin),
            True,
        )
    )


def test_rc3_liquidation_loses_the_margin_and_its_fee() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o1", "p", D("300.36")))
    group = r.post(
        MargenFutures(
            day(0),
            r.key(),
            "o1",
            "p",
            "XBTUSDTM",
            1,
            M,
            10,
            D("60000"),
            D("300"),
            True,
            fee("0.36"),
        )
    )
    assert [e.template for e in group] == [Template.MARGEN_FUTURES, Template.COMISION], (
        "L10 | the fee of the entry goes with its execution"
    )
    assert acc.reserved("o1") in group[1].closes, "L10 | the fee closes the reservation"
    r.post(Liquidacion(day(1), r.key(), "p"))
    assert res(r.book) == D("-300.36"), "L10 | res(r.book) == D('-300.36')"
    assert r.book.res.get("p") == D("-300.36"), "L10 | r.book.res['p'] == D('-300.36')"
    assert acc.margin("p") in r.book.closed, "L10 | acc.margin('p') in r.book.closed"


def test_rc4_the_twelve_steps_of_a_futures_cycle() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o1", "p", D("302")))
    r.post(
        MargenFutures(
            day(0),
            r.key(),
            "o1",
            "p",
            "XBTUSDTM",
            1,
            M,
            5,
            D("60000"),
            D("150"),
            False,
            fee("0.18"),
        )
    )
    r.post(
        MargenFutures(
            day(0),
            r.key(),
            "o1",
            "p",
            "XBTUSDTM",
            1,
            M,
            5,
            D("60200"),
            D("150.5"),
            False,
            fee("0.1806"),
        )
    )
    assert r.bal(acc.reserved("o1")) == D("1.1394"), "L10 | reserved o1"
    r.post(Liberacion(day(0), r.key(), "o1", "p", D("1.1394"), True))
    r.post(Funding(day(0), r.key(), "p", D("0.06015")))
    assert r.bal(acc.margin("p")) == D("300.43985"), "L10 | margin after funding"
    r.post(Reserva(day(0), r.key(), "o2", "p", D("302.2")))
    r.post(
        MargenFutures(
            day(0),
            r.key(),
            "o2",
            "p",
            "XBTUSDTM",
            1,
            M,
            10,
            D("60300"),
            D("301.5"),
            False,
            fee("0.3618"),
        )
    )
    assert r.book.futures["p"].notional == D("1204"), "L10 | notional 1204"
    r.post(Liberacion(day(0), r.key(), "o2", "p", D("0.3382"), True))
    r.post(Funding(day(0), r.key(), "p", D("-0.0604")))
    assert r.bal(acc.margin("p")) == D("602.00025"), "L10 | margin 602.00025"
    r.post(CierreFutures(day(0), r.key(), "p", 5, D("60500"), fee("0.1815")))
    assert r.bal(acc.margin("p")) == D("451.5001875"), "L10 | margin 451.5001875"
    assert r.book.futures["p"].notional == D("903"), "L10 | notional 903"
    r.post(CierreFutures(day(0), r.key(), "p", 5, D("60000"), fee("0.18")))
    assert r.bal(acc.margin("p")) == D("301.000125"), "L10 | margin 301.000125"
    assert r.book.futures["p"].notional == D("602"), "L10 | notional 602"
    r.post(CierreFutures(day(0), r.key(), "p", 10, D("60400"), fee("0.3624")))
    assert res(r.book) == D("1.05395"), "L10 | res(r.book) == D('1.05395')"
    assert r.bal(acc.CASH_FREE) - CAPITAL == D("1.05395"), "L10 | cash_free"
    assert acc.margin("p") in r.book.closed and "p" not in r.book.futures, "L10 | closed"


def test_a_short_futures_position_gains_when_the_price_falls() -> None:
    """L10: short 10 at 60,000, closed at 59,000: pi = +10 and the margin back."""
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "s", D("300")))
    r.post(
        MargenFutures(day(0), r.key(), "o", "s", "XBTUSDTM", -1, M, 10, D("60000"), D("300"), True)
    )
    assert market_equity(r.book, {}, {"XBTUSDTM": D("59500")}) == CAPITAL + D("5"), "L10 | U short"
    r.post(CierreFutures(day(0), r.key(), "s", 10, D("59000")))
    assert res(r.book) == D("10"), f"L10 | Res {res(r.book)}"
    assert r.bal(acc.CASH_FREE) == CAPITAL + D("10"), "L10 | cash_free"


def test_rc5_a_cancelled_rest_frees_exactly_what_is_left() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("151")))
    r.post(
        MargenFutures(
            day(0),
            r.key(),
            "o",
            "p",
            "XBTUSDTM",
            1,
            M,
            2,
            D("60000"),
            D("60"),
            False,
            fee("0.072"),
        )
    )
    assert r.bal(acc.reserved("o")) == D("90.928"), "L10 | r.bal(acc.reserved('o')) == D('90.928')"
    r.post(Liberacion(day(0), r.key(), "o", "p", D("90.928"), True))
    assert acc.reserved("o") in r.book.closed, "L10 | acc.reserved('o') in r.book.closed"


def test_rc6_rc7_spot_with_the_fee_in_the_base_asset() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("6000")))
    r.post(
        CompraSpot(
            day(0),
            r.key(),
            "o",
            "p",
            "BTC",
            D("0.1"),
            D("60000"),
            fee("0.0001", "BTC", "0.001"),
            True,
        )
    )
    assert r.bal(acc.spot_cost("BTC", "p")) == D("5994"), "L10 | spot_cost 5994"
    assert r.bal(acc.FEES) == D("6"), "L10 | r.bal(acc.FEES) == D('6')"
    assert r.bal(acc.spot_qty("BTC", "p")) == D("0.0999"), "L10 | spot_qty 0.0999"
    # RC7 uses a mean price of 60,000: a position bought without a fee.
    r.post(Reserva(day(0), r.key(), "o2", "q", D("3600")))
    r.post(CompraSpot(day(0), r.key(), "o2", "q", "BTC", D("0.06"), D("60000"), None, True))
    before = res(r.book)
    sale = r.post(
        VentaSpot(
            day(0),
            r.key(),
            "q",
            "BTC",
            D("0.05"),
            D("63000"),
            fee("0.00005", "BTC", "0.001"),
            D("0.00001"),
            D("62990"),
        )
    )[0]
    assert res(r.book) - before == D("147"), "L10 | res(r.book) - before == D('147')"
    assert r.book.res.get("q") == D("147"), "L10 | r.book.res['q'] == D('147')"
    realized = next(p.amount for p in sale.postings if p.account == acc.REALIZED_PNL)
    fees = next(p.amount for p in sale.postings if p.account == acc.FEES)
    assert (realized, fees) == (D("-150.15"), D("3.15")), "L10 | realized and fees of RC7"


def test_rc8_the_quantities_of_a_total_sale() -> None:
    q, f_b, rounding = cantidades_venta_total(D("0.1"), D("0.001"), D("0.00000001"))
    assert (q, f_b) == (D("0.09990009"), D("0.00009991")), "L10 | q and f_b of RC8"
    assert D("0.1") - q - f_b == 0, "L10 | D('0.1') - q - f_b == 0"
    assert [e.reason for e in rounding] == ["venta_total_cantidad", "venta_total_comision"], (
        "L13 | the two roundings of RC8"
    )
    assert rounding[0].exact == "100/1001", "L13 | the exact quotient of RC8"


@pytest.mark.parametrize(
    ("cash_free_left", "deficit"),
    [(D("9700"), D("0")), (D("10"), D("10")), (D("0"), D("20"))],
    ids=["a", "b", "c"],
)
def test_rc9_a_loss_beyond_the_margin_keeps_the_equity(cash_free_left: D, deficit: D) -> None:
    """Closing A (margin 300, U = -320) at the mark: E = 9,680 before and after each entry."""
    r = Run()
    r.post(Reserva(day(0), r.key(), "oa", "a", D("300")))
    r.post(
        MargenFutures(day(0), r.key(), "oa", "a", "AUSDTM", 1, M, 10, D("60000"), D("300"), True)
    )
    b_margin = D("9700") - cash_free_left
    if b_margin:
        r.post(Reserva(day(0), r.key(), "ob", "b", b_margin))
        r.post(
            MargenFutures(day(0), r.key(), "ob", "b", "BUSDTM", 1, M, 1, D("1000"), b_margin, True)
        )
    marks = {"AUSDTM": D("28000"), "BUSDTM": D("1000")}
    assert market_equity(r.book, {}, marks) == D("9680"), "L10 | E before the close"
    entries = r.post(CierreFutures(day(0), r.key(), "a", 10, D("28000")))
    assert [e.template for e in entries] == [Template.CIERRE_CON_DEFICIT], "L10 | D32 template"
    assert entries[0].deficit == deficit, "L10 | entries[0].deficit == deficit"
    assert entries[0].incident, "L10 | a close with deficit is an incident, also with 0"
    assert market_equity(r.book, {}, marks) == D("9680"), "L10 | E after the close"
    assert views(r.book).deficit == deficit, "L10 | views(r.book).deficit == deficit"


def test_rc16_dust_and_the_next_day_of_the_residual_portfolio() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("600.6")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("0.01001"), D("60000"), None, True))
    entries = r.post(
        VentaSpot(day(0), r.key(), "p", "BTC", D("0.01"), D("60000"), None, D("0.0001"), D("63000"))
    )
    assert [e.template for e in entries] == [Template.VENTA_SPOT, Template.TRASPASO_POLVO], (
        "L10 | the residue goes to the residual portfolio in the same event"
    )
    amounts = {p.account.key: p.amount for p in entries[1].postings}
    assert amounts["dust_cost:BTC"] == D("0.63"), "L10 | amounts['dust_cost:BTC'] == D('0.63')"
    assert amounts["spot_cost:BTC:p"] == D("-0.6"), "L10 | amounts['spot_cost:BTC:p'] == D('-0.6')"
    assert amounts["realized_pnl"] == D("-0.03"), "L10 | amounts['realized_pnl'] == D('-0.03')"
    assert r.book.res.get("p") == D("0.03"), "L10 | r.book.res['p'] == D('0.03')"
    first, second = T0.date(), (T0 + timedelta(days=1)).date()
    pnl = pnl_diario(
        r.book, [first, second], {first: {"residual": D("0")}, second: {"residual": D("-0.01")}}
    )
    assert pnl[("residual", second)] == D("-0.01"), "L10 | pnl[('residual', second)] == D('-0.01')"


def test_the_two_forms_of_the_equity_with_dust() -> None:
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("600.6")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("0.01001"), D("60000"), None, True))
    r.post(
        VentaSpot(day(0), r.key(), "p", "BTC", D("0.01"), D("60000"), None, D("0.0001"), D("63000"))
    )
    expected = CAPITAL + D("0.03") + D("0.62") - D("0.63")
    assert market_equity(r.book, {"BTC": D("62000")}, {}) == expected, "L10 | equity with dust"


# The examples of the design review (F5E1-01 to F5E1-03, F5E1-05, F5E1-08) ----------------


def test_a_buy_with_its_fee_in_base_balances_with_its_quantizations() -> None:
    """F5E1-01: I = Q(qP) and v = Q(f_b P) quantized, the cost I - v exact: it balances."""
    q, f_b, price = D("0.12345678"), D("0.00012346"), D("123.456789012345006")
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("16")))
    entry = r.post(
        CompraSpot(day(0), r.key(), "o", "p", "BTC", q, price, fee(str(f_b), "BTC"), False)
    )[0]
    i, v = half_even(F(q) * F(price)), half_even(F(f_b) * F(price))
    assert r.bal(acc.spot_cost("BTC", "p")) == i - v, "L13 | the cost is I - v, exact"
    assert r.bal(acc.FEES) == v and D("16") - r.bal(acc.reserved("o")) == i, "L13 | I and v"
    assert [(x.reason, x.exact, x.result) for x in entry.rounding] == [
        ("importe_ejecucion", exact(F(q) * F(price)), i),
        ("valor_comision_base", exact(F(f_b) * F(price)), v),
    ], "L13 | the trace of both primitives"


def test_dust_of_one_nano_at_a_bid_of_eighteen_decimals() -> None:
    """F5E1-01: w = Q(r * bid) with r = 1e-9; the traspaso balances with the exact rest."""
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("2")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("1.000000001"), D("1"), None, False))
    bid = D("0.123456789012345678")
    group = r.post(VentaSpot(day(0), r.key(), "p", "BTC", D("1"), D("1"), None, D("0.0001"), bid))
    dust = group[-1]
    assert dust.template is Template.TRASPASO_POLVO, "L10 | the nano residue is dust"
    w = half_even(F(D("0.000000001")) * F(bid))
    amounts = {p.account.key: p.amount for p in dust.postings}
    assert amounts["dust_cost:BTC"] == w == D("0.000000000123456789"), "L13 | w"
    assert amounts["realized_pnl"] == -(w - D("0.000000001")), "L13 | realized w - c_r"
    assert [x.exact for x in dust.rounding] == ["0.000000000123456789012345678"], "L13 | trace"


@pytest.mark.parametrize(
    ("price", "templates", "deficit"),
    [
        ("30100", [Template.CIERRE_FUTURES, Template.COMISION], D("0")),
        ("30000", [Template.CIERRE_FUTURES, Template.COMISION], D("0.36")),
        ("29900", [Template.CIERRE_CON_DEFICIT, Template.COMISION], D("1.36")),
    ],
    ids=["above", "equal", "below"],
)
def test_an_exit_fee_without_cash_goes_to_the_deficit(price: str, templates, deficit: D) -> None:
    """F5E1-02: cash_free 0, margin 300, pi around -300 and a fee of 0.36."""
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("300.36")))
    r.post(
        MargenFutures(
            day(0),
            r.key(),
            "o",
            "p",
            "XBTUSDTM",
            1,
            M,
            10,
            D("60000"),
            D("300"),
            True,
            fee("0.36"),
        )
    )
    r.post(Reserva(day(0), r.key(), "rest", "x", r.bal(acc.CASH_FREE)))
    assert r.bal(acc.CASH_FREE) == 0, "L10 | no cash left"
    group = r.post(CierreFutures(day(0), r.key(), "p", 10, D(price), fee("0.36")))
    assert [e.template for e in group] == templates, "L10 | the close and its fee, one event"
    assert views(r.book).deficit == deficit, f"L10 | deficit {views(r.book).deficit}"
    assert r.bal(acc.CASH_FREE) >= 0, "L10 | cash_free never negative"
    assert group[1].incident == (group[1].deficit > 0), "L10 | a fee that creates deficit"
    assert res(r.book) == D("-0.72") + (D(price) - 60000) * 10 * M, "L10 | Res with both fees"


@pytest.mark.parametrize(
    ("funding", "cash_left", "loss", "deficit"),
    [
        ("30", None, D("70"), D("0")),
        ("100", None, D("0"), D("0")),
        ("110", None, D("0"), D("0")),
        ("110", D("5"), D("0"), D("5")),
        ("110", D("0"), D("0"), D("10")),
    ],
    ids=["positive", "zero", "negative", "negative-short", "negative-no-cash"],
)
def test_a_liquidation_pays_a_negative_margin(funding: str, cash_left, loss: D, deficit: D) -> None:
    """F5E1-03: margin 100 with funding paid; a negative rest is paid, never a gain."""
    r = Run()
    long_futures(r, "p", "100", contracts=1)
    r.post(Funding(day(0), r.key(), "p", D(funding)))
    if cash_left is not None:
        r.post(Reserva(day(0), r.key(), "rest", "x", r.bal(acc.CASH_FREE) - cash_left))
    marks = {"XBTUSDTM": D("60000")}
    before, res_before = market_equity(r.book, {}, marks), res(r.book)
    group = r.post(Liquidacion(day(1), r.key(), "p"))
    after = market_equity(r.book, {}, {})
    assert res(r.book) == res_before - loss, "L10 | only a positive rest is a loss"
    assert views(r.book).deficit == deficit, "L10 | the debt not paid is deficit"
    assert after == before - loss, "L10 | the equity moves only by the loss"
    negative = D(funding) > 100
    assert group[0].incident == negative, "L10 | a negative margin is an incident, also paid"
    assert acc.margin("p") in r.book.closed, "L10 | the margin is closed"


def test_the_example_of_the_review_keeps_the_equity_at_9890() -> None:
    r = Run()
    long_futures(r, "p", "100", contracts=1)
    r.post(Funding(day(0), r.key(), "p", D("110")))
    assert market_equity(r.book, {}, {"XBTUSDTM": D("60000")}) == D("9890"), "L10 | 9890"
    r.post(Liquidacion(day(1), r.key(), "p"))
    assert r.bal(acc.CASH_FREE) == D("9890") and r.bal(acc.margin("p")) == 0, "L10 | paid"
    assert market_equity(r.book, {}, {}) == D("9890"), "L10 | 9890 after"


@pytest.mark.parametrize(
    ("q", "paid"),
    [
        ("1.000000000000000001", "0.5"),
        ("1.000000000000000003", "0.500000000000000002"),
        ("0.999999999999999999", "0.5"),
    ],
    ids=["tie-down", "tie-up", "below"],
)
def test_round_half_even_on_a_positive_tie(q: str, paid: str) -> None:
    """F5E1-08: q * 0.5 ends in 5 at the 19th decimal: to the even neighbour."""
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("1")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D(q), D("0.5"), None, False))
    assert D("1") - r.bal(acc.reserved("o")) == D(paid), "L13 | ROUND_HALF_EVEN"
    assert D(paid) == half_even(F(D(q)) / 2), "L13 | the oracle agrees"


def test_round_half_even_on_a_negative_tie() -> None:
    """F5E1-08: the margin -3e-18 freed by half is -1.5e-18: to -2e-18, the even one."""
    r = Run()
    long_futures(r, "p", "1", contracts=2)
    r.post(Funding(day(0), r.key(), "p", D("1.000000000000000003")))
    assert r.bal(acc.margin("p")) == D("-0.000000000000000003"), "L10 | negative margin"
    group = r.post(CierreFutures(day(0), r.key(), "p", 1, D("60000")))
    freed = next(x for x in group[0].rounding if x.reason == "margen_liberado")
    assert (freed.exact, freed.result) == ("-3/2000000000000000000", D("-2E-18")), "L13 | tie"
    assert r.bal(acc.margin("p")) == D("-0.000000000000000001"), "L13 | the rest"
    assert half_even(F(-3, 2 * 10**18)) == D("-2E-18"), "L13 | the oracle agrees"


def test_rc1_open_keeps_the_telescoping_identity() -> None:
    """F5E1-05: RC1 day by day, also while the position is open."""
    r = Run()
    days = [(T0 + timedelta(days=n)).date() for n in range(4)]
    r.post(Reserva(day(0), r.key(), "o", "p", D("3003")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "ETH", D("1"), D("3000"), fee("3"), True))
    v = {
        days[0]: {"p": D("45.95")},
        days[1]: {"p": D("-33.97")},
        days[2]: {"p": D("21.576")},
        days[3]: {"p": D("0")},
    }
    holds("L16", r.book, "p", days[:2], v)
    pnl = pnl_diario(r.book, days[:2], v)
    assert (pnl[("p", days[0])], pnl[("p", days[1])]) == (D("42.95"), D("-79.92")), (
        "L16 | RC1 open: the first two days"
    )
    r.post(
        VentaSpot(
            day(2), r.key(), "p", "ETH", D("0.4"), D("3020"), fee("1.208"), D("0.0001"), D("3019")
        )
    )
    r.post(
        VentaSpot(
            day(3), r.key(), "p", "ETH", D("0.6"), D("3060"), fee("1.836"), D("0.0001"), D("3059")
        )
    )
    pnl = pnl_diario(r.book, days, v)
    assert [pnl[("p", d)] for d in days] == [D("42.95"), D("-79.92"), D("62.338"), D("12.588")], (
        "L16 | RC1 day by day"
    )
    assert sum((pnl[("p", d)] for d in days), D(0)) == r.book.res["p"] == D("37.956"), (
        "L16 | a whole life adds up to Res_p"
    )
    holds("L16", r.book, "p", days[1:3], v, initial=D("45.95"))


@pytest.mark.parametrize(
    ("sold", "min_base", "dust"),
    [
        ("0.999999999999999999", "0.000000000000000001", False),
        ("0.999999999999999999", "0.000000000000000002", True),
        ("0.999999999999999998", "0.000000000000000001", False),
    ],
    ids=["equal-to-the-minimum", "below-the-minimum", "neighbour"],
)
def test_a_partial_cost_never_takes_the_whole_cost(sold: str, min_base: str, dust: bool) -> None:
    """F5E1-10: quantity 1, cost 0.123456789012345678; the cut leaves the least cost."""
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("1")))
    r.post(
        CompraSpot(day(0), r.key(), "o", "p", "BTC", D("1"), D("0.123456789012345678"), None, False)
    )
    try:
        group = r.post(
            VentaSpot(day(0), r.key(), "p", "BTC", D(sold), D("1"), None, D(min_base), D("1"))
        )
    except LedgerError as error:
        raise AssertionError(f"L10 | the partial sale was refused: {error}") from None
    qty, cost = r.bal(acc.spot_qty("BTC", "p")), r.bal(acc.spot_cost("BTC", "p"))
    exact_c = half_even(F(D("0.123456789012345678")) * F(D(sold)))
    if exact_c == D("0.123456789012345678"):
        assert [x.reason for x in group[0].rounding][-1] == "coste_baja_tope", "L13 | the cap"
    if dust:
        assert group[-1].template is Template.TRASPASO_POLVO, "L10 | the residue is dust"
        assert qty == 0 and cost == 0, "L10 | the position is empty"
    else:
        assert qty > 0 and cost > 0, f"L10 | quantity {qty} with cost {cost}"
        assert qty + D(sold) == 1, "L10 | no quantity is lost"


def test_a_partial_close_keeps_a_positive_notional() -> None:
    """F5E1-13: N = 3, m = 1e-18, price 0.2: the notional is 1e-18; closing 2 keeps 1e-18."""
    r = Run()
    m = D("0.000000000000000001")
    r.post(Reserva(day(0), r.key(), "o", "p", D("1")))
    r.post(MargenFutures(day(0), r.key(), "o", "p", "TINYUSDTM", 1, m, 3, D("0.2"), D("1"), True))
    assert r.book.futures["p"].notional == m, "L10 | Q(3 * 1e-18 * 0.2) = 1e-18"
    try:
        group = r.post(CierreFutures(day(0), r.key(), "p", 2, D("0.2")))
    except LedgerError as error:
        raise AssertionError(f"L10 | the partial close was refused: {error}") from None
    memory = r.book.futures["p"]
    try:
        TypeAdapter(Positive).validate_python(memory.notional)
    except ValidationError:
        raise AssertionError(f"L10 | entry_notional {memory.notional} with contracts") from None
    assert (memory.contracts, memory.notional) == (1, m), "L10 | one contract, notional 1e-18"
    assert "nocional_baja_tope" in [x.reason for x in group[0].rounding], "L13 | the cap traced"
    r.post(CierreFutures(day(0), r.key(), "p", 1, D("0.2")))
    assert "p" not in r.book.futures, "L10 | the total close takes the rest"


def test_an_opening_without_a_notional_is_refused() -> None:
    """F5E1-13: Q(1 * 1e-18 * 0.2) = 0: no execution without a notional."""
    r = Run()
    m = D("0.000000000000000001")
    r.post(Reserva(day(0), r.key(), "o", "p", D("1")))
    r.refuses(
        MargenFutures(day(0), r.key(), "o", "p", "TINYUSDTM", 1, m, 1, D("0.2"), D("1"), True),
        "L10",
    )


# Context, rules and reconciliation -----------------------------------------------------


def sale_with_dust_and_fee(r: Run):
    r.post(Reserva(day(0), r.key(), "o", "p", D("600.6")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("0.01001"), D("60000"), None, True))
    return r.post(
        VentaSpot(
            day(0),
            r.key(),
            "p",
            "BTC",
            D("0.01"),
            D("63000"),
            fee("0.6"),
            D("0.0001"),
            D("63000"),
        )
    )


def test_an_entry_out_of_its_context_is_refused() -> None:
    """F5E1-06: same amounts, kinds, signs and balance, another position or label."""
    r = Run()
    group = sale_with_dust_and_fee(r)
    assert [e.template for e in group] == [
        Template.VENTA_SPOT,
        Template.COMISION,
        Template.TRASPASO_POLVO,
    ], "L10 | the group of the sale"
    venta, comision, traspaso = group
    for entry in (venta, comision, traspaso):
        check_entry(entry)
    relabelled = tuple(
        dataclasses.replace(p, label=of("other")) if p.account == acc.REALIZED_PNL else p
        for p in venta.postings
    )
    moved = dataclasses.replace(venta.context, position="other")
    origin = dataclasses.replace(traspaso, origin_positions=("other",))
    for broken in (
        dataclasses.replace(venta, postings=relabelled),
        dataclasses.replace(venta, context=moved),
        dataclasses.replace(traspaso, context=dataclasses.replace(traspaso.context, asset="ETH")),
        origin,
    ):
        try:
            check_entry(broken)
        except EntryError:
            pass
        else:
            raise AssertionError(f"L14 | {broken.template} out of its context was accepted")


def test_an_event_that_breaks_a_rule_leaves_the_book_as_it_was() -> None:
    r = Run()
    r.refuses(Reserva(day(0), r.key(), "o", "p", D("10000.01")))  # cash_free would be negative
    r.refuses(Apertura(day(0), r.key(), CAPITAL))
    r.post(Reserva(day(0), r.key(), "o", "p", D("10")))
    # the buy books, its fee overdraws the reservation: nothing of the event stays
    r.refuses(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("1"), D("9.99"), fee("0.02"), False))


def test_a_closed_account_takes_no_posting() -> None:
    """L11: a reservation that ended is closed; a new posting to it is refused."""
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("100")))
    r.post(Liberacion(day(0), r.key(), "o", "p", D("100"), True))
    r.refuses(Reserva(day(0), r.key(), "o", "p", D("50")))


def test_no_silent_rounding_in_the_balances() -> None:
    """L12: a balance with more than 28 significant digits stays exact (precision 80)."""
    book = Book()
    _, book = aplicar(book, Apertura(T0, "a", D("123456789012.5"), event_id="e1"))
    _, book = aplicar(book, Reserva(T0, "r", "o", "p", D("0.000000000000000001"), event_id="e2"))
    assert book.balance(acc.CASH_FREE) == D("123456789012.499999999999999999"), (
        "L12 | cash_free rounded"
    )


def test_an_event_without_its_identity_is_refused() -> None:
    try:
        aplicar(Book(), Apertura(T0, "a", CAPITAL))
    except LedgerError:
        return
    raise AssertionError("L11 | an event without its event_id was booked")


def test_the_reconciliation_replays_each_event_once() -> None:
    """F5E1-04: a consistent ledger with groups of three entries, then each corruption."""
    r = Run()
    sale_with_dust_and_fee(r)
    long_futures(r, "f", "100", contracts=2)
    r.post(Funding(day(0), r.key(), "f", D("150")))
    r.post(CierreFutures(day(0), r.key(), "f", 1, D("59000"), fee("0.04")))
    r.post(Liquidacion(day(1), r.key(), "f", fee("0.03")))
    saved = [stored(rec, rec.request) for rec in r.records]
    assert reconciliar(saved).consistente, f"L15 | {reconciliar(saved)}"
    sale = next(i for i, rec in enumerate(r.records) if rec.kind == "venta_spot")
    altered = [dict(s) for s in saved]
    entries = [dict(e) for e in altered[sale]["entries"]]
    postings = [dict(p) for p in entries[1]["postings"]]
    postings[0]["amount"] = "0.61"
    entries[1] = {**entries[1], "postings": postings}
    altered[sale] = {**altered[sale], "entries": entries}
    result = reconciliar(altered)
    assert (result.consistente, result.event_id, result.ordinal) == (
        False,
        r.records[sale].event_id,
        1,
    ), f"L15 | {result}"
    missing = [dict(s) for s in saved]
    missing[sale] = {**missing[sale], "entries": missing[sale]["entries"][:2]}
    assert reconciliar(missing).ordinal == 2, "L15 | a missing entry of the group"
    forged = [dict(s) for s in saved]
    forged[sale] = {**forged[sale], "request": {**forged[sale]["request"], "q": "0.02"}}
    assert reconciliar(forged).motivo == "the request does not give its hash", "L15 | hash"


def test_the_round_half_even_oracle_is_its_own() -> None:
    """The quantization of the oracle, by hand: ties to even, both signs."""
    assert half_even(F(5, 10**19)) == 0 and half_even(F(15, 10**19)) == D("2E-18"), "L13"
    assert half_even(F(-5, 10**19)) == 0 and half_even(F(-25, 10**19)) == D("-2E-18"), "L13"
    assert D("0.5000000000000000005").quantize(D("1E-18"), ROUND_HALF_EVEN) == D("0.5"), "L13"


# The corrections of the first code review (F5E1A-01 to -04 and -07) -----------------------

TINY = D("0.000000000000000001")


def tiny_position(r: Run) -> None:
    """Quantity 1 with a cost of 1e-18: every partial cost quantizes or is capped to 0."""
    r.post(Reserva(day(0), r.key(), "o", "p", D("1")))
    r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("1"), TINY, None, False))


def spot_view(r: Run) -> tuple[D, D]:
    """L10: the Spot view of the position, valid for the risk snapshot (Positive)."""
    _, qty, cost = views(r.book).spot["p"]
    try:
        TypeAdapter(Positive).validate_python(qty)
        TypeAdapter(Positive).validate_python(cost)
    except ValidationError:
        raise AssertionError(f"L10 | the view q {qty} with spot_cost {cost}") from None
    return qty, cost


@pytest.mark.parametrize("ending", ["total", "polvo"])
@pytest.mark.parametrize("base_fee", [False, True], ids=["sin-comision", "comision-en-base"])
@pytest.mark.parametrize("sold", ["0.1", "0.9"])
def test_a_partial_sale_may_take_off_no_cost(sold: str, base_fee: bool, ending: str) -> None:
    """F5E1A-01: the partial cost is 0 (quantized, or capped by F5E1-10); the sale books
    without a spot_cost posting, keeps the cost and reconciles, up to the close or dust."""
    r = Run()
    tiny_position(r)
    paid = fee("0.001", "BTC", "0.001") if base_fee else None
    try:
        group = r.post(
            VentaSpot(day(0), r.key(), "p", "BTC", D(sold), D("1"), paid, D("0.01"), D("1"))
        )
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"L10 | the partial sale was refused: {error}") from None
    kinds = [p.account.kind for p in group[0].postings]
    assert acc.Kind.SPOT_COST not in kinds, f"L10 | a cost of 0 was posted: {kinds}"
    left = 1 - D(sold) - (D("0.001") if base_fee else 0)
    assert spot_view(r) == (left, TINY), "L10 | the cost of 1e-18 stays with the quantity"
    if ending == "total":
        last = r.post(VentaSpot(day(1), r.key(), "p", "BTC", left, D("1"), None, D("0.01"), D("1")))
    else:
        last = r.post(
            VentaSpot(day(1), r.key(), "p", "BTC", left - D("0.005"), D("1"), None, left, D("1"))
        )
        assert last[-1].template is Template.TRASPASO_POLVO, "L10 | the residue is dust"
    closed = {acc.spot_cost("BTC", "p"), acc.spot_qty("BTC", "p")}
    assert closed <= r.book.closed, "L10 | the position closes with its cost"
    assert r.bal(acc.spot_cost("BTC", "p")) == 0, "L10 | the cost of 1e-18 is taken off"
    saved = [stored(rec, rec.request) for rec in r.records]
    assert reconciliar(saved).consistente, f"L15 | {reconciliar(saved)}"


def test_every_rounding_is_traced_with_its_step_and_rule() -> None:
    """F5E1A-05: the primitives at step 1e-18 with ROUND_HALF_EVEN, the caps with ROUND_FLOOR:
    a product, a quotient and the cap of a partial cost."""
    r = Run()
    tiny_position(r)
    sale = r.post(VentaSpot(day(0), r.key(), "p", "BTC", D("0.9"), D("1"), None, D("0.01"), D("1")))
    r.post(Reserva(day(0), r.key(), "o2", "p2", D("1")))
    buy = r.post(
        CompraSpot(
            day(0), r.key(), "o2", "p2", "ETH", D("0.123456789"), D("0.123456789012345678"),
            None, False,
        )
    )  # fmt: skip
    roundings = [x for group in (sale, buy) for e in group for x in e.rounding]
    reasons = {x.reason for x in roundings}
    assert {"coste_baja", "coste_baja_tope", "importe_ejecucion"} <= reasons, f"L13 | {reasons}"
    for x in roundings:
        rule = ROUND_FLOOR if x.reason.endswith("_tope") else ROUND_HALF_EVEN
        assert (x.step, x.rounding) == (TINY, rule), f"L13 | {x.reason}: {x.step} {x.rounding}"


def booked_at(precision: int) -> Book:
    from decimal import Context, localcontext

    with localcontext(Context(prec=precision)):
        try:
            _, book = aplicar(Book(), Apertura(T0, "a", CAPITAL, event_id="e1"))
            _, book = aplicar(
                book, Reserva(day(0), "r", "o", "p", D("0.123456789012345678"), event_id="e2")
            )
        except (LedgerError, EntryError) as error:
            raise AssertionError(f"L12 | aplicar at precision {precision}: {error}") from None
        return book


@pytest.mark.parametrize("precision", [3, 28, 60, 80])
def test_the_context_of_the_caller_changes_nothing(precision: int) -> None:
    """F5E1A-02: check_entry, the deficit and the views compute in the accounting context,
    and the scale of an amount is measured by its digits, never rounded."""
    from decimal import Context, localcontext

    a, b = D("1.234"), D("1.23")  # balanced only once rounded to 3 digits
    long = D("0.1234567890123456789")
    entry = Run().post(Reserva(day(0), "k", "o", "p", D("1")))[0]
    unbalanced = dataclasses.replace(
        entry,
        postings=(
            dataclasses.replace(entry.postings[0], amount=-a),
            dataclasses.replace(entry.postings[1], amount=b),
        ),
    )
    too_long = dataclasses.replace(
        entry,
        postings=(
            dataclasses.replace(entry.postings[0], amount=-long),
            dataclasses.replace(entry.postings[1], amount=long),
        ),
    )
    deficit_book = dataclasses.replace(
        Book(), opened=True, balances={acc.DEFICIT: D("-123.456789012345678")}
    )
    with localcontext(Context(prec=precision)):
        for broken in (unbalanced, too_long):
            try:
                check_entry(broken)
            except EntryError:
                pass
            else:
                raise AssertionError(f"L12 | check_entry accepted {broken.postings} at {precision}")
        check_entry(entry)
        from kbot.ledger.measures import deficit

        assert deficit(deficit_book) == D("123.456789012345678"), "L12 | the deficit rounded"
        assert views(deficit_book).deficit == D("123.456789012345678"), "L12 | the view rounded"
    assert booked_at(precision).balances == booked_at(80).balances, "L12 | aplicar rounded"


@pytest.mark.parametrize(
    ("q_ab", "trace"),
    [
        ("1.002001", [("venta_total_cantidad_tope", "1.001", D("1"))]),
        (
            "1.0021",
            [
                ("venta_total_cantidad", "1.0021/1.001", D("1.001")),
                ("venta_total_cantidad_tope", "1.001", D("1")),
            ],
        ),
    ],
    ids=["exacta-y-baja", "redondeada-y-baja"],
)
def test_a_total_sale_traces_its_way_down_to_the_quantity(q_ab: str, trace: list) -> None:
    """F5E1A-03: rate 0.001, step 0.001; the fee does not fit at the floor and q goes one
    step down. The trace explains every step from q_ab to the final q."""
    q, f_b, rounding = cantidades_venta_total(D(q_ab), D("0.001"), D("0.001"))
    assert (q, f_b) == (D("1"), D("0.001")), f"L10 | q {q} and f_b {f_b}"
    expected = [
        (reason, fraction_or_text(exact_value), result) for reason, exact_value, result in trace
    ]
    got = [(x.reason, x.exact, x.result) for x in rounding if x.reason != "venta_total_comision"]
    assert got == expected, f"L13 | the trace of the quantity {got}"
    assert all(x.step == D("0.001") for x in rounding), "L13 | the step of the trace"
    floor_rules = {x.rounding for x in rounding if x.reason != "venta_total_comision"}
    assert floor_rules == {ROUND_FLOOR}, f"L13 | the rule of the trace {floor_rules}"


def fraction_or_text(value: str) -> str:
    if "/" not in value:
        return value
    n, d = (F(D(part)) for part in value.split("/"))
    exact_value = n / d
    return f"{exact_value.numerator}/{exact_value.denominator}"


NAIVE = datetime(2026, 12, 1)


@pytest.mark.parametrize(
    "event",
    [
        CierreFutures(day(0), "k", "f", D("1.5"), D("60000")),  # type: ignore[arg-type]
        CierreFutures(day(0), "k", "f", 2**53, D("60000")),
        CierreFutures(day(0), "k", "f", True, D("60000")),
        CierreFutures(
            day(0), "k", "f", 1, D("60000"), Fee(D("0.1"), "USDT", D("0.0006"), "m", NAIVE)
        ),
        CierreFutures(day(0), "k", "f", 1, D("60000"), Fee(D("0.1"), "", D("0.0006"), "m", T0)),
        CierreFutures(day(0), "k", "f", 1, D("NaN")),
        CierreFutures(NAIVE, "k", "f", 1, D("60000")),
        CierreFutures(day(0), "k", "", 1, D("60000")),
        Funding(day(0), "k", "f", 5),  # type: ignore[arg-type]
        Liberacion(day(0), "k", "of", "f", D("1"), 1),  # type: ignore[arg-type]
    ],
    ids=[
        "contratos-decimales",
        "contratos-2-53",
        "contratos-bool",
        "comision-sin-zona",
        "moneda-vacia",
        "precio-nan",
        "hora-sin-zona",
        "posicion-vacia",
        "pago-entero",
        "final-entero",
    ],
)
def test_an_event_that_cannot_be_stored_is_refused(event: Event) -> None:
    """F5E1A-04: every field by its declared type, before the book changes: whatever is
    admitted can be canonicalized, stored and replayed by the reconciliation."""
    r = Run()
    long_futures(r, "f", "100", contracts=2)
    r.refuses(event)


def _closed_with_a_fee() -> tuple[Run, list[dict[str, Any]]]:
    r = Run()
    long_futures(r, "f", "100", contracts=2)
    r.post(CierreFutures(day(0), r.key(), "f", 1, D("59000"), fee("0.04")))
    return r, [stored(rec, rec.request) for rec in r.records]


def _with_fee_at(request: dict[str, Any], at: object) -> dict[str, Any]:
    return {**request, "fee": {**request["fee"], "at": at}}


STORED_SHAPES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "fee de texto": lambda q: {**q, "fee": "0.04"},
    "fee lista": lambda q: {**q, "fee": ["0.04"]},
    "at número": lambda q: {**q, "at": 42},
    "at objeto": lambda q: {**q, "at": {}},
    "at null": lambda q: {**q, "at": None},
    "fee.at número": lambda q: _with_fee_at(q, 42),
    "fee.at objeto": lambda q: _with_fee_at(q, {}),
    "fee.at null": lambda q: _with_fee_at(q, None),
    # a TypeError of the replay (an unhashable kind of event), not of the shape of a field
    "event lista": lambda q: {**q, "event": [q["event"]]},
}


def test_a_stored_request_as_booked_reconciles() -> None:
    """F5E1A-04: the valid cases stay valid, both instants written as booked."""
    _, saved = _closed_with_a_fee()
    assert "at" in saved[-1]["request"] and "at" in saved[-1]["request"]["fee"]
    assert reconciliar(saved).consistente, "L15 | the booked requests reconcile"


@pytest.mark.parametrize("change", sorted(STORED_SHAPES))
def test_a_stored_request_of_another_shape_is_a_discrepancy(change: str) -> None:
    """F5E1A-04: a request of another shape, with its hash recomputed, fails the replay as a
    discrepancy with its event and reason, never as an exception of the reconciliation."""
    from kbot.ledger.entries import request_sha256

    r, saved = _closed_with_a_fee()
    request = STORED_SHAPES[change](saved[-1]["request"])
    saved[-1] = {**saved[-1], "request": request, "request_sha256": request_sha256(request)}
    _no_exception_and_a_discrepancy(r, saved)


def test_a_stored_request_that_has_no_hash_is_a_discrepancy() -> None:
    """F5E1A-04: a float in a damaged request cannot be canonicalized; its hash is a
    discrepancy, not a JcsError."""
    r, saved = _closed_with_a_fee()
    saved[-1] = {**saved[-1], "request": {**saved[-1]["request"], "price": 59000.5}}
    _no_exception_and_a_discrepancy(r, saved)


def _no_exception_and_a_discrepancy(r: Run, saved: list[dict[str, Any]]) -> None:
    try:
        result = reconciliar(saved)
    except Exception as error:  # the rule is that nothing escapes
        raise AssertionError(f"L15 | the reconciliation raised {error!r}") from None
    assert (result.consistente, result.event_id) == (False, r.records[-1].event_id), (
        f"L15 | {result}"
    )
    assert result.motivo, f"L15 | a discrepancy without its reason: {result}"


def test_the_ledger_never_publishes_its_roundings(monkeypatch: pytest.MonkeyPatch) -> None:
    """F5E1A-07: the pure library collects its roundings in the trace; a log that fails (or
    a blocked clock behind it) cannot interrupt aplicar."""
    from kbot.core import decimal as module

    class Broken:
        def info(self, *_args: object, **_kwargs: object) -> None:
            raise RuntimeError("el log no está disponible")

    monkeypatch.setattr(module, "_log", Broken())
    r = Run()
    try:
        sale_with_dust_and_fee(r)
        long_futures(r, "f", "100", contracts=3)
        group = r.post(CierreFutures(day(0), r.key(), "f", 1, D("59000.3")))
        r.post(Reserva(day(0), r.key(), "o9", "p9", D("1")))
        buy = r.post(
            CompraSpot(
                day(0), r.key(), "o9", "p9", "ETH", D("0.123456789"), D("0.123456789012345678"),
                None, False,
            )
        )  # fmt: skip
        cantidades_venta_total(D("1.0021"), D("0.001"), D("0.001"))
    except RuntimeError as error:
        raise AssertionError(f"L13 | the ledger published a rounding: {error}") from None
    assert any(e.rounding for e in group), "L13 | the roundings stay in the trace"
    assert any(e.rounding for e in buy), "L13 | the product is traced"
