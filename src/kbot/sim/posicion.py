"""The economic state of one simulated position and its economic events (02 §7.2.2, §7.2.5 and
§7.2.6).

A position lives in the book of its paper account (``kbot.ledger``), which keeps what is open,
its margin or its cost, and its result. Each economic event applies to the position in its
economic hour and gives the ledger events of its lot; ``kbot.ledger.aplicar`` books them and
checks them. The live orders are kept as data for the residual state; the engine decides them.

Reduce-only, in the economic chronology: an exit takes at most what is open when it applies,
and nothing once the position is closed. An event that needs an input it does not have
(``SinEntrada``) leaves its branch without a result.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
)
from fractions import Fraction
from types import MappingProxyType

from kbot.core.decimal import MAX_SCALE, RoundingEvent, accounting, quantize_scale
from kbot.ledger import accounts as acc
from kbot.ledger.accounts import MONEDA
from kbot.ledger.book import Book, aplicar
from kbot.ledger.entries import EventRecord
from kbot.ledger.events import CierreFutures, Event, Fee, Funding, Liquidacion, VentaSpot
from kbot.sim.lote import (
    Comision,
    Consumo,
    Futuros,
    Libro,
    Lote,
    Spot,
    clave,
    negociable,
    salida_futuros,
    salida_spot,
    umbral,
)

ZERO = Decimal(0)


class PosicionError(ValueError):
    """An event that does not belong to the position or contradicts its state."""


class SinEntrada(LookupError):
    """An execution without one of its mandatory inputs (§7.2.5): its branch has no result."""


@dataclass(frozen=True, slots=True)
class Orden:
    """A live exit order of the position, as data for the residual state (§7.2.6): its state
    since ``desde``, the attempt it is in and, while it waits, the rest it still has to exit
    (F5E2A-13). Two branches whose orders differ in any of them have different futures."""

    id: str
    tipo: str  # stop, objetivo or salida
    estado: str  # supervisado, disparado, colocado, activo, en_cancelacion or pendiente
    precio: Decimal | None = None
    desde: datetime | None = None
    intento: int | None = None
    pendiente: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Posicion:
    id: str
    instrumento: Spot | Futuros
    direccion: int  # +1 long, -1 short; a Spot position is long
    book: Book
    consumo: Consumo = field(default_factory=lambda: MappingProxyType({}))
    funding_hasta: datetime | None = None
    stop_disparado: datetime | None = None  # the tau of the crossing (stop_triggered_at)
    ordenes: tuple[Orden, ...] = ()

    @property
    def spot(self) -> bool:
        return isinstance(self.instrumento, Spot)

    @property
    def abierto(self) -> Decimal:
        """What is open: base units in Spot, contracts in Futures."""
        if isinstance(self.instrumento, Spot):
            return self.book.balance(acc.spot_qty(self.instrumento.asset, self.id))
        memory = self.book.futures.get(self.id)
        return Decimal(memory.contracts) if memory is not None else ZERO

    @property
    def cerrada(self) -> bool:
        return self.abierto == 0

    @property
    def res(self) -> Decimal:
        """``Res_p``: the result of the position in its book (§5.6)."""
        return self.book.res.get(self.id, ZERO)


# The economic events (§7.2.6, «Los sucesos») -----------------------------------------------


@dataclass(frozen=True, slots=True)
class SalidaMercado:
    """The execution of a market exit attempt at ``t_x`` (an ordinary exit or a triggered
    stop), with the admissible book of ``t_x``, or None if there is none."""

    id: str
    instante: datetime
    orden: str
    libro: Libro | None
    comision: Comision | None
    contable: datetime | None = None  # its t_con, the accounting date (F5E2A-10)
    intento: int = 1  # the attempt of the exit order it executes


@dataclass(frozen=True, slots=True)
class Limitada:
    """The target crossed by the last at ``instante`` (its tau, or its minute with candles):
    all that is open at its limit price; ``contable`` is the hour of the ledger event, its
    t_con (F5E2A-10)."""

    id: str
    instante: datetime
    orden: str
    precio: Decimal
    disparador: str  # op:<seq> or vela:<minute>
    comision: Comision | None
    contable: datetime | None = None


@dataclass(frozen=True, slots=True)
class MarkLiquidacion:
    """A released mark at ``instante`` and the ``r^mod`` (MMR of the tier at opening plus
    ``LFR^mod``, §6.3) of the position."""

    id: str
    instante: datetime
    mark: Decimal
    r_mod: Decimal
    contable: datetime | None = None


@dataclass(frozen=True, slots=True)
class FundingTk:
    """The settlement of ``T_k`` with its rate and the mark of ``T_k`` (§7.2.5). ``supuesto``: its
    mark never came, and it is an end of the interval that the index leaves (``index_5``,
    §7.6.5). ``declarada``: its rate never came, and it is the one that the owner declared
    (§7.6.6)."""

    id: str
    instante: datetime
    tasa: Decimal | None
    mark: Decimal | None
    contable: datetime | None = None
    supuesto: bool = False
    declarada: bool = False


@dataclass(frozen=True, slots=True)
class Cancelacion:
    """The effective cancellation of a live order at ``t_d + lambda``."""

    id: str
    instante: datetime
    orden: str


@dataclass(frozen=True, slots=True)
class Memoria:
    """A decision of the system that only changes the memories of the position (§7.2.6,
    F5E2A-13): the state of a live order from ``instante`` (``None``: no longer live), the
    attempt it is in, and with the trigger of the stop, the tau of its crossing. It books
    nothing, and nothing happens once the position is closed.

    Two more, from the bridge (02 §7.4.6): with ``tipo``, a new exit order born in that state
    (a consumed ``cierre``); with ``precio``, a new level of the stop from its consumption,
    which only changes a stop still supervised (a stop already triggered goes on)."""

    id: str
    instante: datetime
    orden: str
    estado: str | None
    intento: int | None = None
    disparo: datetime | None = None
    precio: Decimal | None = None
    tipo: str | None = None


SucesoEconomico = SalidaMercado | Limitada | MarkLiquidacion | FundingTk | Cancelacion | Memoria


@dataclass(frozen=True, slots=True)
class Aplicado:
    posicion: Posicion
    eventos: tuple[Event, ...]
    registros: tuple[EventRecord, ...]
    funding_cero: datetime | None = None  # a T_k settled with 0 and no event (§7.2.5)
    redondeos: tuple[RoundingEvent, ...] = ()  # the simulator's own roundings (§6.9.4)


def contable(event: Event, at: datetime) -> Event:
    """The event at its accounting date, its t_con (02 §7.2.4; F5E2A-10), and its fee with it:
    the ledger books it when it is known. Its economic hour stays in the evidence."""
    fee = getattr(event, "fee", None)
    if isinstance(fee, Fee):
        return replace(event, at=at, fee=replace(fee, at=at))  # type: ignore[call-arg]
    return replace(event, at=at)


def _book(
    posicion: Posicion, events: tuple[Event, ...], at: datetime | None
) -> tuple[Book, tuple[EventRecord, ...], tuple[Event, ...]]:
    if at is not None:
        events = tuple(contable(event, at) for event in events)
    book, records = posicion.book, []
    for event in events:
        # The ids come from F5-E5 (P-F5-8); in a branch, the key stands for it.
        record, book = aplicar(book, replace(event, event_id=f"sim:{event.key}"))
        records.append(record)
    return book, tuple(records), events


def _sin(orden: str, posicion: Posicion) -> tuple[Orden, ...]:
    return tuple(o for o in posicion.ordenes if o.id != orden)


def _q18_half_even(value: Decimal) -> Decimal:
    return quantize_scale(value, MAX_SCALE, ROUND_HALF_EVEN, reason="busqueda", publish=False)


def _q18_up(value: Decimal) -> Decimal:
    return quantize_scale(value, MAX_SCALE, ROUND_CEILING, reason="busqueda", publish=False)


def _salida(posicion: Posicion, suceso: SalidaMercado) -> Lote:
    if suceso.libro is None or suceso.comision is None:
        raise SinEntrada(f"{suceso.id}: no admissible book or no fee at t_x")
    if isinstance(posicion.instrumento, Spot):
        lote = salida_spot(
            suceso.orden,
            posicion.id,
            suceso.instante,
            suceso.libro,
            posicion.consumo,
            posicion.instrumento,
            posicion.abierto,
            suceso.comision,
        )
    else:
        lote = salida_futuros(
            suceso.orden,
            posicion.id,
            suceso.instante,
            suceso.libro,
            posicion.consumo,
            posicion.instrumento,
            posicion.direccion,
            int(posicion.abierto),
            suceso.comision,
        )
    return lote


def aplicar_suceso(posicion: Posicion, suceso: SucesoEconomico) -> Aplicado:
    """Apply one economic event to the position in its economic hour."""
    if isinstance(suceso, Cancelacion):
        return Aplicado(replace(posicion, ordenes=_sin(suceso.orden, posicion)), (), ())
    if posicion.cerrada:
        return Aplicado(posicion, (), ())  # reduce-only: nothing open, nothing happens
    if isinstance(suceso, Memoria):
        return Aplicado(_memoria(posicion, suceso), (), ())
    if isinstance(suceso, SalidaMercado):
        lote = _salida(posicion, suceso)
        book, records, events = _book(posicion, lote.events, suceso.contable)
        moved = replace(posicion, book=book, consumo=MappingProxyType(dict(lote.consumo)))
        if moved.cerrada:
            moved = replace(moved, ordenes=())
        else:
            # What is left waits for a new book: its rest and its attempt (F5E2A-13).
            pending = Memoria(suceso.id, suceso.instante, suceso.orden, "pendiente", suceso.intento)
            moved = _memoria(moved, pending)
        return Aplicado(moved, events, records, redondeos=lote.trace)
    if isinstance(suceso, Limitada):
        return _limitada(posicion, suceso)
    if isinstance(suceso, MarkLiquidacion):
        return _liquidacion(posicion, suceso)
    if isinstance(suceso, FundingTk):
        return _funding(posicion, suceso)
    raise PosicionError(f"unknown event {type(suceso).__name__}")


def _memoria(posicion: Posicion, suceso: Memoria) -> Posicion:
    if suceso.tipo is not None:
        if suceso.estado is None or any(o.id == suceso.orden for o in posicion.ordenes):
            raise PosicionError(f"{suceso.id}: a new order needs a state and a new id")
        nueva = Orden(
            suceso.orden, suceso.tipo, suceso.estado, suceso.precio, suceso.instante, suceso.intento
        )
        return replace(posicion, ordenes=(*posicion.ordenes, nueva))
    ordenes = []
    for orden in posicion.ordenes:
        if orden.id != suceso.orden:
            ordenes.append(orden)
        elif suceso.precio is not None:
            supervised = orden.tipo == "stop" and orden.estado == "supervisado"
            ordenes.append(replace(orden, precio=suceso.precio) if supervised else orden)
        elif suceso.estado is not None:
            ordenes.append(
                replace(
                    orden,
                    estado=suceso.estado,
                    desde=suceso.instante,
                    intento=suceso.intento if suceso.intento is not None else orden.intento,
                    pendiente=posicion.abierto if suceso.estado == "pendiente" else None,
                )
            )
    moved = replace(posicion, ordenes=tuple(ordenes))
    if suceso.disparo is not None:
        moved = replace(moved, stop_disparado=suceso.disparo)
    return moved


def _limitada(posicion: Posicion, suceso: Limitada) -> Aplicado:
    if not any(o.id == suceso.orden for o in posicion.ordenes):
        return Aplicado(posicion, (), ())  # cancelled before its crossing: nothing
    if suceso.comision is None:
        raise SinEntrada(f"{suceso.id}: no fee")
    at = suceso.instante
    key = clave(suceso.orden, suceso.disparador, 1)
    rate, source = suceso.comision.rate, suceso.comision.source
    trace: list[RoundingEvent] = []
    with accounting():
        if isinstance(posicion.instrumento, Spot):
            spot = posicion.instrumento
            q = negociable(posicion.abierto, spot, suceso.precio, trace.append)
            if q == 0:
                return Aplicado(posicion, (), ())  # nothing tradeable at its price
            if _q18_half_even(q * suceso.precio) == 0:
                return Aplicado(posicion, (), ())  # an income of 0, refused by the ledger
            fee = _q18_up(q * suceso.precio * rate)
            event: Event = VentaSpot(
                at,
                key,
                posicion.id,
                spot.asset,
                q,
                suceso.precio,
                Fee(fee, MONEDA, rate, source, at),
                umbral(spot, suceso.precio),
                suceso.precio,
            )
        else:
            n = int(posicion.abierto)
            m = posicion.instrumento.multiplier
            fee = _q18_up(n * m * suceso.precio * rate)
            event = CierreFutures(
                at, key, posicion.id, n, suceso.precio, Fee(fee, MONEDA, rate, source, at)
            )
    book, records, events = _book(posicion, (event,), suceso.contable)
    moved = replace(posicion, book=book)
    if moved.cerrada:
        moved = replace(moved, ordenes=())
    else:
        moved = replace(moved, ordenes=_sin(suceso.orden, moved))
    return Aplicado(moved, events, records, redondeos=tuple(trace))


def liquida(posicion: Posicion, mark: Decimal, r_mod: Decimal) -> bool:
    """The mark reaches the liquidation price of the model (§6.3, ``P_liq(M_act)``): the
    isolated equity ``M + d X (P - P_bar)`` is at most ``X P r^mod``, compared exactly."""
    memory = posicion.book.futures.get(posicion.id)
    if memory is None or memory.contracts == 0:
        return False
    x = Fraction(memory.contracts) * Fraction(memory.multiplier)
    margin = Fraction(posicion.book.balance(acc.margin(posicion.id)))
    p = Fraction(mark)
    equity = margin + memory.direction * (x * p - Fraction(memory.notional))
    return equity <= x * p * Fraction(r_mod)


_PASO = Fraction(1, 10**MAX_SCALE)  # of the amounts of the ledger


def redondeos(contratos: int, cobros: int) -> tuple[Fraction, Fraction]:
    """What the roundings of the ledger can take, at most, from what keeps a contract from its
    liquidation, its margin and its notional together, and what they can give it, with so many
    fundings to come and closings in any number and order (F5E2C-04).

    A funding rounds against the account, by less than a step for all the contracts open. A
    closing that leaves n of them shares the margin and the notional with an error below a step
    in each, so below a step / n for a contract. Each closing takes at least a contract: no n
    comes twice, and 1 + 1/2 + ... + 1/(N - 1) is at most the binary digits of N - 1."""
    cierres = 2 * (contratos - 1).bit_length()
    return _PASO * (cobros + cierres), _PASO * cierres


@dataclass(frozen=True, slots=True)
class Alcance:
    """The marks that can liquidate a Futures position with the fundings still to come, in any
    order: ``puede``, those that do it with the margin that every payment leaves; ``seguro``,
    those that do it even with every receipt. A partial closing keeps the margin and the
    notional of each contract, but for the roundings, which are counted in the margin."""

    direccion: int
    contrato: Fraction  # the multiplier
    nocional: Fraction  # of each contract, at its entry
    r_mod: Fraction
    bajo: Fraction  # the least margin of a contract, and the most
    alto: Fraction

    def _llega(self, mark: Decimal, margen: Fraction) -> bool:
        value = self.contrato * Fraction(mark)
        return margen + self.direccion * (value - self.nocional) <= value * self.r_mod

    def puede(self, mark: Decimal) -> bool:
        return self._llega(mark, self.bajo)

    def seguro(self, mark: Decimal) -> bool:
        return self._llega(mark, self.alto)

    def tope(self) -> Decimal | None:
        """A price that every mark that can liquidate reaches: to discard the rest without
        fractions. None if any mark can."""
        sesgo = 1 - self.direccion * self.r_mod
        if sesgo <= 0:
            return None
        limite = (self.nocional - self.direccion * self.bajo) / (self.contrato * sesgo)
        rounding = ROUND_CEILING if self.direccion == 1 else ROUND_FLOOR
        # Rounded on purpose, always outwards, and in its own context: nothing of the caller's
        # (F5E2C-08). The two integers are exact, whatever their digits.
        ctx = Context(
            prec=40,
            rounding=rounding,
            Emin=-999_999,
            Emax=999_999,
            capitals=1,
            clamp=0,
            flags=[],
            traps=[InvalidOperation, DivisionByZero, Overflow],
        )
        return ctx.divide(Decimal(limite.numerator), Decimal(limite.denominator))


def alcance(posicion: Posicion, r_mod: Decimal, cobros: Iterable[FundingTk]) -> Alcance | None:
    """The reach of the marks with the fundings of ``cobros`` still to come, or None with
    nothing open. A T_k without its rate or its mark says nothing yet."""
    memory = posicion.book.futures.get(posicion.id)
    if memory is None or memory.contracts == 0:
        return None
    pagos = recibos = Fraction(0)
    n = 0
    for cobro in cobros:
        if cobro.tasa is None or cobro.mark is None:
            continue
        paid = (
            memory.direction
            * Fraction(cobro.tasa)
            * Fraction(memory.multiplier)
            * Fraction(cobro.mark)
        )
        pagos, recibos = pagos + max(paid, Fraction(0)), recibos + max(-paid, Fraction(0))
        n += 1
    return cota(posicion, r_mod, pagos, recibos, n)


def cota(
    posicion: Posicion, r_mod: Decimal, pagos: Fraction, recibos: Fraction, cobros: int
) -> Alcance:
    """The reach of an open position with so many fundings to come, that take ``pagos`` from a
    contract and give it ``recibos``, before their roundings."""
    memory = posicion.book.futures[posicion.id]
    contracts = Fraction(memory.contracts)
    margin = Fraction(posicion.book.balance(acc.margin(posicion.id))) / contracts
    quitan, dan = redondeos(memory.contracts, cobros)
    return Alcance(
        memory.direction,
        Fraction(memory.multiplier),
        Fraction(memory.notional) / contracts,
        Fraction(r_mod),
        margin - pagos - quitan,
        margin + recibos + dan,
    )


def _liquidacion(posicion: Posicion, suceso: MarkLiquidacion) -> Aplicado:
    if posicion.spot:
        raise PosicionError("a Spot position has no liquidation")
    if not liquida(posicion, suceso.mark, suceso.r_mod):
        return Aplicado(posicion, (), ())
    event = Liquidacion(suceso.instante, f"{posicion.id}:liquidacion", posicion.id)
    book, records, events = _book(posicion, (event,), suceso.contable)
    return Aplicado(replace(posicion, book=book, ordenes=()), events, records)


def importe_funding(
    posicion: Posicion,
    tasa: Decimal,
    mark: Decimal,
    recorder: Callable[[RoundingEvent], None] | None = None,
) -> tuple[Decimal, Decimal]:
    """The exact funding ``d rate N m mark`` (positive: paid) and its amount at 18 decimals,
    against the account (§7.2.5): a payment rounds up, a receipt toward zero. A rounding that
    changes it goes to ``recorder``, with the exact amount (F5E2A-16)."""
    memory = posicion.book.futures[posicion.id]
    with accounting():
        exact = memory.direction * tasa * memory.contracts * memory.multiplier * mark
        paid = quantize_scale(
            exact, MAX_SCALE, ROUND_CEILING, reason="funding", recorder=recorder, publish=False
        )
        return exact, paid


def _funding(posicion: Posicion, suceso: FundingTk) -> Aplicado:
    if posicion.spot:
        raise PosicionError("a Spot position has no funding")
    if posicion.funding_hasta is not None and suceso.instante <= posicion.funding_hasta:
        return Aplicado(posicion, (), ())  # each T_k once (C25)
    if suceso.tasa is None or suceso.mark is None:
        raise SinEntrada(f"{suceso.id}: no rate or no mark at T_k")
    trace: list[RoundingEvent] = []
    _, paid = importe_funding(posicion, suceso.tasa, suceso.mark, trace.append)
    moved = replace(posicion, funding_hasta=suceso.instante)
    if paid == 0:
        # No event, but its rounding to 0 is in the evidence, in its order (F5E2A-16).
        return Aplicado(moved, (), (), funding_cero=suceso.instante, redondeos=tuple(trace))
    stamp = suceso.instante.strftime("%Y%m%dT%H%M%SZ")
    event = Funding(suceso.instante, f"{posicion.id}:funding:{stamp}", posicion.id, paid)
    book, records, events = _book(posicion, (event,), suceso.contable)
    return Aplicado(replace(moved, book=book), events, records, redondeos=tuple(trace))


# The residual state (§7.2.6) ----------------------------------------------------------------

_FREE = acc.RESULT | {acc.Kind.CASH_FREE, acc.Kind.DEFICIT_SIMULADO}


def estado_residual(
    posicion: Posicion, vigentes: frozenset[str], salvo_margen: bool = False
) -> tuple:
    """Everything two branches must share to have the same residual state: the book but its
    result accounts, ``cash_free`` and ``deficit_simulado``; while open, the memories and the
    live orders; and the liquidity consumed of the books still the last admissible
    (``vigentes``). It may differ only in what it leaves out: with ``salvo_margen``, the margin too,
    which a funding changes (§7.6.5)."""
    book = posicion.book
    out = {*_FREE, acc.Kind.FUTURES_MARGIN} if salvo_margen else _FREE
    balances = tuple(
        sorted(
            ((a.key, v) for a, v in book.balances.items() if a.kind not in out and v != 0),
        )
    )
    futures = tuple(sorted((k, v) for k, v in book.futures.items()))
    origins = tuple(sorted(book.dust_origins.items()))
    consumo = tuple(
        sorted((k, v) for k, v in posicion.consumo.items() if k[0] in vigentes and v != 0)
    )
    base = (balances, tuple(sorted(a.key for a in book.closed)), futures, origins, consumo)
    if posicion.cerrada:
        return base
    memories = (posicion.funding_hasta, posicion.stop_disparado)
    return (*base, memories, tuple(sorted(posicion.ordenes, key=lambda o: o.id)))


__all__ = [
    "Alcance",
    "Aplicado",
    "Cancelacion",
    "FundingTk",
    "Limitada",
    "MarkLiquidacion",
    "Memoria",
    "Orden",
    "Posicion",
    "PosicionError",
    "SalidaMercado",
    "SinEntrada",
    "SucesoEconomico",
    "alcance",
    "aplicar_suceso",
    "contable",
    "estado_residual",
    "importe_funding",
    "liquida",
]
