"""The reference cases of 02 §15 and the examples of the design review, exactly (F5-A1, F5-A2).

Every assertion names its rule for ``tools/mutantes_ledger.py``: L10 the reference values,
L11 an event that breaks a rule changes nothing, L12 no silent rounding, L13 the traced
quantizations, L14 the context of each entry, L15 the reconciliation, L16 the daily identity.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN
from decimal import Decimal as D
from fractions import Fraction as F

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

    def post(self, event: Event):
        self.n += 1
        record, self.book = aplicar(self.book, dataclasses.replace(event, event_id=f"e{self.n}"))
        self.records.append(record)
        return record.entries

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
    before = r.book
    try:
        r.post(
            MargenFutures(day(0), r.key(), "o", "p", "TINYUSDTM", 1, m, 1, D("0.2"), D("1"), True)
        )
    except LedgerError:
        pass
    else:
        raise AssertionError("L10 | an opening without a notional was booked")
    assert r.book is before, "L11 | the book changed"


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
        with pytest.raises(EntryError):
            check_entry(broken)


def test_an_event_that_breaks_a_rule_leaves_the_book_as_it_was() -> None:
    r = Run()
    before = r.book
    with pytest.raises(LedgerError):
        r.post(Reserva(day(0), r.key(), "o", "p", D("10000.01")))  # cash_free would be negative
    assert r.book is before, "L11 | the book changed"
    with pytest.raises(LedgerError):
        r.post(Apertura(day(0), r.key(), CAPITAL))
    r.post(Reserva(day(0), r.key(), "o", "p", D("10")))
    before = r.book
    with pytest.raises(LedgerError):  # the buy books, its fee overdraws the reservation
        r.post(CompraSpot(day(0), r.key(), "o", "p", "BTC", D("1"), D("9.99"), fee("0.02"), False))
    assert r.book is before, "L11 | half an event was booked"


def test_a_closed_account_takes_no_posting() -> None:
    """L11: a reservation that ended is closed; a new posting to it is refused."""
    r = Run()
    r.post(Reserva(day(0), r.key(), "o", "p", D("100")))
    r.post(Liberacion(day(0), r.key(), "o", "p", D("100"), True))
    before = r.book
    try:
        r.post(Reserva(day(0), r.key(), "o", "p", D("50")))
    except LedgerError:
        pass
    else:
        raise AssertionError("L11 | a posting to a closed reservation was booked")
    assert r.book is before, "L11 | the book changed"


def test_no_silent_rounding_in_the_balances() -> None:
    """L12: a balance with more than 28 significant digits stays exact (precision 80)."""
    book = Book()
    _, book = aplicar(book, Apertura(T0, "a", D("123456789012.5"), event_id="e1"))
    _, book = aplicar(book, Reserva(T0, "r", "o", "p", D("0.000000000000000001"), event_id="e2"))
    assert book.balance(acc.CASH_FREE) == D("123456789012.499999999999999999"), (
        "L12 | cash_free rounded"
    )


def test_an_event_without_its_identity_is_refused() -> None:
    with pytest.raises(LedgerError):
        aplicar(Book(), Apertura(T0, "a", CAPITAL))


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
