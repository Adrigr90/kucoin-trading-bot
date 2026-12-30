"""The book: ``aplicar(libro, evento) -> (registro, libro)`` (02 §5.8.1, §5.8.3 and §5.8.4).

A pure function, in the accounting context: precision 80 and the trap on ``Inexact``. The
only roundings are the primitives of §5.8.4, each traced in its entry; every derived
amount is an exact sum or difference of them, so every entry balances exactly.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from fractions import Fraction
from types import MappingProxyType

from kbot.core import jcs
from kbot.core.decimal import (
    MAX_SCALE,
    RoundingEvent,
    accounting,
    quantize_scale,
    quantize_to_step,
    quotient,
    to_canonical,
)
from kbot.ledger import accounts as acc
from kbot.ledger.accounts import (
    CURRENCIES,
    MONEDA,
    NON_NEGATIVE,
    NON_POSITIVE,
    RESULT,
    Account,
    Kind,
)
from kbot.ledger.entries import (
    CUENTA,
    RESIDUAL,
    Entry,
    EventRecord,
    Label,
    Posting,
    Rounding,
    Template,
    check_entry,
    of,
)
from kbot.ledger.events import (
    Apertura,
    CierreFutures,
    CierrePolvo,
    CompraSpot,
    Correccion,
    Event,
    Fee,
    Funding,
    Liberacion,
    Liquidacion,
    MargenFutures,
    Reserva,
    VentaPolvo,
    VentaSpot,
    from_request,
)

ZERO = Decimal(0)
STEP_18 = Decimal("1E-18")


class LedgerError(ValueError):
    """An event the ledger cannot book: the book stays as it was."""


@dataclass(frozen=True, slots=True)
class FuturesMemory:
    """The memory of an open Futures position (§5.3, §5.8.4): not ledger accounts."""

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


def exact_text(value: Decimal) -> str:
    """Exact decimal text of a finite value, of any scale, without exponent."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def fraction_text(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


class _Trace:
    def __init__(self) -> None:
        self.items: list[Rounding] = []

    def product(self, value: Decimal, reason: str) -> Decimal:
        """A primitive product at scale 18 with ROUND_HALF_EVEN; the exact value is traced."""
        events: list[RoundingEvent] = []
        result = quantize_scale(
            value, MAX_SCALE, ROUND_HALF_EVEN, reason=reason, recorder=events.append, publish=False
        )
        if events:
            self.items.append(Rounding(reason, exact_text(value), result, STEP_18, ROUND_HALF_EVEN))
        return result

    def cap(self, value: Decimal, result: Decimal, reason: str) -> Decimal:
        """The cap of a partial cost: the quantized value, one step down (F5E1-10)."""
        self.items.append(Rounding(reason, exact_text(value), result, STEP_18, ROUND_FLOOR))
        return result

    def quotient(self, numerator: Decimal, denominator: Decimal, reason: str) -> Decimal:
        """A primitive quotient at scale 18 with ROUND_HALF_EVEN, by exact integers."""
        events: list[RoundingEvent] = []
        result = quotient(
            numerator, denominator, reason=reason, recorder=events.append, publish=False
        )
        if events:
            exact = Fraction(numerator) / Fraction(denominator)
            self.items.append(
                Rounding(reason, fraction_text(exact), result, STEP_18, ROUND_HALF_EVEN)
            )
        return result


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
) -> tuple[Decimal, Decimal, list[Rounding]]:
    """A total sale with its fee in the base asset (§5.5, RC8): ``q`` down to the step,
    ``f_b = r·q`` up to the step, one step less if they pass ``q_ab``; residue ≥ 0."""
    trace: list[Rounding] = []
    with accounting():
        _input(q_ab, "q_ab")
        _input(step, "step")
        _input(r, "r", positive=False)
        if r < 0:
            raise LedgerError("r must not be negative")
        exact = Fraction(q_ab) / (1 + Fraction(r))
        multiples = exact / Fraction(step)
        q = step * (multiples.numerator // multiples.denominator)
        if Fraction(q) != exact:
            trace.append(
                Rounding("venta_total_cantidad", fraction_text(exact), q, step, ROUND_FLOOR)
            )
        floored = q
        while True:
            events: list[RoundingEvent] = []
            f_b = quantize_to_step(
                r * q,
                step,
                ROUND_CEILING,
                reason="venta_total_comision",
                recorder=events.append,
                publish=False,
            )
            if q + f_b <= q_ab:
                break
            q -= step
        if q != floored:  # steps down so that the fee fits (F5E1A-03)
            trace.append(
                Rounding("venta_total_cantidad_tope", exact_text(floored), q, step, ROUND_FLOOR)
            )
        if events:
            trace.append(
                Rounding("venta_total_comision", exact_text(r * q), f_b, step, ROUND_CEILING)
            )
        if q <= 0:
            raise LedgerError("the total sale leaves no quantity")
        return q, f_b, trace


# F5E1A-04: the shape of every field of an event, by its declared type, so that whatever
# aplicar admits can be stored, canonicalized and replayed by the reconciliation.
_IDENTITY = ("key", "event_id")


def _field(name: str, kind: str, value: object) -> None:
    if kind == "Fee | None":
        if value is None:
            return
        if type(value) is not Fee:
            raise LedgerError(f"{name}: not a Fee")
        for part, part_kind in (
            ("amount", "Decimal"),
            ("currency", "str"),
            ("rate", "Decimal"),
            ("source", "str"),
            ("at", "datetime"),
        ):
            _field(f"{name}.{part}", part_kind, getattr(value, part))
    elif kind == "str":
        if type(value) is not str or not value:
            raise LedgerError(f"{name}: not a non-empty text")
    elif kind == "bool":
        if type(value) is not bool:
            raise LedgerError(f"{name}: not a bool")
    elif kind == "int":
        if type(value) is not int or abs(value) > jcs.MAX_SAFE_INTEGER:
            raise LedgerError(f"{name}: not an integer within ±(2**53 - 1)")
    elif kind == "Decimal":
        if type(value) is not Decimal or not value.is_finite():
            raise LedgerError(f"{name}: not a finite decimal")
        try:
            to_canonical(value)
        except ValueError as error:
            raise LedgerError(f"{name}: {error}") from error
    elif kind == "datetime":
        if type(value) is not datetime or value.utcoffset() is None:
            raise LedgerError(f"{name}: not an aware instant")
    else:
        raise LedgerError(f"{name}: a field of type {kind} has no rule")


def _shape(event: Event) -> None:
    for name in _IDENTITY:
        _field(name, "str", getattr(event, name))
    for item in fields(event):
        if item.name not in _IDENTITY:
            _field(item.name, str(item.type), getattr(event, item.name))
    try:
        canonical = json.loads(jcs.canonicalize(event.request()))
        again = from_request(event.key, event.event_id, canonical)
    except (ValueError, TypeError, KeyError) as error:
        raise LedgerError(f"the request of the event is not canonical: {error}") from error
    if again != event:
        raise LedgerError("the event does not come back from its canonical request")


class _Draft:
    """The postings of one entry while it is built."""

    def __init__(self, template: Template) -> None:
        self.template = template
        self.postings: list[Posting] = []
        self.closes: list[Account] = []
        self.trace = _Trace()
        self.origins: tuple[str, ...] = ()
        self.deficit = ZERO
        self.incident = False

    def add(self, account: Account, amount: Decimal, label: Label) -> None:
        if amount != 0:
            self.postings.append(Posting(account, amount, label))


def _fee(fee: Fee | None, allowed: tuple[str, ...]) -> tuple[Decimal, Decimal]:
    """The fee of an execution as (in the base asset, in the currency); ``allowed[0]`` is base."""
    if fee is None:
        return ZERO, ZERO
    if fee.currency not in allowed:
        raise LedgerError(f"a fee in {fee.currency} cannot be valued here (§5.5, H05)")
    _input(fee.amount, "fee", positive=False)
    if fee.amount < 0:
        raise LedgerError("a fee is never negative")
    _input(fee.rate, "fee rate", positive=False)
    if fee.currency == MONEDA:
        return ZERO, fee.amount
    return fee.amount, ZERO


class _Apply:
    def __init__(self, book: Book, event: Event) -> None:
        self.book = book
        self.event = event
        self.context = event.context()
        self.balances = dict(book.balances)
        self.futures = dict(book.futures)
        self.dust_origins = dict(book.dust_origins)
        self.posted: list[Entry] = []

    def bal(self, account: Account) -> Decimal:
        return self.balances.get(account, ZERO)

    # Fees in USDT ---------------------------------------------------------------------

    def entry_fee(self, amount: Decimal, order: str, position: str, final: bool) -> None:
        """The USDT fee of an entry, from its reservation."""
        d = _Draft(Template.COMISION)
        d.add(acc.FEES, amount, of(position))
        d.add(acc.reserved(order), -amount, of(position))
        if final:
            d.closes.append(acc.reserved(order))
        self.post(d)

    def exit_fee(self, amount: Decimal, label: Label) -> None:
        """The USDT fee of an exit: from cash_free, the rest to the deficit (F5E1-02)."""
        d = _Draft(Template.COMISION)
        taken = min(self.bal(acc.CASH_FREE), amount)
        d.add(acc.FEES, amount, label)
        d.add(acc.CASH_FREE, -taken, label)
        d.add(acc.DEFICIT, -(amount - taken), label)
        d.deficit = amount - taken
        self.post(d)

    # Spot -----------------------------------------------------------------------------

    def compra(self, ev: CompraSpot) -> None:
        d = _Draft(Template.COMPRA_SPOT)
        q, price = _input(ev.q, "q"), _input(ev.price, "price")
        if ev.asset in CURRENCIES:
            raise LedgerError(f"a Spot position of {ev.asset}")
        f_b, f_usdt = _fee(ev.fee, (ev.asset, MONEDA))
        if f_b >= q:
            raise LedgerError("the fee in base takes the whole quantity")
        paid = d.trace.product(q * price, "importe_ejecucion")
        if paid == 0:
            raise LedgerError("an execution without an amount")
        fee_value = d.trace.product(f_b * price, "valor_comision_base")
        p = of(ev.position)
        d.add(acc.reserved(ev.order), -paid, p)
        d.add(acc.spot_cost(ev.asset, ev.position), paid - fee_value, p)
        d.add(acc.FEES, fee_value, p)
        d.add(acc.mercado(ev.asset), -q, p)
        d.add(acc.spot_qty(ev.asset, ev.position), q - f_b, p)
        d.add(acc.fees_especie(ev.asset), f_b, p)
        if ev.final and f_usdt == 0:
            d.closes.append(acc.reserved(ev.order))
        self.post(d)
        if f_usdt:
            self.entry_fee(f_usdt, ev.order, ev.position, ev.final)

    def _sale(
        self, d: _Draft, label: Label, qty: Account, cost: Account, ev: VentaSpot | VentaPolvo
    ) -> tuple[Decimal, Decimal]:
        """The sale entry; returns the residue and the fee in USDT."""
        q, price = _input(ev.q, "q"), _input(ev.price, "price")
        f_b, f_usdt = _fee(ev.fee, (ev.asset, MONEDA))
        q_ab, held_cost = self.bal(qty), self.bal(cost)
        q_s = q + f_b
        if q_s > q_ab:
            raise LedgerError(f"selling {q_s} of {q_ab}")
        income = d.trace.product(q * price, "importe_ejecucion")
        if income == 0:
            raise LedgerError("an execution without an amount")
        fee_value = d.trace.product(f_b * price, "valor_comision_base")
        c = held_cost  # the exact remainder of a total sale
        if q_s != q_ab:
            c = d.trace.quotient(held_cost * q_s, q_ab, "coste_baja")
            if c == held_cost and cost.kind is Kind.SPOT_COST:
                c = d.trace.cap(c, held_cost - STEP_18, "coste_baja_tope")
        d.add(acc.CASH_FREE, income, label)
        d.add(cost, -c, label)
        d.add(acc.FEES, fee_value, label)
        d.add(acc.REALIZED_PNL, -(income + fee_value - c), label)
        d.add(qty, -q_s, label)
        d.add(acc.mercado(ev.asset), q, label)
        d.add(acc.fees_especie(ev.asset), f_b, label)
        return q_ab - q_s, f_usdt

    def venta(self, ev: VentaSpot) -> None:
        d = _Draft(Template.VENTA_SPOT)
        qty, cost = acc.spot_qty(ev.asset, ev.position), acc.spot_cost(ev.asset, ev.position)
        min_base = _input(ev.min_base, "min_base")
        bid = _input(ev.bid, "bid")
        residue, f_usdt = self._sale(d, of(ev.position), qty, cost, ev)
        if residue == 0:
            d.closes.extend([cost, qty])
        self.post(d)
        if f_usdt:
            self.exit_fee(f_usdt, of(ev.position))
        if residue == 0 or residue >= min_base:
            return
        # A residue that cannot be traded: to the residual portfolio, in the same event.
        self._to_dust(ev.asset, ev.position, residue, bid)

    def _to_dust(self, asset: str, position: str, residue: Decimal, bid: Decimal) -> None:
        """The ``traspaso_polvo`` of what is left of a position, which closes it (§5.5.1)."""
        qty, cost = acc.spot_qty(asset, position), acc.spot_cost(asset, position)
        t = _Draft(Template.TRASPASO_POLVO)
        left = self.bal(cost)
        value = t.trace.product(residue * bid, "valor_polvo")
        p = of(position)
        t.add(acc.dust_cost(asset), value, RESIDUAL)
        t.add(cost, -left, p)
        t.add(acc.REALIZED_PNL, -(value - left), p)
        t.add(acc.dust(asset), residue, RESIDUAL)
        t.add(qty, -residue, p)
        t.closes.extend([cost, qty])
        t.origins = (position,)
        self.dust_origins[asset] = (*self.dust_origins.get(asset, ()), position)
        self.post(t)

    def cierre_polvo(self, ev: CierrePolvo) -> None:
        """All the open quantity of a Spot position with nothing tradeable, to dust (F5E2-04):
        the simulator decides that nothing is tradeable; the ledger only takes all of it."""
        if ev.asset in CURRENCIES:
            raise LedgerError(f"a Spot position of {ev.asset}")
        bid = _input(ev.bid, "bid")
        qty = acc.spot_qty(ev.asset, ev.position)
        if qty in self.book.closed:
            raise LedgerError("the position is closed")
        held = self.bal(qty)
        if held <= 0:
            raise LedgerError("no open quantity to move to dust")
        self._to_dust(ev.asset, ev.position, held, bid)

    # Corrections ------------------------------------------------------------------------

    def correccion(self, ev: Correccion) -> None:
        """The difference of the result accounts between two branches; ``-delta`` from
        cash_free, the rest to the deficit, as the fee of an exit (02 §7.2.8, F5E2-10)."""
        if ev.base < 1 or ev.revision <= ev.base:
            raise LedgerError("a correction applies a revision after its base")
        diffs = (
            (acc.REALIZED_PNL, _input(ev.realized_pnl, "realized_pnl", positive=False)),
            (acc.FEES, _input(ev.fees, "fees", positive=False)),
            (acc.FUNDING, _input(ev.funding, "funding", positive=False)),
            (acc.LIQUIDATION_LOSS, _input(ev.liquidation_loss, "liquidation_loss", positive=False)),
        )
        if all(value == 0 for _, value in diffs):
            raise LedgerError("a correction without any difference")
        owed = sum((value for _, value in diffs), ZERO)
        if owed < 0:
            raise LedgerError("a correction never improves a result")
        d = _Draft(Template.CORRECCION)
        p = of(ev.position)
        for account, value in diffs:
            d.add(account, value, p)
        taken = min(self.bal(acc.CASH_FREE), owed)
        d.add(acc.CASH_FREE, -taken, p)
        d.add(acc.DEFICIT, -(owed - taken), p)
        d.deficit = owed - taken
        self.post(d)

    def venta_polvo(self, ev: VentaPolvo) -> None:
        d = _Draft(Template.VENTA_POLVO)
        _, f_usdt = self._sale(d, RESIDUAL, acc.dust(ev.asset), acc.dust_cost(ev.asset), ev)
        d.origins = self.dust_origins.get(ev.asset, ())
        self.post(d)
        if f_usdt:
            self.exit_fee(f_usdt, RESIDUAL)

    # Cash -----------------------------------------------------------------------------

    def apertura(self, ev: Apertura) -> None:
        if self.book.opened:
            raise LedgerError("the account is already open")
        d = _Draft(Template.APERTURA)
        capital = _input(ev.capital, "capital")
        d.add(acc.CASH_FREE, capital, CUENTA)
        d.add(acc.CAPITAL_INICIAL, -capital, CUENTA)
        self.post(d)

    def reserva(self, ev: Reserva) -> None:
        d = _Draft(Template.RESERVA)
        amount = _input(ev.amount, "amount")
        d.add(acc.CASH_FREE, -amount, of(ev.position))
        d.add(acc.reserved(ev.order), amount, of(ev.position))
        self.post(d)

    def liberacion(self, ev: Liberacion) -> None:
        d = _Draft(Template.LIBERACION)
        amount = _input(ev.amount, "amount")
        d.add(acc.reserved(ev.order), -amount, of(ev.position))
        d.add(acc.CASH_FREE, amount, of(ev.position))
        if ev.final:
            d.closes.append(acc.reserved(ev.order))
        self.post(d)

    # Futures --------------------------------------------------------------------------

    def margen(self, ev: MargenFutures) -> None:
        d = _Draft(Template.MARGEN_FUTURES)
        if ev.direction not in (1, -1) or ev.contracts <= 0:
            raise LedgerError("a Futures entry needs a direction and contracts")
        m, price = _input(ev.multiplier, "multiplier"), _input(ev.price, "price")
        amount = _input(ev.margin, "margin")
        _, f_usdt = _fee(ev.fee, (MONEDA,))
        added = d.trace.product(ev.contracts * m * price, "nocional_ejecucion")
        if added == 0:
            raise LedgerError("a Futures execution without a notional (F5E1-13)")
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
        if ev.final and f_usdt == 0:
            d.closes.append(acc.reserved(ev.order))
        self.post(d)
        if f_usdt:
            self.entry_fee(f_usdt, ev.order, ev.position, ev.final)

    def _open(self, position: str) -> FuturesMemory:
        memory = self.futures.get(position)
        if memory is None:
            raise LedgerError(f"no open Futures position {position}")
        return memory

    def funding(self, ev: Funding) -> None:
        d = _Draft(Template.FUNDING)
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
        _, f_usdt = _fee(ev.fee, (MONEDA,))
        total = ev.contracts == memory.contracts
        margin_account = acc.margin(ev.position)
        held = self.bal(margin_account)
        trace = _Trace()
        executed = trace.product(ev.contracts * memory.multiplier * price, "nocional_ejecucion")
        if total:
            k_baja, m_r = memory.notional, held
        else:
            open_contracts = Decimal(memory.contracts)
            k_baja = trace.quotient(memory.notional * ev.contracts, open_contracts, "nocional_baja")
            if k_baja == memory.notional:  # contracts stay: keep a notional (F5E1-13)
                k_baja = trace.cap(k_baja, memory.notional - STEP_18, "nocional_baja_tope")
            m_r = trace.quotient(held * ev.contracts, open_contracts, "margen_liberado")
        pi = memory.direction * (executed - k_baja)
        p = of(ev.position)
        if pi >= -m_r:
            d = _Draft(Template.CIERRE_FUTURES)
            d.add(margin_account, -m_r, p)
            d.add(acc.CASH_FREE, m_r + pi, p)
            d.add(acc.REALIZED_PNL, -pi, p)
        else:
            d = _Draft(Template.CIERRE_CON_DEFICIT)
            shortfall = -pi - m_r
            taken = min(self.bal(acc.CASH_FREE), shortfall)
            d.add(acc.REALIZED_PNL, -pi, p)
            d.add(margin_account, -m_r, p)
            d.add(acc.CASH_FREE, -taken, p)
            d.add(acc.DEFICIT, -(shortfall - taken), p)
            d.deficit = shortfall - taken
        d.trace = trace
        if total:
            del self.futures[ev.position]
            d.closes.append(margin_account)
        else:
            self.futures[ev.position] = replace(
                memory, contracts=memory.contracts - ev.contracts, notional=memory.notional - k_baja
            )
        self.post(d)
        if f_usdt:
            self.exit_fee(f_usdt, p)

    def liquidacion(self, ev: Liquidacion) -> None:
        self._open(ev.position)
        _, f_usdt = _fee(ev.fee, (MONEDA,))
        d = _Draft(Template.LIQUIDACION)
        margin_account = acc.margin(ev.position)
        rest = self.bal(margin_account)
        p = of(ev.position)
        if rest >= 0:
            d.add(acc.LIQUIDATION_LOSS, rest, p)
            d.add(margin_account, -rest, p)
        else:
            # The funding already in Res that the position owes: paid, never forgiven.
            owed = -rest
            taken = min(self.bal(acc.CASH_FREE), owed)
            d.add(margin_account, owed, p)
            d.add(acc.CASH_FREE, -taken, p)
            d.add(acc.DEFICIT, -(owed - taken), p)
            d.deficit = owed - taken
            d.incident = True  # also when cash pays it all (F5E1-03)
        d.closes.append(margin_account)
        del self.futures[ev.position]
        self.post(d)
        if f_usdt:
            self.exit_fee(f_usdt, p)

    # Posting --------------------------------------------------------------------------

    def post(self, draft: _Draft) -> Entry:
        """Check one entry and move the balances: shape, closed accounts, signs, closes."""
        entry = Entry(
            event_id=self.event.event_id,
            ordinal=len(self.posted),
            template=draft.template,
            event_at=_instant(self.event.at),
            context=self.context,
            postings=tuple(draft.postings),
            closes=tuple(draft.closes),
            rounding=tuple(draft.trace.items),
            origin_positions=draft.origins,
            deficit=draft.deficit,
            incident=(
                draft.incident or draft.template is Template.CIERRE_CON_DEFICIT or draft.deficit > 0
            ),
        )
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
            if account in self.book.closed:
                raise LedgerError(f"{account.key} is already closed")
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
    MargenFutures: "margen",
    Funding: "funding",
    CierreFutures: "cierre",
    Liquidacion: "liquidacion",
    VentaPolvo: "venta_polvo",
    CierrePolvo: "cierre_polvo",
    Correccion: "correccion",
}


def aplicar(book: Book, event: Event) -> tuple[EventRecord, Book]:
    """Book one event: its whole group of entries and the next book, or nothing at all."""
    handler = _HANDLERS.get(type(event))
    if handler is None:
        raise LedgerError(f"no template for {type(event).__name__}")
    _shape(event)
    with accounting():
        work = _Apply(book, event)
        getattr(work, handler)(event)
        record = EventRecord(
            event_id=event.event_id,
            kind=event.name,
            dedupe_key=event.key,
            request=event.request(),
            context=work.context,
            entries=tuple(work.posted),
        )
        try:
            jcs.canonicalize(record.record())
        except ValueError as error:
            raise LedgerError(f"the record of the event is not canonical: {error}") from error
        return record, work.book
