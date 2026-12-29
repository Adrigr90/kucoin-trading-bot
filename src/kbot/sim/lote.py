"""The lot of an attempt: an order that acts at its t_x against an admissible book (02 §7.2.5).

Each level of the book is an execution at its exact price; all of them form one lot, booked
whole or not at all by F5-E5 (F5E2-04). This module only builds the lot as ledger events:

* the identity of each event is (order, trigger, number), its ``dedupe_key``. The trigger is a
  durable datum, never a counter (F5E2-04): ``entrada`` for the single attempt of an entry,
  ``libro:<C>`` for an exit, the admissible book it acts with. An order acts at most once with
  each book, so a retry rebuilds the same keys and a new book is a new attempt;
* an entry fits in its reservation with the very amounts its events carry (F5E2-05): in Spot
  ``Q(q p)``, as the ledger quantizes it; in Futures the margin ``Q(n m p)``, the notional the
  ledger keeps, with lambda = 1. A level whose amount quantizes to 0 is not executed;
* a Spot exit sells what is tradeable, and what is not goes to dust: the last sale of the
  attempt that ends the exit carries the threshold ``u`` as its ``min_base``, and with nothing
  tradeable the lot is a single ``cierre_polvo``;
* the liquidity a lot takes from a book is kept by (book, side, price); only a new book
  renews it (F5E2-06).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from fractions import Fraction
from math import floor

from kbot.core.decimal import MAX_SCALE, RoundingEvent, quantize_scale, quantize_to_step
from kbot.ledger.accounts import MONEDA
from kbot.ledger.events import (
    CierreFutures,
    CierrePolvo,
    CompraSpot,
    Event,
    Fee,
    Liberacion,
    MargenFutures,
    VentaSpot,
)
from kbot.risk.quantize import exact

ZERO = Decimal(0)
TINY = Decimal("1E-18")  # the least positive min_base the ledger admits (§7.2.5)
HALF_ULP = Fraction(1, 2 * 10**MAX_SCALE)
BID, ASK = "bid", "ask"
# The taker rates the model admits: with them, a level whose largest quantity that fits gives
# an event the ledger refuses has no smaller one it accepts (02 §7.2.5, F5E2A-02).
TASA_MAXIMA = Decimal("0.1")

# Why an attempt ended with something not executed (02 §7.2.5, §7.2.7): the cancellation of an
# entry keeps it for the metrics, and an exit that stops keeps its exposure pending with it.
SIN_LIBRO = "sin_libro"  # no admissible book at t_x
SIN_LIQUIDEZ = "sin_liquidez"  # the visible levels ran out
SIN_FINANCIACION = "sin_financiacion"  # not one step fits in the reservation
NO_REPRESENTABLE = "no_representable"  # the event of the level would be refused by the ledger
BAJO_EL_MINIMO = "bajo_el_minimo"  # what fits is below the minimum of the order


class LoteError(ValueError):
    """Inputs a lot cannot be built from."""


@dataclass(frozen=True, slots=True)
class Nivel:
    price: Decimal
    qty: Decimal  # base units in Spot; in Futures, ``por_contrato`` for each contract


@dataclass(frozen=True, slots=True)
class Libro:
    """An admissible book (§7.2.5): its ``C`` and its levels, best first."""

    book_id: str
    bids: tuple[Nivel, ...]
    asks: tuple[Nivel, ...]


@dataclass(frozen=True, slots=True)
class Spot:
    asset: str
    step: Decimal  # baseOrderStep
    min_base: Decimal  # minBaseOrderSize
    min_funds: Decimal  # minFunds


@dataclass(frozen=True, slots=True)
class Futuros:
    symbol: str
    multiplier: Decimal  # base units of one contract
    por_contrato: Decimal = Decimal(1)  # what its books count for one contract


@dataclass(frozen=True, slots=True)
class Comision:
    """The taker rate of the approved set (§6.9.5) and where it comes from."""

    rate: Decimal
    source: str


Consumo = Mapping[tuple[str, str, Decimal], Decimal]


@dataclass(frozen=True, slots=True)
class Lote:
    order: str
    disparador: str
    events: tuple[Event, ...]
    consumo: Mapping[tuple[str, str, Decimal], Decimal]
    taken: Decimal  # the quantity executed (base units or contracts)
    cancelled: bool = False  # an entry cancelled without any execution
    trace: tuple[RoundingEvent, ...] = field(default=())
    motivo: str | None = None  # why something was not executed (above), or None


ENTRADA = "entrada"
_TRIGGER = re.compile(r"^(entrada|(libro|op|vela):[^:\s]+)$")


def disparador_libro(libro: Libro) -> str:
    """The trigger of an attempt that acts with ``libro``: its ``C`` (02 §7.2.5)."""
    return f"libro:{libro.book_id}"


def clave(order: str, disparador: str, number: int) -> str:
    """The ``dedupe_key`` of the n-th event of a lot (F5E2-04): (order, trigger, number)."""
    if not order or ":" in order or not _TRIGGER.match(disparador) or number < 1:
        raise LoteError("a key needs an order, a durable trigger and a number from 1")
    return f"{order}:{disparador}:{number}"


class _Trace:
    def __init__(self) -> None:
        self.items: list[RoundingEvent] = []

    def scale(self, value: Decimal, rounding: str, reason: str) -> Decimal:
        return quantize_scale(
            value, MAX_SCALE, rounding, reason=reason, recorder=self.items.append, publish=False
        )

    def step(self, value: Decimal, step: Decimal, rounding: str, reason: str) -> Decimal:
        return quantize_to_step(
            value, step, rounding, reason=reason, recorder=self.items.append, publish=False
        )


def _q18(value: Decimal, rounding: str) -> Decimal:
    """The same rounding as the trace, without recording it: for the search of a size."""
    return quantize_scale(value, MAX_SCALE, rounding, reason="busqueda", publish=False)


def _available(libro: Libro, side: str, level: Nivel, consumo: Consumo) -> Decimal:
    return level.qty - consumo.get((libro.book_id, side, level.price), ZERO)


def _contratos(libro: Libro, side: str, level: Nivel, consumo: Consumo, futuros: Futuros) -> int:
    """The whole contracts that a level has left: what is taken from it is counted in them."""
    offered = int(level.qty // futuros.por_contrato)
    return offered - int(consumo.get((libro.book_id, side, level.price), ZERO))


def _take(consumo: dict, libro: Libro, side: str, price: Decimal, qty: Decimal) -> None:
    key = (libro.book_id, side, price)
    consumo[key] = consumo.get(key, ZERO) + qty


def _positive(value: Decimal, name: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise LoteError(f"{name} must be a positive decimal")


def _tasa(comision: Comision) -> Decimal:
    rate = comision.rate
    if not isinstance(rate, Decimal) or not rate.is_finite() or not 0 <= rate <= TASA_MAXIMA:
        raise LoteError(f"a taker rate from 0 to {TASA_MAXIMA}")
    return rate


@exact
def umbral(spot: Spot, bid: Decimal) -> Decimal:
    """``u``: the least multiple of the step that meets minBaseOrderSize and minFunds at the
    bid (02 §7.2.5). A residue below it cannot be traded."""
    _positive(spot.step, "step")
    _positive(bid, "bid")
    k_base = Fraction(spot.min_base) / Fraction(spot.step)
    k_funds = Fraction(spot.min_funds) / (Fraction(spot.step) * Fraction(bid))
    k = max(1, -floor(-k_base), -floor(-k_funds))  # the ceilings, at least one step
    return spot.step * k


@exact
def negociable(
    open_qty: Decimal,
    spot: Spot,
    bid: Decimal,
    recorder: Callable[[RoundingEvent], None] | None = None,
) -> Decimal:
    """What is tradeable of ``open_qty``: rounded down to the step, if it reaches ``u``. The
    rounding goes to ``recorder``, if any (the trace of a lot, F5E2A-08)."""
    if open_qty <= 0:
        return ZERO
    s = quantize_to_step(
        open_qty,
        spot.step,
        ROUND_FLOOR,
        reason="cantidad_negociable",
        recorder=recorder,
        publish=False,
    )
    return s if s >= umbral(spot, bid) else ZERO


def _cancel(
    order: str,
    position: str,
    disparador: str,
    at: datetime,
    reserved: Decimal,
    consumo: Consumo,
    motivo: str,
    trace: tuple[RoundingEvent, ...] = (),
) -> Lote:
    """An entry without any execution: its reservation released in a single ``liberacion``,
    with its reason and the roundings that explain it (F5E2A-07), and nothing consumed."""
    event = Liberacion(at, clave(order, disparador, 1), order, position, reserved, True)
    return Lote(order, disparador, (event,), dict(consumo), ZERO, True, trace, motivo)


@exact
def cancelar_entrada(
    order: str, position: str, at: datetime, reserved: Decimal, consumo: Consumo
) -> Lote:
    """An entry without an admissible book at its ``t_x``: cancelled, and its reservation
    released in a single ``liberacion`` (02 §7.2.2)."""
    _positive(reserved, "reserved")
    return _cancel(order, position, ENTRADA, at, reserved, consumo, SIN_LIBRO)


def _close_entry(
    order: str,
    position: str,
    disparador: str,
    at: datetime,
    reserved: Decimal,
    spent: Decimal,
    events: list[Event],
) -> None:
    """The last event of an entry closes its reservation: the release of what was not spent,
    or the last execution with ``final`` if nothing is left."""
    if spent < reserved:
        events.append(
            Liberacion(
                at,
                clave(order, disparador, len(events) + 1),
                order,
                position,
                reserved - spent,
                True,
            )
        )
    else:
        events[-1] = replace(events[-1], final=True)


@exact
def mayor_cantidad_spot(room: Decimal, price: Decimal, step: Decimal, tope: Decimal) -> Decimal:
    """The largest multiple of ``step``, up to ``tope``, whose amount ``Q(q p)`` fits in
    ``room`` (02 §7.2.5, F5E2A-04). ``Q`` rounds half to even at 18 decimals, so
    ``Q(q p) <= room`` exactly when ``q p`` is below ``room`` plus half a unit, or equal to it
    and rounding down; the search never stops at the unrounded quotient."""
    bound = (Fraction(room) + HALF_ULP) / (Fraction(price) * Fraction(step))
    q = min(tope, step * floor(bound))
    if q > 0 and _q18(q * price, ROUND_HALF_EVEN) > room:
        q -= step  # the tie at room plus half a unit, which rounds up
    return q


@exact
def entrada_spot(
    order: str,
    position: str,
    at: datetime,
    libro: Libro,
    consumo: Consumo,
    spot: Spot,
    approved: Decimal,
    reserved: Decimal,
    comision: Comision,
) -> Lote:
    """A Spot buy at market: the asks, level by level, within the approved quantity and the
    reservation. The fee is paid in the base asset and spends no cash (02 §7.2.5).

    Each level takes the largest quantity that fits (``mayor_cantidad_spot``). If the event
    with it would be refused by the ledger (an amount of 0, a fee in base that takes the whole
    quantity, or a net cost of 0), the level is not executed and the attempt ends before it,
    without consuming it: with the taker rates admitted, the ledger would refuse every smaller
    quantity of the level too (F5E2A-02)."""
    _positive(approved, "approved")
    _positive(reserved, "reserved")
    rate = _tasa(comision)
    trace, taken_by = _Trace(), dict(consumo)
    events: list[Event] = []
    taken, spent = ZERO, ZERO
    fin: str | None = SIN_LIQUIDEZ  # unless the loop stops before: the visible levels ran out
    for level in libro.asks:
        avail = trace.step(
            _available(libro, ASK, level, taken_by), spot.step, ROUND_FLOOR, "nivel_al_paso"
        )
        if avail <= 0:
            continue
        tope = min(avail, approved - taken)
        q = mayor_cantidad_spot(reserved - spent, level.price, spot.step, tope)
        if q <= 0:
            fin = SIN_FINANCIACION
            break
        amount = trace.scale(q * level.price, ROUND_HALF_EVEN, "importe_ejecucion")
        fee_base = trace.scale(q * rate, ROUND_CEILING, "comision")
        fee_value = trace.scale(fee_base * level.price, ROUND_HALF_EVEN, "valor_comision_base")
        if amount == 0 or fee_base >= q or amount - fee_value <= 0:
            fin = NO_REPRESENTABLE
            break
        events.append(
            CompraSpot(
                at,
                clave(order, ENTRADA, len(events) + 1),
                order,
                position,
                spot.asset,
                q,
                level.price,
                Fee(fee_base, spot.asset, rate, comision.source, at),
                False,
            )
        )
        _take(taken_by, libro, ASK, level.price, q)
        taken, spent = taken + q, spent + amount
        if taken == approved:
            fin = None
            break
        if q < avail:  # the reservation ends here
            fin = SIN_FINANCIACION
            break
    items = tuple(trace.items)
    if taken == 0:
        return _cancel(order, position, ENTRADA, at, reserved, consumo, fin or SIN_LIQUIDEZ, items)
    below_minimum = taken < spot.min_base or spent < spot.min_funds
    if below_minimum and fin != SIN_LIQUIDEZ:  # not the whole visible depth: cancelled
        return _cancel(order, position, ENTRADA, at, reserved, consumo, BAJO_EL_MINIMO, items)
    _close_entry(order, position, ENTRADA, at, reserved, spent, events)
    return Lote(order, ENTRADA, tuple(events), taken_by, taken, trace=items, motivo=fin)


def _mayor_contratos(tope: int, cabe: Callable[[int], bool]) -> int:
    """The largest ``n`` in ``[0, tope]`` with ``cabe(n)``, for a ``cabe`` true at 0 and that
    only turns false as ``n`` grows (the cost of ``n`` contracts never falls): bisection, with
    at most ``ceil(log2(tope + 1))`` evaluations (F5E2A-09)."""
    lo, hi = 0, tope
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if cabe(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


@exact
def entrada_futuros(
    order: str,
    position: str,
    at: datetime,
    libro: Libro,
    consumo: Consumo,
    futuros: Futuros,
    direction: int,
    approved: int,
    reserved: Decimal,
    comision: Comision,
) -> Lote:
    """A Futures entry at market: whole contracts, each level with its margin Q(n m p), the
    notional the ledger keeps (lambda = 1), and its taker fee in the currency (02 §7.2.5). A margin
    of 0 would be refused by the ledger: the attempt ends before that level."""
    if direction not in (1, -1) or approved < 1:
        raise LoteError("an entry needs a direction and approved contracts")
    _positive(reserved, "reserved")
    rate = _tasa(comision)
    side, levels = (ASK, libro.asks) if direction == 1 else (BID, libro.bids)
    trace, taken_by = _Trace(), dict(consumo)
    events: list[Event] = []
    taken, spent = 0, ZERO
    m = futuros.multiplier
    fin: str | None = SIN_LIQUIDEZ

    def cost(n: int, price: Decimal) -> Decimal:
        return _q18(n * m * price, ROUND_HALF_EVEN) + _q18(n * m * price * rate, ROUND_CEILING)

    for level in levels:
        avail = _contratos(libro, side, level, taken_by, futuros)
        if avail <= 0:
            continue
        room = reserved - spent
        n = _mayor_contratos(
            min(avail, approved - taken), lambda k, p=level.price, r=room: cost(k, p) <= r
        )
        if n <= 0:
            fin = SIN_FINANCIACION
            break
        margin = trace.scale(n * m * level.price, ROUND_HALF_EVEN, "margen_futures")
        fee = trace.scale(n * m * level.price * rate, ROUND_CEILING, "comision")
        if margin == 0:
            fin = NO_REPRESENTABLE
            break
        events.append(
            MargenFutures(
                at,
                clave(order, ENTRADA, len(events) + 1),
                order,
                position,
                futuros.symbol,
                direction,
                m,
                n,
                level.price,
                margin,
                False,
                Fee(fee, MONEDA, rate, comision.source, at),
            )
        )
        _take(taken_by, libro, side, level.price, Decimal(n))
        taken, spent = taken + n, spent + margin + fee
        if taken == approved:
            fin = None
            break
        if n < avail:
            fin = SIN_FINANCIACION
            break
    items = tuple(trace.items)
    if taken == 0:
        return _cancel(order, position, ENTRADA, at, reserved, consumo, fin or SIN_LIQUIDEZ, items)
    _close_entry(order, position, ENTRADA, at, reserved, spent, events)
    return Lote(order, ENTRADA, tuple(events), taken_by, Decimal(taken), trace=items, motivo=fin)


@exact
def salida_spot(
    order: str,
    position: str,
    at: datetime,
    libro: Libro,
    consumo: Consumo,
    spot: Spot,
    open_qty: Decimal,
    comision: Comision,
) -> Lote:
    """A Spot sale of what is tradeable into the bids; with nothing tradeable, a single
    ``cierre_polvo`` at the best bid (02 §7.2.5, F5E2-04). An empty lot waits for a new book.

    A level whose income ``Q(q p)`` is 0 would be refused by the ledger: the attempt ends
    before it, without consuming it, and what is not sold stays pending with the reason
    ``no_representable`` (F5E2A-03); the next attempt is with a new book."""
    _positive(open_qty, "open quantity")
    rate = _tasa(comision)
    if not libro.bids:
        raise LoteError("an exit needs the bids of an admissible book")
    disparador = disparador_libro(libro)
    bid = libro.bids[0].price
    u = umbral(spot, bid)
    trace, taken_by = _Trace(), dict(consumo)
    tradeable = negociable(open_qty, spot, bid, trace.items.append)
    if tradeable == 0:
        event = CierrePolvo(at, clave(order, disparador, 1), position, spot.asset, bid)
        return Lote(order, disparador, (event,), taken_by, ZERO, trace=tuple(trace.items))
    events: list[Event] = []
    sold = ZERO
    fin: str | None = None
    for level in libro.bids:
        avail = trace.step(
            _available(libro, BID, level, taken_by), spot.step, ROUND_FLOOR, "nivel_al_paso"
        )
        q = min(avail, tradeable - sold)
        if q <= 0:
            continue
        income = trace.scale(q * level.price, ROUND_HALF_EVEN, "importe_ejecucion")
        if income == 0:
            fin = NO_REPRESENTABLE
            break
        fee = trace.scale(q * level.price * rate, ROUND_CEILING, "comision")
        events.append(
            VentaSpot(
                at,
                clave(order, disparador, len(events) + 1),
                position,
                spot.asset,
                q,
                level.price,
                Fee(fee, MONEDA, rate, comision.source, at),
                TINY,
                bid,
            )
        )
        _take(taken_by, libro, BID, level.price, q)
        sold += q
        if sold == tradeable:
            break
    if events and sold == tradeable:
        events[-1] = replace(events[-1], min_base=u)  # the residue below u goes to dust
    if fin is None and sold < tradeable:
        fin = SIN_LIQUIDEZ
    return Lote(
        order, disparador, tuple(events), taken_by, sold, trace=tuple(trace.items), motivo=fin
    )


@exact
def salida_futuros(
    order: str,
    position: str,
    at: datetime,
    libro: Libro,
    consumo: Consumo,
    futuros: Futuros,
    direction: int,
    open_contracts: int,
    comision: Comision,
) -> Lote:
    """A Futures close at market, whole contracts, against the other side of the book."""
    if direction not in (1, -1) or open_contracts < 1:
        raise LoteError("a close needs a direction and open contracts")
    rate = _tasa(comision)
    side, levels = (BID, libro.bids) if direction == 1 else (ASK, libro.asks)
    disparador = disparador_libro(libro)
    trace, taken_by = _Trace(), dict(consumo)
    events: list[Event] = []
    closed = 0
    for level in levels:
        n = min(_contratos(libro, side, level, taken_by, futuros), open_contracts - closed)
        if n <= 0:
            continue
        fee = trace.scale(n * futuros.multiplier * level.price * rate, ROUND_CEILING, "comision")
        events.append(
            CierreFutures(
                at,
                clave(order, disparador, len(events) + 1),
                position,
                n,
                level.price,
                Fee(fee, MONEDA, rate, comision.source, at),
            )
        )
        _take(taken_by, libro, side, level.price, Decimal(n))
        closed += n
        if closed == open_contracts:
            break
    return Lote(
        order,
        disparador,
        tuple(events),
        taken_by,
        Decimal(closed),
        trace=tuple(trace.items),
        motivo=SIN_LIQUIDEZ if closed < open_contracts else None,
    )


__all__ = [
    "ASK",
    "BAJO_EL_MINIMO",
    "BID",
    "ENTRADA",
    "NO_REPRESENTABLE",
    "SIN_FINANCIACION",
    "SIN_LIBRO",
    "SIN_LIQUIDEZ",
    "TASA_MAXIMA",
    "TINY",
    "Comision",
    "Consumo",
    "Futuros",
    "Libro",
    "Lote",
    "LoteError",
    "Nivel",
    "Spot",
    "cancelar_entrada",
    "clave",
    "disparador_libro",
    "entrada_futuros",
    "entrada_spot",
    "mayor_cantidad_spot",
    "negociable",
    "salida_futuros",
    "salida_spot",
    "umbral",
]
