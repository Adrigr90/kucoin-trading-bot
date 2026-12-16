"""Entries, postings, their context and the closed list of templates (02 §5.8.2, §5.8.3).

The template rules are the single source of the shape of an entry: the library checks
every entry against them, and migration 0006 loads the same rules into
``ledger.template_rules`` (a test compares them).

The unit of booking is the event (F5E1-04): one event gives an ordered group of entries,
each identified by (``event_id``, ordinal), and the canonical request and its hash belong
to the event, not to each entry.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from kbot.core import jcs
from kbot.core.decimal import MAX_SCALE, accounting, to_canonical
from kbot.ledger.accounts import Account, Kind


class Template(StrEnum):
    APERTURA = "apertura"
    RESERVA = "reserva"
    LIBERACION = "liberacion"
    COMPRA_SPOT = "compra_spot"
    VENTA_SPOT = "venta_spot"
    COMISION = "comision"
    MARGEN_FUTURES = "margen_futures"
    FUNDING = "funding"
    CIERRE_FUTURES = "cierre_futures"
    CIERRE_CON_DEFICIT = "cierre_con_deficit"
    LIQUIDACION = "liquidacion"
    TRASPASO_POLVO = "traspaso_polvo"
    VENTA_POLVO = "venta_polvo"
    CORRECCION = "correccion"


class LabelKind(StrEnum):
    POSICION = "posicion"
    CUENTA = "cuenta"
    RESIDUAL = "residual"


class Sign(StrEnum):
    DEBE = "+"
    HABER = "-"
    CUALQUIERA = "±"


@dataclass(frozen=True, slots=True)
class Rule:
    kind: Kind
    sign: Sign
    required: bool
    label: LabelKind


def _rules(label: LabelKind, *items: tuple[Kind, Sign, bool]) -> tuple[Rule, ...]:
    return tuple(Rule(kind, sign, required, label) for kind, sign, required in items)


_P, _C, _R = LabelKind.POSICION, LabelKind.CUENTA, LabelKind.RESIDUAL
_D, _H, _X = Sign.DEBE, Sign.HABER, Sign.CUALQUIERA
K = Kind

RULES: dict[Template, tuple[Rule, ...]] = {
    Template.APERTURA: _rules(_C, (K.CASH_FREE, _D, True), (K.CAPITAL_INICIAL, _H, True)),
    Template.RESERVA: _rules(_P, (K.CASH_FREE, _H, True), (K.CASH_RESERVED, _D, True)),
    Template.LIBERACION: _rules(_P, (K.CASH_RESERVED, _H, True), (K.CASH_FREE, _D, True)),
    Template.COMPRA_SPOT: _rules(
        _P,
        (K.CASH_RESERVED, _H, True),
        (K.SPOT_COST, _D, True),
        (K.FEES, _D, False),
        (K.MERCADO, _H, True),
        (K.SPOT_QTY, _D, True),
        (K.FEES_ESPECIE, _D, False),
    ),
    Template.VENTA_SPOT: _rules(
        _P,
        (K.CASH_FREE, _D, True),
        (K.SPOT_COST, _H, False),  # F5E1A-01: a partial sale may take off a cost of 0
        (K.FEES, _D, False),
        (K.REALIZED_PNL, _X, False),
        (K.SPOT_QTY, _H, True),
        (K.MERCADO, _D, True),
        (K.FEES_ESPECIE, _D, False),
    ),
    # A fee in USDT, in the event of its execution: from the reservation of an entry, or
    # from cash_free with the rest to the deficit for an exit (F5E1-02). Residual for the
    # sale of dust. The balance by unit forces the debit to ``fees``.
    Template.COMISION: (
        *_rules(
            _P,
            (K.FEES, _D, False),
            (K.CASH_RESERVED, _H, False),
            (K.CASH_FREE, _H, False),
            (K.DEFICIT_SIMULADO, _H, False),
        ),
        *_rules(_R, (K.FEES, _D, False), (K.CASH_FREE, _H, False), (K.DEFICIT_SIMULADO, _H, False)),
    ),
    Template.MARGEN_FUTURES: _rules(_P, (K.CASH_RESERVED, _H, True), (K.FUTURES_MARGIN, _D, True)),
    Template.FUNDING: _rules(_P, (K.FUTURES_MARGIN, _X, True), (K.FUNDING, _X, True)),
    Template.CIERRE_FUTURES: _rules(
        _P,
        (K.FUTURES_MARGIN, _X, False),
        (K.CASH_FREE, _D, False),
        (K.REALIZED_PNL, _X, False),
    ),
    Template.CIERRE_CON_DEFICIT: _rules(
        _P,
        (K.REALIZED_PNL, _X, False),
        (K.FUTURES_MARGIN, _X, False),
        (K.CASH_FREE, _H, False),
        (K.DEFICIT_SIMULADO, _H, False),
    ),
    # M_rest >= 0: the loss of the margin; M_rest < 0: the debt paid from cash_free and the
    # rest to the deficit, without a result (F5E1-03).
    Template.LIQUIDACION: _rules(
        _P,
        (K.LIQUIDATION_LOSS, _D, False),
        (K.FUTURES_MARGIN, _X, False),
        (K.CASH_FREE, _H, False),
        (K.DEFICIT_SIMULADO, _H, False),
    ),
    Template.TRASPASO_POLVO: (
        *_rules(
            _P,
            (K.SPOT_COST, _H, True),
            (K.REALIZED_PNL, _X, False),
            (K.SPOT_QTY, _H, True),
        ),
        *_rules(_R, (K.DUST_COST, _D, False), (K.DUST, _D, True)),
    ),
    Template.VENTA_POLVO: _rules(
        _R,
        (K.CASH_FREE, _D, True),
        (K.DUST_COST, _H, False),
        (K.FEES, _D, False),
        (K.REALIZED_PNL, _X, False),
        (K.DUST, _H, True),
        (K.MERCADO, _D, True),
        (K.FEES_ESPECIE, _D, False),
    ),
    # The difference of each result account between two branches with the same residual
    # state, and what it costs from cash_free, the rest to the deficit (02 §7.2.8). It
    # never touches an account of the position, which may be closed.
    Template.CORRECCION: _rules(
        _P,
        (K.REALIZED_PNL, _X, False),
        (K.FEES, _X, False),
        (K.FUNDING, _X, False),
        (K.LIQUIDATION_LOSS, _X, False),
        (K.CASH_FREE, _H, False),
        (K.DEFICIT_SIMULADO, _H, False),
    ),
}

# The templates that may leave an account closed, and which kinds they may close.
CLOSES: dict[Template, frozenset[Kind]] = {
    Template.LIBERACION: frozenset({K.CASH_RESERVED}),
    Template.COMPRA_SPOT: frozenset({K.CASH_RESERVED}),
    Template.MARGEN_FUTURES: frozenset({K.CASH_RESERVED}),
    Template.COMISION: frozenset({K.CASH_RESERVED}),
    Template.VENTA_SPOT: frozenset({K.SPOT_COST, K.SPOT_QTY}),
    Template.CIERRE_FUTURES: frozenset({K.FUTURES_MARGIN}),
    Template.CIERRE_CON_DEFICIT: frozenset({K.FUTURES_MARGIN}),
    Template.LIQUIDACION: frozenset({K.FUTURES_MARGIN}),
    Template.TRASPASO_POLVO: frozenset({K.SPOT_COST, K.SPOT_QTY}),
}

# The only template whose postings carry two labels: the position and ``residual``.
MIXED_LABELS = frozenset({Template.TRASPASO_POLVO})


class EntryError(ValueError):
    """An entry that breaks its template, its context or the balance by unit."""


@dataclass(frozen=True, slots=True)
class Label:
    kind: LabelKind
    position: str | None = None

    def __post_init__(self) -> None:
        if (self.kind is LabelKind.POSICION) != (self.position is not None):
            raise EntryError(f"label {self.kind} with position {self.position!r}")

    @property
    def text(self) -> str:
        return self.position if self.position is not None else str(self.kind)


CUENTA = Label(LabelKind.CUENTA)
RESIDUAL = Label(LabelKind.RESIDUAL)


def of(position: str) -> Label:
    return Label(LabelKind.POSICION, position)


@dataclass(frozen=True, slots=True)
class Context:
    """The position, asset and reservation of an event, which every entry of it carries
    and every qualifier, label and close must match (F5E1-06)."""

    position: str | None = None
    asset: str | None = None
    order: str | None = None

    def record(self) -> dict[str, str | None]:
        return {"position": self.position, "asset": self.asset, "order": self.order}


@dataclass(frozen=True, slots=True)
class Rounding:
    """One declared quantization (§5.8.4), in the trace form of §6.9.4: ``exact`` is the
    exact decimal text of a product or the exact fraction ``n/d`` of a quotient."""

    reason: str
    exact: str
    result: Decimal
    step: Decimal
    rounding: str

    def record(self) -> dict[str, str]:
        return {
            "reason": self.reason,
            "exact": self.exact,
            "result": to_canonical(self.result),
            "step": to_canonical(self.step),
            "rounding": self.rounding,
        }


@dataclass(frozen=True, slots=True)
class Posting:
    account: Account
    amount: Decimal
    label: Label

    @property
    def unit(self) -> str:
        return self.account.unit


@dataclass(frozen=True, slots=True)
class Entry:
    event_id: str
    ordinal: int
    template: Template
    event_at: datetime
    context: Context
    postings: tuple[Posting, ...]
    closes: tuple[Account, ...] = ()
    rounding: tuple[Rounding, ...] = ()
    origin_positions: tuple[str, ...] = ()
    deficit: Decimal = field(default=Decimal(0))
    incident: bool = False

    def record(self) -> dict[str, Any]:
        """The entry as canonical data: what the reconciliation compares."""
        return {
            "event_id": self.event_id,
            "ordinal": self.ordinal,
            "template": str(self.template),
            "event_at": self.event_at.isoformat(timespec="microseconds"),
            "context": self.context.record(),
            "postings": [
                {
                    "account": p.account.key,
                    "unit": p.unit,
                    "amount": to_canonical(p.amount),
                    "label": p.label.text,
                }
                for p in self.postings
            ],
            "closes": [a.key for a in self.closes],
            "rounding": [r.record() for r in self.rounding],
            "origin_positions": list(self.origin_positions),
            "deficit": to_canonical(self.deficit),
            "incident": self.incident,
        }


def request_sha256(request: dict[str, Any]) -> str:
    return hashlib.sha256(jcs.canonicalize(request)).hexdigest()


@dataclass(frozen=True, slots=True)
class EventRecord:
    """One booked event: its identity, its canonical request and its group of entries."""

    event_id: str
    kind: str
    dedupe_key: str
    request: dict[str, Any]
    context: Context
    entries: tuple[Entry, ...]

    @property
    def request_sha256(self) -> str:
        return request_sha256(self.request)

    def record(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "kind": self.kind,
            "dedupe_key": self.dedupe_key,
            "request_sha256": self.request_sha256,
            "context": self.context.record(),
            "entries": [e.record() for e in self.entries],
        }


def _scale(value: Decimal) -> int:
    """The decimals of a finite value by its digits, without ``normalize``, which rounds to
    the precision of the current context (F5E1A-02)."""
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        return 0
    trailing = 0
    while trailing < len(digits) - 1 and digits[len(digits) - 1 - trailing] == 0:
        trailing += 1
    return max(0, -(exponent + trailing))


def _check_context(entry: Entry, account: Account) -> None:
    ctx = entry.context
    for name, own, expected in (
        ("position", account.position, ctx.position),
        ("asset", account.asset, ctx.asset),
        ("order", account.order, ctx.order),
    ):
        if own is not None and own != expected:
            raise EntryError(f"{entry.template}: {account.key} outside the {name} {expected!r}")


def check_entry(entry: Entry) -> None:
    """The shape of the entry by its template, its context, its labels and its balance, in
    the accounting context whatever the context of the caller (F5E1A-02)."""
    with accounting():
        _check_entry(entry)


def _check_entry(entry: Entry) -> None:
    rules = {(r.kind, r.label): r for r in RULES[entry.template]}
    seen: set[tuple[Kind, LabelKind]] = set()
    labels: set[LabelKind] = set()
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for posting in entry.postings:
        amount = posting.amount
        if not amount.is_finite() or amount == 0:
            raise EntryError(f"{entry.template}: amount {amount} on {posting.account.key}")
        if _scale(amount) > MAX_SCALE:
            raise EntryError(
                f"{entry.template}: more than {MAX_SCALE} decimals on {posting.account.key}"
            )
        rule = rules.get((posting.account.kind, posting.label.kind))
        if rule is None:
            raise EntryError(
                f"{entry.template}: {posting.account.kind} with label"
                f" {posting.label.kind} not allowed"
            )
        if (rule.sign is Sign.DEBE and amount < 0) or (rule.sign is Sign.HABER and amount > 0):
            raise EntryError(f"{entry.template}: wrong sign on {posting.account.key}")
        key = (posting.account.kind, posting.label.kind)
        if key in seen:
            raise EntryError(f"{entry.template}: {posting.account.kind} twice")
        seen.add(key)
        labels.add(posting.label.kind)
        if posting.label.position is not None and posting.label.position != entry.context.position:
            raise EntryError(
                f"{entry.template}: label {posting.label.position} outside the position"
                f" {entry.context.position!r}"
            )
        _check_context(entry, posting.account)
        totals[posting.unit] += amount
    missing = [
        r.kind for r in RULES[entry.template] if r.required and (r.kind, r.label) not in seen
    ]
    if missing:
        raise EntryError(f"{entry.template}: missing {', '.join(map(str, missing))}")
    if len(labels) > 1 and entry.template not in MIXED_LABELS:
        raise EntryError(f"{entry.template}: postings with labels {sorted(labels)}")
    reserved_and_cash = {(K.CASH_FREE, _P), (K.DEFICIT_SIMULADO, _P)} & seen
    if entry.template is Template.COMISION and (K.CASH_RESERVED, _P) in seen and reserved_and_cash:
        raise EntryError("comision: from the reservation and from cash_free at once")
    unbalanced = {unit: total for unit, total in totals.items() if total != 0}
    if unbalanced:
        raise EntryError(f"{entry.template}: unbalanced by unit {unbalanced}")
    allowed = CLOSES.get(entry.template, frozenset())
    for account in entry.closes:
        if account.kind not in allowed:
            raise EntryError(f"{entry.template} cannot close {account.key}")
        _check_context(entry, account)
    if entry.template is Template.TRASPASO_POLVO:
        if entry.origin_positions != (entry.context.position,):
            raise EntryError("traspaso_polvo: the origin is not the position of the entry")
    elif entry.template is not Template.VENTA_POLVO and entry.origin_positions:
        raise EntryError(f"{entry.template}: origin positions outside the residual portfolio")
