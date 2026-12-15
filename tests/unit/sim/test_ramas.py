"""The economic events of a position and the branches of a component (02 §7.2.5 and §7.2.6).
Rules S2 (reduce-only), S21 (liquidation and funding) and S22 (residual state and what is
booked)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from kbot.ledger import accounts as acc
from kbot.ledger.book import Book, LedgerError, aplicar
from kbot.ledger.entries import EntryError
from kbot.ledger.events import Apertura, CompraSpot, Funding, Liquidacion, Reserva
from kbot.sim import posicion as _posicion
from kbot.sim import ramas as _ramas
from kbot.sim.lote import Comision, Futuros, Libro, Nivel, Spot, entrada_futuros, entrada_spot
from kbot.sim.orden import Suceso
from kbot.sim.posicion import (
    Cancelacion,
    FundingTk,
    Limitada,
    MarkLiquidacion,
    Orden,
    Posicion,
    SalidaMercado,
    estado_residual,
    importe_funding,
    liquida,
)

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
DELTA = timedelta(seconds=1)
FEE = Comision(D("0.0006"), "conjunto:prueba")
NO_FEE = Comision(D("0"), "conjunto:prueba")
R_MOD = D("0.0012")  # MMR 0,0006 + LFR^mod 0,0006: an example


def _ledger(call, *args):
    """A refusal of the ledger fails by its rule (S5), not as an error without a rule."""
    try:
        return call(*args)
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S5 | el ledger rechaza: {error}") from error


def simular(*args):
    return _ledger(_ramas.simular, *args)


def resolver(*args):
    return _ledger(_ramas.resolver, *args)


def aplicar_suceso(*args):
    return _ledger(_posicion.aplicar_suceso, *args)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def libro(c: str, bids=(), asks=()) -> Libro:
    return Libro(
        c,
        tuple(Nivel(D(p), D(q)) for p, q in bids),
        tuple(Nivel(D(p), D(q)) for p, q in asks),
    )


def book_(book: Book, event) -> Book:
    """A fixture event booked; a refusal is a broken rule (S5), not a harness error."""
    try:
        return aplicar(book, replace(event, event_id=f"t:{event.key}"))[1]
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S5 | el ledger rechaza: {error}") from error


def opened(capital: str = "10000") -> Book:
    return book_(Book(), Apertura(T0, "apertura", D(capital)))


def futures(
    contracts: int = 2,
    price: str = "100",
    direction: int = 1,
    m: str = "1",
    fee: Comision = NO_FEE,
    orders: tuple[Orden, ...] = (),
) -> Posicion:
    fut = Futuros("TESTUSDTM", D(m))
    book = opened()
    reserved = D(price) * contracts * D(m) * 2
    book = book_(book, Reserva(T0, "reserva", "o1", "p", reserved))
    side = {"asks": [(price, "50")]} if direction == 1 else {"bids": [(price, "50")]}
    lote = entrada_futuros(
        "o1", "p", T0, libro("E", **side), {}, fut, direction, contracts, reserved, fee
    )
    for event in lote.events:
        book = book_(book, event)
    return Posicion("p", fut, direction, book, ordenes=orders)


def spot_position(qty: str = "1", price: str = "100", fee: Comision = NO_FEE) -> Posicion:
    spot = Spot("ETH", D("0.01"), D("0.01"), D("0"))
    book = opened()
    reserved = D(qty) * D(price)
    book = book_(book, Reserva(T0, "reserva", "o1", "p", reserved))
    lote = entrada_spot(
        "o1", "p", T0, libro("E", asks=[(price, "50")]), {}, spot, D(qty), reserved, fee
    )
    for event in lote.events:
        book = book_(book, event)
    return Posicion("p", spot, 1, book)


STOP = Orden("stop1", "stop", "disparado", D("95"))
TARGET = Orden("obj1", "objetivo", "activo", D("110"))


def stop_exit(t: float, c: str = "B1", bids=(("94", "50"),)) -> SalidaMercado:
    return SalidaMercado(f"stop@{t}", at(t), "stop1", libro(c, bids=bids), FEE)


def target(t: float, seq: int = 7) -> Limitada:
    return Limitada(f"obj@{t}", at(t), "obj1", D("110"), f"op:{seq}", FEE)


# reduce-only ---------------------------------------------------------------------------------


def test_the_stop_and_the_target_never_execute_more_than_what_is_open() -> None:
    p = futures(orders=(STOP, TARGET))
    first = simular(p, [stop_exit(10), target(11)])
    second = simular(p, [target(10), stop_exit(11)])
    for branch in (first, second):
        assert branch.posicion is not None and branch.posicion.cerrada, "S2 | closed once"
        closes = [e for e in branch.eventos if e.name == "cierre_futures"]
        assert sum(e.contracts for e in closes) == 2, "S2 | never more than what is open"
    assert [e.price for e in first.eventos] == [D("94")], "S2 | the stop takes it all"
    assert [e.price for e in second.eventos] == [D("110")], "S2 | the target takes it all"


def test_a_partial_exit_leaves_the_rest_for_the_next_one() -> None:
    p = futures(orders=(STOP, TARGET))
    branch = simular(p, [stop_exit(10, bids=(("94", "1"),)), target(11)])
    assert branch.posicion is not None, "S2 | the branch has its result"
    assert [(e.contracts, e.price) for e in branch.eventos] == [(1, D("94")), (1, D("110"))], (
        "S2 | the target takes only what the stop left"
    )


def test_a_target_cancelled_before_its_crossing_does_nothing() -> None:
    p = futures(orders=(TARGET,))
    cancelled = simular(p, [Cancelacion("cancel", at(10), "obj1"), target(11)])
    assert cancelled.eventos == () and cancelled.posicion is not None, "S2 | no execution"
    assert cancelled.posicion.abierto == 2 and cancelled.posicion.ordenes == (), (
        "S2 | the order is gone and the position stays open"
    )


def test_a_spot_target_sells_what_is_tradeable_and_the_rest_goes_to_dust() -> None:
    p = spot_position("1", fee=Comision(D("0.005"), "conjunto:prueba"))  # 0.995 open
    p = Posicion(p.id, p.instrumento, 1, p.book, ordenes=(TARGET,))
    applied = aplicar_suceso(p, target(10))
    (sale,) = applied.eventos
    assert sale.q == D("0.99") and sale.min_base == D("0.01"), "S2 | what is tradeable at its price"
    assert applied.posicion.cerrada, "S2 | the rest below the step goes to dust"
    assert applied.posicion.book.balance(acc.dust("ETH")) == D("0.005"), "S2 | the dust"


# liquidation and funding ---------------------------------------------------------------------


def test_the_liquidation_of_a_short_at_the_model_price() -> None:
    p = futures(contracts=1, direction=-1)
    # P_liq = (K + M) / (X (1 + r)) = 200 / 1.0012 = 199.7602...
    assert not liquida(p, D("199.76"), R_MOD), "S21 | above the equity, no liquidation"
    assert liquida(p, D("199.77"), R_MOD), "S21 | the mark reaches P_liq(M_act)"
    applied = aplicar_suceso(p, MarkLiquidacion("liq", at(5), D("199.77"), R_MOD))
    assert [type(e) for e in applied.eventos] == [Liquidacion], "S21 | it liquidates"
    assert applied.posicion.cerrada, "S21 | and closes the position"
    assert applied.posicion.res == D("-100"), "S21 | the whole margin is lost"


def test_a_long_at_leverage_one_is_never_liquidated() -> None:
    p = futures(contracts=1, direction=1)
    assert not liquida(p, D("0.0001"), R_MOD), "S21 | lambda = 1: P_liq is 0"


def test_the_funding_has_its_sign_and_is_rounded_against_the_account() -> None:
    long_ = futures(contracts=2, direction=1)
    short = futures(contracts=2, direction=-1)
    assert importe_funding(long_, D("0.0001"), D("100")) == (D("0.02"), D("0.02")), (
        "S21 | with a positive rate the long pays"
    )
    assert importe_funding(short, D("0.0001"), D("100")) == (D("-0.02"), D("-0.02")), (
        "S21 | and the short receives"
    )
    assert importe_funding(long_, D("1.1E-18"), D("1"))[1] == D("3E-18"), (
        "S21 | a payment rounds up"
    )
    assert importe_funding(short, D("1.1E-18"), D("1"))[1] == D("-2E-18"), (
        "S21 | a receipt rounds toward zero"
    )
    applied = aplicar_suceso(long_, FundingTk("T1", at(60), D("0.0001"), D("100")))
    assert [type(e) for e in applied.eventos] == [Funding], "S21 | a funding event"
    assert applied.posicion.funding_hasta == at(60), "S21 | funding_booked_through advances"
    again = aplicar_suceso(applied.posicion, FundingTk("T1b", at(60), D("0.0001"), D("100")))
    assert again.eventos == (), "S21 | each T_k once"


def test_a_zero_funding_has_no_event_but_settles_its_t_k() -> None:
    p = futures(contracts=2)
    applied = aplicar_suceso(p, FundingTk("T1", at(60), D("0"), D("100")))
    assert applied.eventos == () and applied.funding_cero == at(60), "S21 | 0, no event"
    assert applied.posicion.funding_hasta == at(60), "S21 | and the T_k is not pending"


def test_a_funding_without_its_mark_leaves_the_branch_without_a_result() -> None:
    branch = simular(futures(), [FundingTk("T1", at(60), D("0.0001"), None)])
    assert branch.posicion is None and branch.falta, "S21 | without the mark of T_k, no result"


# the residual state and what is booked -------------------------------------------------------


def test_the_residual_state_keeps_the_margins_and_the_live_orders() -> None:
    p = futures(orders=(STOP,))
    q = Posicion(p.id, p.instrumento, p.direccion, p.book, ordenes=(STOP, TARGET))
    assert estado_residual(p, frozenset()) != estado_residual(q, frozenset()), (
        "S22 | the live orders are part of it"
    )
    paid = aplicar_suceso(p, FundingTk("T1", at(60), D("0.0001"), D("100"))).posicion
    unpaid = Posicion(p.id, p.instrumento, p.direccion, p.book, p.consumo, at(60), None, (STOP,))
    assert estado_residual(paid, frozenset()) != estado_residual(unpaid, frozenset()), (
        "S22 | the margin is part of it"
    )


def order_data(*items: tuple[str, float]) -> list[Suceso]:
    return [Suceso(i, at(t)) for i, t in items]


def test_a_close_and_a_t_k_that_compete_are_bounded_and_the_worst_is_booked() -> None:
    p = futures(orders=(STOP,))
    close, funding = stop_exit(10), FundingTk("T1", at(12), D("0.0001"), D("100"))
    data = order_data((close.id, 10), ("T1", 12))
    res = resolver(p, [close, funding], data, DELTA, 24, frozenset({"B1"}))
    assert res.ramas is not None and len(res.ramas) == 2, "S22 | two branches"
    assert res.acotada, "S22 | the same residual state: closed in both"
    assert res.peor is not None and res.mejor is not None and res.peor < res.mejor, (
        "S22 | the funding paid is the worst"
    )
    assert res.asentada is not None and res.asentada.posicion is not None, "S22 | booked"
    assert res.asentada.posicion.res == res.peor, "S22 | the worst is booked"
    assert any(e.name == "funding" for e in res.asentada.eventos), "S22 | with its funding"


def test_the_quantized_funding_of_the_review_has_no_bound() -> None:
    """Two contracts with margin 2 and a funding of 1.1e-18 per contract (§7.2.6)."""
    p = futures(contracts=2, price="1", orders=(STOP,))
    close = stop_exit(10, bids=(("1", "1"),))
    funding = FundingTk("T1", at(12), D("1.1E-18"), D("1"))
    data = order_data((close.id, 10), ("T1", 12))
    res = resolver(p, [close, funding], data, DELTA, 24, frozenset({"B1"}))
    margins = {
        b.orden: b.posicion.book.balance(acc.margin("p")) for b in res.ramas or () if b.posicion
    }
    assert margins == {
        ("T1", close.id): D("0.999999999999999999"),
        (close.id, "T1"): D("0.999999999999999998"),
    }, "S22 | the same contract open, not the same state"
    assert not res.acotada and res.peor is None, "S22 | different margins: no bound"
    assert res.asentada is not None, "S22 | a branch is booked as a record of the model"


def test_a_cancellation_against_the_crossing_has_no_bound_and_books_the_least_exposure() -> None:
    p = futures(orders=(TARGET,))
    cancel, cross = Cancelacion("cancel", at(10), "obj1"), target(10.5)
    data = order_data(("cancel", 10), (cross.id, 10.5))
    res = resolver(p, [cancel, cross], data, DELTA, 24, frozenset())
    assert not res.acotada, "S22 | open in one branch, closed in the other"
    assert res.asentada is not None and res.asentada.posicion is not None, "S22 | booked"
    assert res.asentada.posicion.cerrada, "S22 | the branch with the least open exposure"


def test_a_branch_without_its_book_has_no_result() -> None:
    p = futures(orders=(STOP,))
    blind = SalidaMercado("stop@10", at(10), "stop1", None, FEE)
    funding = FundingTk("T1", at(12), D("0.0001"), D("100"))
    data = order_data(("stop@10", 10), ("T1", 12))
    res = resolver(p, [blind, funding], data, DELTA, 24, frozenset())
    assert res.ramas is not None and all(b.posicion is None for b in res.ramas), (
        "S22 | no branch has a result"
    )
    assert not res.acotada and res.asentada is None, "S22 | nothing is booked: in suspense"


def test_a_component_over_the_limit_books_nothing() -> None:
    p = futures(orders=(STOP,))
    events = [FundingTk(f"T{i}", at(10 + i), D("0.0001"), D("100")) for i in range(5)]
    data = order_data(*((e.id, 10 + i) for i, e in enumerate(events)))
    res = resolver(p, events, data, DELTA, 24, frozenset())
    assert res.ramas is None and not res.acotada and res.asentada is None, (
        "S22 | over B_ramas: unbounded and nothing booked"
    )


def test_a_target_whose_income_rounds_to_zero_does_not_execute() -> None:
    """A limit sale of 1e-18 at 0.4: Q(4e-19) is 0, which the ledger refuses (F5E2A-03). It
    does not execute, and the position and its target stay as they were."""
    tiny = Spot("T", D("1E-18"), D("1E-18"), D("0"))
    book = book_(opened(), Reserva(T0, "reserva", "o1", "p", D("1E-18")))
    lote = entrada_spot(
        "o1", "p", T0, libro("E", asks=[("1", "1E-18")]), {}, tiny, D("1E-18"), D("1E-18"), NO_FEE
    )
    for event in lote.events:
        book = book_(book, event)
    position = Posicion(
        "p", tiny, 1, book, ordenes=(Orden("obj1", "objetivo", "activo", D("0.4")),)
    )
    got = aplicar_suceso(position, Limitada("obj@1", at(1), "obj1", D("0.4"), "op:7", FEE))
    assert got.eventos == () and got.posicion == position, (
        "S5 | a target whose income rounds to zero does not execute"
    )


def test_the_target_and_the_exit_keep_the_rounding_of_the_tradeable_quantity() -> None:
    """The review's case (F5E2A-08) in a position: 0.999 ETH at the step 0.01 sells 0.99,
    and the rounding reaches the result of the target, of the market exit and of a branch."""
    eth = Spot("ETH", D("0.01"), D("0.001"), D("0"))
    book = book_(opened(), Reserva(T0, "reserva", "o1", "p", D("999")))
    book = book_(
        book, CompraSpot(T0, "compra", "o1", "p", "ETH", D("0.999"), D("1000"), None, True)
    )
    target_order = Orden("obj1", "objetivo", "activo", D("1100"))
    p = Posicion("p", eth, 1, book, ordenes=(target_order, STOP))
    expected = [("cantidad_negociable", D("0.999"), D("0.99"), D("0.01"), "ROUND_FLOOR")]
    target_ = Limitada("obj@5", at(5), "obj1", D("1100"), "op:7", FEE)
    exit_ = SalidaMercado("stop@5", at(5), "stop1", libro("B1", bids=(("950", "10"),)), FEE)
    for suceso in (target_, exit_):
        applied = aplicar_suceso(p, suceso)
        got = [(r.reason, r.original, r.result, r.step, r.rounding) for r in applied.redondeos]
        assert [g for g in got if g[0] == "cantidad_negociable"] == expected, (
            f"S7 | {suceso.id}: the tradeable quantity keeps its rounding"
        )
    branch = simular(p, [exit_])
    assert any(r.reason == "cantidad_negociable" for r in branch.redondeos), (
        "S7 | and the branch keeps it"
    )
