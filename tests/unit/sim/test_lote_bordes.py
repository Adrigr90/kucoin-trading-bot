"""The borders of a lot at scale 18 and outside the accounting context (02 §5.8.4, §7.2.5;
F5E2A-01 to F5E2A-04 and F5E2A-07)."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from decimal import Decimal as D
from fractions import Fraction as F
from math import ceil, floor

import pytest

from kbot.ledger import accounts as acc
from kbot.ledger.events import CompraSpot, MargenFutures, Reserva, VentaSpot
from kbot.sim.lote import (
    BAJO_EL_MINIMO,
    NO_REPRESENTABLE,
    SIN_FINANCIACION,
    SIN_LIQUIDEZ,
    TASA_MAXIMA,
    Comision,
    Futuros,
    LoteError,
    Spot,
    entrada_futuros,
    entrada_spot,
    mayor_cantidad_spot,
    salida_futuros,
    salida_spot,
    umbral,
)
from tests.unit.ledger.escenarios import Libro as Cuenta
from tests.unit.risk.support import spot_position
from tests.unit.sim.reglas import rechaza
from tests.unit.sim.test_lote import AT, FEE, apply, book, bought

U = F(1, 10**18)  # one unit at 18 decimals
TINY_SPOT = Spot("T", D("1E-18"), D("1E-18"), D("1E-18"))


def units(value: D) -> int:
    return int(value.scaleb(18))


def q_half_even(x: F) -> int:
    """Independent of the code under test: half to even, in units of 1e-18."""
    n = floor(x)
    rest = x - n
    return n + 1 if rest > F(1, 2) or (rest == F(1, 2) and n % 2) else n


def accepted(q: int, p: F, r: F) -> bool:
    """What the ledger accepts of a Spot buy of q units at p with rate r (§5.8.4)."""
    paid = q_half_even(q * p)
    fee = ceil(q * r)
    return paid > 0 and fee < q and paid - q_half_even(fee * p) > 0


# F5E2A-01: the external decimal context changes nothing -----------------------------------


PRECISIONS = (3, 28, 60, 80)
FUT = Futuros("XBTUSDTM", D("0.001"))
RESERVA = D("1000.000123456789012345")


def _lots() -> dict[str, object]:
    spot = Spot("BTC", D("0.01"), D("0.01"), D("0.1"))
    return {
        "umbral": umbral(Spot("X", D("0.0001"), D("123.4569"), D("0")), D("1")),
        "entrada_spot": entrada_spot(
            "o1", "p", AT, book(asks=[("100", "1")]), {}, spot, D("1"), RESERVA, FEE
        ),
        "entrada_futuros": entrada_futuros(
            "o1", "p", AT, book(asks=[("50000.5", "3")]), {}, FUT, 1, 3, RESERVA, FEE
        ),
        "salida_spot": salida_spot(
            "x1", "p", AT, book(bids=[("99.123456789", "0.5")]), {}, spot, D("0.999"), FEE
        ),
        "salida_futuros": salida_futuros(
            "x1", "p", AT, book(bids=[("50001.123456789", "3")]), {}, FUT, 1, 3, FEE
        ),
    }


def _book_after(lots: dict[str, object]) -> tuple[dict, dict]:
    spot = bought("ctx-s", str(RESERVA), lots["entrada_spot"])
    fut = bought("ctx-f", str(RESERVA), lots["entrada_futuros"])
    return dict(spot.book.balances), dict(fut.book.balances)


@pytest.mark.parametrize("prec", PRECISIONS)
@pytest.mark.parametrize("rounding", [ROUND_HALF_EVEN, ROUND_DOWN])
def test_the_lot_does_not_depend_on_the_external_context(prec: int, rounding: str) -> None:
    base = _lots()
    base_books = _book_after(base)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = prec, rounding
        lots = _lots()
        for name, value in base.items():  # the lots first, then what the ledger makes of them
            assert lots[name] == value and repr(lots[name]) == repr(value), (
                f"S8 | the lot does not depend on the external context: {name} at {prec}"
            )
        books = _book_after(lots)
    assert books == base_books, "S8 | the lot does not depend on the external context"
    assert base["umbral"] == D("123.4569"), "S8 | the lot does not depend on the external context"
    (release,) = [e for e in base["entrada_spot"].events if not isinstance(e, CompraSpot)]
    assert release.amount == D("900.000123456789012345"), (
        "S8 | the lot does not depend on the external context"
    )


# F5E2A-04: the largest quantity that fits, against an enumeration -------------------------


PRICES = [F(1, 10), F(2, 5), F(1, 2), F(3, 5), F(7, 10), F(1), F(3, 2), F(123456789, 10**9)]


@pytest.mark.parametrize("p", PRICES)
def test_the_search_finds_the_largest_quantity_that_fits(p: F) -> None:
    for step in (1, 2, 3):
        for room in range(31):
            for tope in range(0, 41, step):
                expected = next((q for q in range(tope, 0, -step) if q_half_even(q * p) <= room), 0)
                got = mayor_cantidad_spot(
                    D(room) * D("1E-18"),
                    D(p.numerator) / D(p.denominator),
                    D(step) * D("1E-18"),
                    D(tope) * D("1E-18"),
                )
                assert units(got) == expected, (
                    f"S3 | the search finds the largest quantity that fits: p={p} room={room}"
                )


def test_the_quantity_the_rounding_allows_is_taken() -> None:
    """Price 0.4, approved and visible 6e-18, reserved 2e-18: Q(2.4e-18) = 2e-18 fits."""
    lote = entrada_spot(
        "o1", "p", AT, book(asks=[("0.4", "6E-18")]), {}, TINY_SPOT, D("6E-18"), D("2E-18"), FEE
    )
    assert [e.q for e in lote.events if isinstance(e, CompraSpot)] == [D("6E-18")], (
        "S3 | the quantity the rounding allows is taken"
    )
    bought("q6", "2E-18", lote)


# F5E2A-02: an event the ledger would refuse is never built ---------------------------------


def test_a_buy_without_a_net_cost_cancels_the_entry() -> None:
    """2e-18 at 0.6 with rate 0.001: amount, base fee and its value are all 1e-18."""
    lote = entrada_spot(
        "o1", "p", AT, book(asks=[("0.6", "2E-18")]), {}, TINY_SPOT, D("2E-18"), D("2E-18"), FEE
    )
    assert lote.cancelled and lote.motivo == NO_REPRESENTABLE and lote.consumo == {}, (
        "S5 | a buy without a net cost cancels the entry"
    )
    bought("net0", "2E-18", lote)


def test_the_ledger_accepts_every_lot_around_scale_18() -> None:
    """The border and its neighbours: every lot is booked whole, and an open position meets
    the contract of the risk snapshot (a positive quantity and cost)."""
    for price in ("0.4", "0.5", "0.6", "0.7", "1", "1.5", "2.5"):
        for qty in range(1, 9):
            for reserved in range(1, 9):
                lote = entrada_spot(
                    "o1",
                    "p",
                    AT,
                    book(asks=[(price, f"{qty}E-18"), (price + "1", "5E-18")]),
                    {},
                    TINY_SPOT,
                    D(f"{qty + 5}E-18"),
                    D(f"{reserved}E-18"),
                    FEE,
                )
                cuenta = bought(f"b{price}-{qty}-{reserved}", f"{reserved}E-18", lote)
                if lote.cancelled:
                    continue
                q = cuenta.book.balance(acc.spot_qty("T", "p"))
                cost = cuenta.book.balance(acc.spot_cost("T", "p"))
                spot_position(q=str(q), cost=str(cost))  # the snapshot accepts it


@pytest.mark.parametrize("rate", [F(0), F(1, 10000), F(1, 1000), F(1, 100), F(1, 10)])
def test_below_a_refused_quantity_the_ledger_refuses_every_smaller_one(rate: F) -> None:
    """Why the search stops at a refused level (02 §7.2.5): with a rate up to 0.1, if the
    largest quantity that fits is refused, so is every smaller one."""
    for p in [F(n, 20) for n in range(1, 61)] + [F(1, 3), F(2, 7), F(123456789, 10**8)]:
        some_accepted = False
        for q in range(1, 200):
            if accepted(q, p, rate):
                some_accepted = True
            else:
                assert not some_accepted, (
                    f"S5 | below a refused quantity the ledger refuses every smaller one: {p}, {q}"
                )


def test_a_rate_outside_the_model_is_refused() -> None:
    for rate in (D("-0.001"), TASA_MAXIMA + D("1E-18"), D("NaN")):
        with rechaza("S3", LoteError):
            entrada_spot(
                "o1",
                "p",
                AT,
                book(asks=[("1", "1")]),
                {},
                TINY_SPOT,
                D("1"),
                D("1"),
                Comision(rate, "conjunto:prueba"),
            )


# F5E2A-03: a sale whose income rounds to 0 stops before it ---------------------------------


def _holding(prefix: str, qty: str) -> Cuenta:
    cuenta = Cuenta(prefix)
    cuenta.post(Reserva(AT, "r", "o0", "p", D("1")))
    cuenta.post(CompraSpot(AT, "c", "o0", "p", "T", D(qty), D("1") / D(qty), None, True))
    return cuenta


@pytest.mark.parametrize(
    ("bids", "sold"),
    [
        ([("0.5", "1E-18"), ("0.4", "1")], []),  # 5e-19 rounds to 0 at the first level
        ([("0.7", "1E-18"), ("0.5", "1E-18"), ("0.4", "1")], ["1E-18"]),  # after a valid one
        ([("1.5", "1E-18"), ("0.5", "1E-18"), ("0.4", "1")], ["1E-18"]),  # 1.5e-18 is 2e-18
        ([("0.6", "1E-18"), ("0.5", "1E-18")], ["1E-18"]),  # 6e-19 rounds to 1e-18
    ],
)
def test_a_sale_whose_income_rounds_to_zero_stops_before_it(
    bids: list[tuple[str, str]], sold: list[str]
) -> None:
    cuenta = _holding("s0-" + "-".join(p for p, _ in bids), "1")
    libro = book(bids=bids)
    lote = salida_spot("x1", "p", AT, libro, {}, TINY_SPOT, D("1"), FEE)
    sales = [e for e in lote.events if isinstance(e, VentaSpot)]
    assert [e.q for e in sales] == [D(q) for q in sold], (
        "S5 | a sale whose income rounds to zero stops before it"
    )
    assert lote.motivo == NO_REPRESENTABLE and lote.taken == sum(D(q) for q in sold), (
        "S5 | a sale whose income rounds to zero stops before it"
    )
    stopped = bids[len(sold)]
    assert ("C1", "bid", D(stopped[0])) not in lote.consumo, (
        "S4 | the level it stops at is not consumed"
    )
    apply(cuenta, lote)
    assert cuenta.book.balance(acc.spot_qty("T", "p")) == D("1") - lote.taken, (
        "S5 | what is not sold stays open"
    )


# F5E2A-07: a cancelled entry keeps its roundings --------------------------------------------


def _reasons(lote) -> list[tuple[str, D, D, D, str]]:
    return [(r.reason, r.original, r.result, r.step, r.rounding) for r in lote.trace]


def test_a_cancelled_spot_entry_keeps_the_rounding_that_explains_it() -> None:
    """1e-18 at 0.4, reserved 1e-18: Q(4e-19) = 0, cancelled and released."""
    lote = entrada_spot(
        "o1", "p", AT, book(asks=[("0.4", "1E-18")]), {}, TINY_SPOT, D("1E-18"), D("1E-18"), FEE
    )
    assert lote.cancelled and lote.taken == 0 and lote.consumo == {}, (
        "S3 | a cancelled entry keeps the rounding that explains it"
    )
    assert ("importe_ejecucion", D("4E-19"), D("0"), D("1E-18"), ROUND_HALF_EVEN) in _reasons(
        lote
    ), "S3 | a cancelled entry keeps the rounding that explains it"
    assert lote.motivo == NO_REPRESENTABLE, "S3 | a cancelled entry keeps its reason"
    bought("c7s", "1E-18", lote)


def test_a_cancelled_futures_entry_keeps_the_rounding_that_explains_it() -> None:
    """One contract of 1e-18 at 0.4: the margin Q(4e-19) is 0."""
    tiny = Futuros("TUSDTM", D("1E-18"))
    lote = entrada_futuros("o1", "p", AT, book(asks=[("0.4", "5")]), {}, tiny, 1, 1, D("1"), FEE)
    assert lote.cancelled and lote.consumo == {} and lote.motivo == NO_REPRESENTABLE, (
        "S3 | a cancelled entry keeps the rounding that explains it"
    )
    assert ("margen_futures", D("4E-19"), D("0"), D("1E-18"), ROUND_HALF_EVEN) in _reasons(lote), (
        "S3 | a cancelled entry keeps the rounding that explains it"
    )
    assert ("comision", D("4E-22"), D("1E-18"), D("1E-18"), ROUND_CEILING) in _reasons(lote), (
        "S3 | a cancelled entry keeps the rounding that explains it"
    )
    bought("c7f", "1", lote)


def test_a_cancellation_by_the_minimum_keeps_its_roundings() -> None:
    """The reservation buys 0.0049 of a step of 0.0001: below the minimum of 0.005, so
    cancelled, with the amount rounded to 18 decimals that explains it."""
    spot = Spot("X", D("0.0001"), D("0.005"), D("0"))
    price = "1.234567890123456789"
    lote = entrada_spot(
        "o1", "p", AT, book(asks=[(price, "1"), ("2", "1")]), {}, spot, D("1"), D("0.00605"), FEE
    )
    assert lote.cancelled and lote.motivo == BAJO_EL_MINIMO and lote.consumo == {}, (
        "S3 | a cancellation by the minimum keeps its roundings"
    )
    assert (
        "importe_ejecucion",
        D("0.0060493826616049382661"),
        D("0.006049382661604938"),
        D("1E-18"),
        ROUND_HALF_EVEN,
    ) in _reasons(lote), "S3 | a cancellation by the minimum keeps its roundings"
    bought("c7m", "0.00605", lote)


def test_each_end_of_an_entry_has_its_reason() -> None:
    spot = Spot("BTC", D("0.01"), D("0.01"), D("0"))
    complete = entrada_spot("o1", "p", AT, book(asks=[("1", "5")]), {}, spot, D("2"), D("9"), FEE)
    funds = entrada_spot("o1", "p", AT, book(asks=[("1", "5")]), {}, spot, D("4"), D("2"), FEE)
    depth = entrada_spot("o1", "p", AT, book(asks=[("1", "1")]), {}, spot, D("4"), D("9"), FEE)
    empty = entrada_spot("o1", "p", AT, book(asks=[("1", "0")]), {}, spot, D("4"), D("9"), FEE)
    assert [complete.motivo, funds.motivo, depth.motivo, empty.motivo] == [
        None,
        SIN_FINANCIACION,
        SIN_LIQUIDEZ,
        SIN_LIQUIDEZ,
    ], "S3 | each end of an entry has its reason"
    assert empty.cancelled and not depth.cancelled, "S3 | each end of an entry has its reason"


def test_a_futures_close_without_enough_depth_keeps_its_reason() -> None:
    cuenta = Cuenta("fc")
    cuenta.post(Reserva(AT, "r", "o0", "p", D("0.3")))
    cuenta.post(
        MargenFutures(
            AT, "m", "o0", "p", "XBTUSDTM", 1, D("0.001"), 3, D("100"), D("0.3"), True, None
        )
    )
    lote = salida_futuros("x1", "p", AT, book(bids=[("100", "2")]), {}, FUT, 1, 3, FEE)
    assert lote.taken == 2 and lote.motivo == SIN_LIQUIDEZ, (
        "S4 | a close without enough depth keeps its reason"
    )
    apply(cuenta, lote)


def test_a_consumed_level_is_skipped_not_a_stop() -> None:
    """A level the lots already took is passed over (0 left is no sale, never a stop): the
    sale goes on to the next level of the same book."""
    spot = Spot("BTC", D("0.01"), D("0.01"), D("0"))
    consumed = {("C1", "bid", D("100")): D("5")}
    lote = salida_spot(
        "x1", "p", AT, book(bids=[("100", "5"), ("99", "5")]), consumed, spot, D("1"), FEE
    )
    assert [(e.q, e.price) for e in lote.events] == [(D("1"), D("99"))] and lote.motivo is None, (
        "S2 | a consumed level is skipped, not a stop"
    )


# F5E2A-08: the rounding of what is tradeable is in the trace ---------------------------------


def _negociable(lote) -> list[tuple[str, D, D, D, str]]:
    return [r for r in _reasons(lote) if r[0] == "cantidad_negociable"]


def test_the_tradeable_quantity_keeps_its_rounding() -> None:
    eth = Spot("ETH", D("0.01"), D("0.001"), D("0"))
    whole = salida_spot("x1", "p", AT, book(bids=[("1000", "10")]), {}, eth, D("0.999"), FEE)
    partial = salida_spot("x1", "p", AT, book(bids=[("1000", "0.5")]), {}, eth, D("0.999"), FEE)
    dust = salida_spot("x1", "p", AT, book(bids=[("1000", "10")]), {}, eth, D("0.00999"), FEE)
    expected = ("cantidad_negociable", D("0.999"), D("0.99"), D("0.01"), "ROUND_FLOOR")
    assert _negociable(whole) == [expected] and _negociable(partial) == [expected], (
        "S7 | the tradeable quantity keeps its rounding, once"
    )
    assert _negociable(dust) == [
        ("cantidad_negociable", D("0.00999"), D("0"), D("0.01"), "ROUND_FLOOR")
    ], "S7 | a dust close keeps the rounding that explains it"
    assert [e.q for e in whole.events] == [D("0.99")] and partial.taken == D("0.5"), (
        "S7 | the economy does not change"
    )


# F5E2A-09: the Futures search is a bisection ---------------------------------------------------


def _cost(n: int, m: F, p: F, r: F) -> int:
    return q_half_even(n * m * p) + ceil(n * m * p * r)


def test_the_futures_search_is_bounded_and_finds_the_largest(monkeypatch) -> None:
    """The review's case: 3,000,000 contracts of 1e-18 at 0.000001, reserved 2e-18: the
    largest that fits is 1,499,999, found with at most 22 evaluations (two roundings each)."""
    import kbot.sim.lote as lote_module

    calls = []
    original = lote_module._q18

    def counted(value, rounding):
        calls.append(1)
        return original(value, rounding)

    monkeypatch.setattr(lote_module, "_q18", counted)
    tiny = Futuros("TUSDTM", D("1E-18"))
    lote = entrada_futuros(
        "o1", "p", AT, book(asks=[("0.000001", "3000000")]), {}, tiny, 1, 3000000, D("2E-18"), FEE
    )
    (margin,) = [e for e in lote.events if isinstance(e, MargenFutures)]
    assert margin.contracts == 1499999, "S3 | the futures search finds the largest that fits"
    assert len(calls) <= 2 * 22, "S3 | the futures search is a bisection"
    monkeypatch.undo()
    bought("f9", "2E-18", lote)


def test_the_futures_search_against_an_enumeration() -> None:
    r = F(1, 1000)
    for m in (F(1, 10**18), F(1, 1000), F(1)):
        for p in (F(1, 10**6), F(2, 5), F(1, 2), F(3), F(123456789, 10**4)):
            unit = m * p * (1 + r)  # the cost of one contract, about
            for steps in (0, 1, 2, 3, 7, 20):
                room = q_half_even(unit * 10**18 * steps) if unit else 0
                reserved = D(room) * D("1E-18") if room else D("1E-18")
                expected = max(
                    (n for n in range(0, 31) if _cost(n, m * 10**18, p, r) <= units(reserved)),
                    default=0,
                )
                lote = entrada_futuros(
                    "o1",
                    "p",
                    AT,
                    book(asks=[(str(D(p.numerator) / D(p.denominator)), "30")]),
                    {},
                    Futuros("T", D(m.numerator) / D(m.denominator)),
                    1,
                    30,
                    reserved,
                    FEE,
                )
                got = sum(e.contracts for e in lote.events if isinstance(e, MargenFutures))
                margin_zero = expected and q_half_even(expected * m * 10**18 * p) == 0
                assert got == (0 if margin_zero else expected), (
                    f"S3 | the futures search against an enumeration: m={m} p={p} room={room}"
                )


def test_no_positive_margin_that_fits_cancels_the_entry() -> None:
    tiny = Futuros("TUSDTM", D("1E-18"))
    lote = entrada_futuros(
        "o1", "p", AT, book(asks=[("0.4", "50")]), {}, tiny, 1, 10, D("1E-18"), FEE
    )
    assert lote.cancelled and lote.motivo == NO_REPRESENTABLE, (
        "S3 | no positive margin that fits cancels the entry"
    )
    bought("f9z", "1E-18", lote)
