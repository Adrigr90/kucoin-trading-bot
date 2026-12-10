"""The book: ``aplicar(libro, evento) -> (asientos, libro)`` (02 §5.8.1, §5.8.3 and §5.8.4).

A pure function, in the accounting context: precision 80 and the trap on ``Inexact``. The
only roundings are the declared ones of §5.8.4, each recorded in its entry.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal
from fractions import Fraction
from types import MappingProxyType

from kbot.core.decimal import (
    MAX_SCALE,
    PRECISION,
    RoundingEvent,
    accounting,
    quantize_scale,
    quantize_to_step,
    quotient,
)
from kbot.ledger import accounts as acc
from kbot.ledger.accounts import NON_NEGATIVE, NON_POSITIVE, RESULT, USDT, Account, Kind
from kbot.ledger.entries import (
    CUENTA,
    RESIDUAL,
    Entry,
    Label,
    Posting,
    Template,
    check_entry,
    of,
)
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
    VentaPolvo,
    VentaSpot,
)

ZERO = Decimal(0)


class LedgerError(ValueError):
    """An event the ledger cannot book: the book stays as it was."""


@dataclass(frozen=True, slots=True)
class FuturesMemory:
    """The memory of an open Futures position (§5.3): not ledger accounts."""

    symbol: str
    direction: int
    multiplier: Decimal
    contracts: int
    notional: Decimal  # K^F_ab


def _frozen(data: Mapping) -> Mapping:
    return MappingProxyType(dict(data))


@dataclass(frozen=True, slots=True)
class Book:
    opened: bool = False
    balances: Mapping[Account, Decimal] = field(default_factory=lambda: _frozen({}))
    closed: frozenset[Account] = frozenset()
    futures: Mapping[str, FuturesMemory] = field(default_factory=lambda: _frozen({}))
    # Res by label (position id, "residual") and by label and UTC day (§5.6).
    res: Mapping[str, Decimal] = field(default_factory=lambda: _frozen({}))
    res_day: Mapping[tuple[str, date], Decimal] = field(default_factory=lambda: _frozen({}))
    dust_origins: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: _frozen({}))

    def balance(self, account: Account) -> Decimal:
        return self.balances.get(account, ZERO)


class _Rounding:
    def __init__(self) -> None:
        self.events: list[RoundingEvent] = []

    def __call__(self, event: RoundingEvent) -> None:
        self.events.append(event)


def _scale(value: Decimal) -> int:
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise LedgerError(f"not a finite decimal: {value}")
    trailing = 0
    for digit in reversed(digits):
        if digit != 0 or trailing == len(digits) - 1:
            break
        trailing += 1
    return max(0, -(exponent + trailing))


def _execution(value: Decimal, reason: str, rounding: _Rounding) -> Decimal:
    """The amount of an execution: exact, or at scale 18 with ROUND_HALF_EVEN (§5.8.4)."""
    if _scale(value) <= MAX_SCALE:
        return value
    return quantize_scale(value, MAX_SCALE, ROUND_HALF_EVEN, reason=reason, recorder=rounding)


def _input(value: Decimal, name: str, *, positive: bool = True) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise LedgerError(f"{name}: not a finite decimal")
    if _scale(value) > MAX_SCALE:
        raise LedgerError(f"{name}: more than {MAX_SCALE} decimals")
    if positive and value <= 0:
        raise LedgerError(f"{name} must be positive")
    return value


def _instant(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise LedgerError("the hour of an event must be aware (UTC)")
    return at.astimezone(UTC)


def cantidades_venta_total(
    q_ab: Decimal, r: Decimal, step: Decimal
) -> tuple[Decimal, Decimal, list[RoundingEvent]]:
    """A total sale with its fee in the base asset (§5.5, RC8): ``q`` down to the step,
    ``f_b = r·q`` up to the step, one step less if they pass ``q_ab``; residue ≥ 0."""
    rounding = _Rounding()
    with accounting():
        _input(q_ab, "q_ab")
        _input(step, "step")
        _input(r, "r", positive=False)
        if r < 0:
            raise LedgerError("r must not be negative")
        exact = Fraction(q_ab) / (1 + Fraction(r)) / Fraction(step)
        multiples = exact.numerator // exact.denominator
        q = step * multiples
        if Fraction(q) != Fraction(q_ab) / (1 + Fraction(r)):
            approximate = Context(prec=PRECISION).divide(q_ab, 1 + r)
            rounding(RoundingEvent("venta_total_cantidad", approximate, q, step, ROUND_FLOOR))
        while True:
            f_b = quantize_to_step(
                r * q, step, ROUND_CEILING, reason="venta_total_comision", recorder=rounding
            )
            if q + f_b <= q_ab:
                break
            q -= step
        if q <= 0:
            raise LedgerError("the total sale leaves no quantity")
        return q, f_b, rounding.events


class _Draft:
    """The postings of one entry while it is built."""

    def __init__(self, template: Template, event: Event) -> None:
        self.template = template
        self.event = event
        self.postings: list[Posting] = []
        self.closes: list[Account] = []
        self.rounding = _Rounding()
        self.origins: tuple[str, ...] = ()
        self.deficit = ZERO

    def add(self, account: Account, amount: Decimal, label: Label) -> None:
        if amount != 0:
            self.postings.append(Posting(account, amount, label))

    def entry(self) -> Entry:
        return Entry(
            template=self.template,
            event_at=_instant(self.event.at),
            dedupe_key=self.event.key,
            request=self.event.request(),
            postings=tuple(self.postings),
            closes=tuple(self.closes),
            rounding=tuple(self.rounding.events),
            origin_positions=self.origins,
            deficit=self.deficit,
        )


def _fee_in(fee: Fee | None, currency: str) -> Decimal:
    if fee is None:
        return ZERO
    if fee.currency != currency:
        raise LedgerError(f"a fee in {fee.currency} cannot be valued here (§5.5, H05)")
    _input(fee.amount, "fee", positive=False)
    if fee.amount < 0:
        raise LedgerError("a fee is never negative")
    _input(fee.rate, "fee rate", positive=False)
    return fee.amount


class _Apply:
    def __init__(self, book: Book) -> None:
        self.book = book
        self.balances = dict(book.balances)
        self.futures = dict(book.futures)
        self.dust_origins = dict(book.dust_origins)
        self.posted: list[Entry] = []

    def bal(self, account: Account) -> Decimal:
        return self.balances.get(account, ZERO)

    # Spot -----------------------------------------------------------------------------

    def compra(self, ev: CompraSpot) -> None:
        d = _Draft(Template.COMPRA_SPOT, ev)
        q, price = _input(ev.q, "q"), _input(ev.price, "price")
        f_b = _fee_in(ev.fee, ev.asset)
        if f_b >= q:
            raise LedgerError("the fee in base takes the whole quantity")
        paid = _execution(q * price, "importe_ejecucion", d.rounding)
        fee_value = _execution(f_b * price, "importe_ejecucion", d.rounding)
        p = of(ev.position)
        d.add(acc.reserved(ev.order), -paid, p)
        d.add(acc.spot_cost(ev.asset, ev.position), paid - fee_value, p)
        d.add(acc.FEES, fee_value, p)
        d.add(acc.mercado(ev.asset), -q, p)
        d.add(acc.spot_qty(ev.asset, ev.position), q - f_b, p)
        d.add(acc.fees_especie(ev.asset), f_b, p)
        if ev.final:
            d.closes.append(acc.reserved(ev.order))
        self.post(d)

    def _sale(
        self, d: _Draft, label: Label, qty: Account, cost: Account, ev: VentaSpot | VentaPolvo
    ) -> Decimal:
        q, price = _input(ev.q, "q"), _input(ev.price, "price")
        f_b = _fee_in(ev.fee, ev.asset)
        q_ab, held_cost = self.bal(qty), self.bal(cost)
        q_s = q + f_b
        if q_s > q_ab:
            raise LedgerError(f"selling {q_s} of {q_ab}")
        if q_s == q_ab:
            c = held_cost  # the exact remainder
        else:
            c = quotient(held_cost * q_s, q_ab, reason="coste_baja", recorder=d.rounding)
        income = _execution(q * price, "importe_ejecucion", d.rounding)
        fee_value = _execution(f_b * price, "importe_ejecucion", d.rounding)
        d.add(acc.CASH_FREE, income, label)
        d.add(cost, -c, label)
        d.add(acc.FEES, fee_value, label)
        d.add(acc.REALIZED_PNL, -(income + fee_value - c), label)
        d.add(qty, -q_s, label)
        d.add(acc.mercado(ev.asset), q, label)
        d.add(acc.fees_especie(ev.asset), f_b, label)
        return q_ab - q_s

    def venta(self, ev: VentaSpot) -> None:
        d = _Draft(Template.VENTA_SPOT, ev)
        qty, cost = acc.spot_qty(ev.asset, ev.position), acc.spot_cost(ev.asset, ev.position)
        residue = self._sale(d, of(ev.position), qty, cost, ev)
        min_base = _input(ev.min_base, "min_base")
        bid = _input(ev.bid, "bid")
        if residue == 0:
            d.closes.extend([cost, qty])
        self.post(d)
        if residue == 0 or residue >= min_base:
            return
        # A residue that cannot be traded: to the residual portfolio, in the same event.
        t = _Draft(Template.TRASPASO_POLVO, ev)
        left = self.bal(cost)
        value = _execution(residue * bid, "importe_ejecucion", t.rounding)
        p = of(ev.position)
        t.add(acc.dust_cost(ev.asset), value, RESIDUAL)
        t.add(cost, -left, p)
        t.add(acc.REALIZED_PNL, -(value - left), p)
        t.add(acc.dust(ev.asset), residue, RESIDUAL)
        t.add(qty, -residue, p)
        t.closes.extend([cost, qty])
        t.origins = (ev.position,)
        self.dust_origins[ev.asset] = (*self.dust_origins.get(ev.asset, ()), ev.position)
        self.post(t)

    def venta_polvo(self, ev: VentaPolvo) -> None:
        d = _Draft(Template.VENTA_POLVO, ev)
        self._sale(d, RESIDUAL, acc.dust(ev.asset), acc.dust_cost(ev.asset), ev)
        d.origins = self.dust_origins.get(ev.asset, ())
        self.post(d)

    # Cash and fees --------------------------------------------------------------------

    def apertura(self, ev: Apertura) -> None:
        if self.book.opened:
            raise LedgerError("the account is already open")
        d = _Draft(Template.APERTURA, ev)
        capital = _input(ev.capital, "capital")
        d.add(acc.CASH_FREE, capital, CUENTA)
        d.add(acc.CAPITAL_INICIAL, -capital, CUENTA)
        self.post(d)

    def reserva(self, ev: Reserva) -> None:
        d = _Draft(Template.RESERVA, ev)
        amount = _input(ev.amount, "amount")
        d.add(acc.CASH_FREE, -amount, of(ev.position))
        d.add(acc.reserved(ev.order), amount, of(ev.position))
        self.post(d)

    def liberacion(self, ev: Liberacion) -> None:
        d = _Draft(Template.LIBERACION, ev)
        amount = _input(ev.amount, "amount")
        d.add(acc.reserved(ev.order), -amount, of(ev.position))
        d.add(acc.CASH_FREE, amount, of(ev.position))
        if ev.final:
            d.closes.append(acc.reserved(ev.order))
        self.post(d)

    def comision(self, ev: Comision) -> None:
        d = _Draft(Template.COMISION, ev)
        amount = _fee_in(ev.fee, USDT)
        if amount == 0:
            raise LedgerError("a fee entry of 0")
        source = acc.reserved(ev.order) if ev.order is not None else acc.CASH_FREE
        d.add(acc.FEES, amount, of(ev.position))
        d.add(source, -amount, of(ev.position))
        if ev.final:
            if ev.order is None:
                raise LedgerError("only a reservation closes")
            d.closes.append(source)
        self.post(d)

    # Futures --------------------------------------------------------------------------

    def margen(self, ev: MargenFutures) -> None:
        d = _Draft(Template.MARGEN_FUTURES, ev)
        if ev.direction not in (1, -1) or ev.contracts <= 0:
            raise LedgerError("a Futures entry needs a direction and contracts")
        m, price = _input(ev.multiplier, "multiplier"), _input(ev.price, "price")
        amount = _input(ev.margin, "margin")
        added = _execution(ev.contracts * m * price, "importe_ejecucion", d.rounding)
        memory = self.futures.get(ev.position)
        if memory is None:
            if acc.margin(ev.position) in self.book.closed:
                raise LedgerError("the position is closed")
            memory = FuturesMemory(ev.symbol, ev.direction, m, 0, ZERO)
        elif (memory.symbol, memory.direction, memory.multiplier) != (ev.symbol, ev.direction, m):
            raise LedgerError("an amplification of another instrument or direction")
        self.futures[ev.position] = replace(
            memory, contracts=memory.contracts + ev.contracts, notional=memory.notional + added
        )
        d.add(acc.reserved(ev.order), -amount, of(ev.position))
        d.add(acc.margin(ev.position), amount, of(ev.position))
        if ev.final:
            d.closes.append(acc.reserved(ev.order))
        self.post(d)

    def _open(self, position: str) -> FuturesMemory:
        memory = self.futures.get(position)
        if memory is None:
            raise LedgerError(f"no open Futures position {position}")
        return memory

    def funding(self, ev: Funding) -> None:
        d = _Draft(Template.FUNDING, ev)
        self._open(ev.position)
        paid = _input(ev.paid, "paid", positive=False)
        if paid == 0:
            raise LedgerError("a funding entry of 0")
        d.add(acc.margin(ev.position), -paid, of(ev.position))
        d.add(acc.FUNDING, paid, of(ev.position))
        self.post(d)

    def cierre(self, ev: CierreFutures) -> None:
        memory = self._open(ev.position)
        if not 0 < ev.contracts <= memory.contracts:
            raise LedgerError(f"closing {ev.contracts} of {memory.contracts}")
        price = _input(ev.price, "price")
        total = ev.contracts == memory.contracts
        margin_account = acc.margin(ev.position)
        held = self.bal(margin_account)
        probe = _Rounding()
        if total:
            k_baja, m_r = memory.notional, held
        else:
            open_contracts = Decimal(memory.contracts)
            k_baja = quotient(
                memory.notional * ev.contracts,
                open_contracts,
                reason="nocional_baja",
                recorder=probe,
            )
            m_r = quotient(
                held * ev.contracts, open_contracts, reason="margen_liberado", recorder=probe
            )
        executed = _execution(ev.contracts * memory.multiplier * price, "importe_ejecucion", probe)
        pi = memory.direction * (executed - k_baja)
        p = of(ev.position)
        if pi >= -m_r:
            d = _Draft(Template.CIERRE_FUTURES, ev)
            d.add(margin_account, -m_r, p)
            d.add(acc.CASH_FREE, m_r + pi, p)
            d.add(acc.REALIZED_PNL, -pi, p)
        else:
            d = _Draft(Template.CIERRE_CON_DEFICIT, ev)
            shortfall = -pi - m_r
            taken = min(self.bal(acc.CASH_FREE), shortfall)
            d.add(acc.REALIZED_PNL, -pi, p)
            d.add(margin_account, -m_r, p)
            d.add(acc.CASH_FREE, -taken, p)
            d.add(acc.DEFICIT, -(shortfall - taken), p)
            d.deficit = shortfall - taken
        d.rounding.events.extend(probe.events)
        if total:
            del self.futures[ev.position]
            d.closes.append(margin_account)
        else:
            self.futures[ev.position] = replace(
                memory, contracts=memory.contracts - ev.contracts, notional=memory.notional - k_baja
            )
        self.post(d)

    def liquidacion(self, ev: Liquidacion) -> None:
        self._open(ev.position)
        d = _Draft(Template.LIQUIDACION, ev)
        rest = self.bal(acc.margin(ev.position))
        d.add(acc.LIQUIDATION_LOSS, rest, of(ev.position))
        d.add(acc.margin(ev.position), -rest, of(ev.position))
        d.closes.append(acc.margin(ev.position))
        del self.futures[ev.position]
        self.post(d)

    # Posting --------------------------------------------------------------------------

    def post(self, draft: _Draft) -> Entry:
        """Check one entry and move the balances: shape, closed accounts, signs, closes."""
        entry = draft.entry()
        check_entry(entry)
        if entry.template is Template.APERTURA:
            if self.book.opened or self.balances:
                raise LedgerError("the opening must be the first entry")
        elif not self.book.opened:
            raise LedgerError("no entry before the opening")
        for posting in entry.postings:
            if posting.account in self.book.closed:
                raise LedgerError(f"{posting.account.key} is closed")
            self.balances[posting.account] = self.bal(posting.account) + posting.amount
        touched = {posting.account for posting in entry.postings}
        for account in touched:
            value = self.bal(account)
            if account.kind in NON_NEGATIVE and value < 0:
                raise LedgerError(f"{account.key} would be negative: {value}")
            if account.kind in NON_POSITIVE and value > 0:
                raise LedgerError(f"{account.key} would be positive: {value}")
            if account.kind in (Kind.SPOT_COST, Kind.SPOT_QTY):
                if account.asset is None or account.position is None:  # by Account itself
                    raise LedgerError(f"{account.key} without asset or position")
                cost = self.bal(acc.spot_cost(account.asset, account.position))
                qty = self.bal(acc.spot_qty(account.asset, account.position))
                if (cost == 0) != (qty == 0):
                    raise LedgerError(f"spot_cost {cost} with spot_qty {qty} in {account.position}")
        for account in entry.closes:
            if self.bal(account) != 0:
                raise LedgerError(f"closing {account.key} with {self.bal(account)}")
        self.book = replace(
            self.book,
            opened=True,
            balances=_frozen(self.balances),
            closed=self.book.closed | frozenset(entry.closes),
            futures=_frozen(self.futures),
            res=_frozen(_add_res(self.book.res, entry)),
            res_day=_frozen(_add_res_day(self.book.res_day, entry)),
            dust_origins=_frozen(self.dust_origins),
        )
        self.posted.append(entry)
        return entry


def _res_parts(entry: Entry) -> dict[str, Decimal]:
    parts: dict[str, Decimal] = {}
    for posting in entry.postings:
        if posting.account.kind in RESULT:
            parts[posting.label.text] = parts.get(posting.label.text, ZERO) - posting.amount
    return parts


def _add_res(res: Mapping[str, Decimal], entry: Entry) -> dict[str, Decimal]:
    out = dict(res)
    for label, value in _res_parts(entry).items():
        out[label] = out.get(label, ZERO) + value
    return out


def _add_res_day(
    res_day: Mapping[tuple[str, date], Decimal], entry: Entry
) -> dict[tuple[str, date], Decimal]:
    out = dict(res_day)
    day = entry.event_at.astimezone(UTC).date()
    for label, value in _res_parts(entry).items():
        out[(label, day)] = out.get((label, day), ZERO) + value
    return out


_HANDLERS = {
    Apertura: "apertura",
    Reserva: "reserva",
    Liberacion: "liberacion",
    CompraSpot: "compra",
    VentaSpot: "venta",
    Comision: "comision",
    MargenFutures: "margen",
    Funding: "funding",
    CierreFutures: "cierre",
    Liquidacion: "liquidacion",
    VentaPolvo: "venta_polvo",
}


def aplicar(book: Book, event: Event) -> tuple[tuple[Entry, ...], Book]:
    """Book one event: its entries and the next book. On any error the book is unchanged."""
    handler = _HANDLERS.get(type(event))
    if handler is None:
        raise LedgerError(f"no template for {type(event).__name__}")
    with accounting():
        work = _Apply(book)
        getattr(work, handler)(event)
        return tuple(work.posted), work.book
