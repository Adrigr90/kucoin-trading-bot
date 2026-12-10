"""Entries, postings and the closed list of templates (02 §5.4 and §5.8.3).

The template rules are the single source of the shape of an entry: the library checks
every entry against them, and migration 0006 loads the same rules into
``ledger.template_rules`` (a test compares them).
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
from kbot.core.decimal import MAX_SCALE, RoundingEvent, to_canonical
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
        (K.SPOT_COST, _H, True),
        (K.FEES, _D, False),
        (K.REALIZED_PNL, _X, False),
        (K.SPOT_QTY, _H, True),
        (K.MERCADO, _D, True),
        (K.FEES_ESPECIE, _D, False),
    ),
    Template.COMISION: _rules(
        _P, (K.FEES, _D, True), (K.CASH_RESERVED, _H, False), (K.CASH_FREE, _H, False)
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
    Template.LIQUIDACION: _rules(
        _P, (K.LIQUIDATION_LOSS, _X, False), (K.FUTURES_MARGIN, _X, False)
    ),
    Template.TRASPASO_POLVO: (
        *_rules(
            _P,
            (K.SPOT_COST, _H, True),
            (K.REALIZED_PNL, _X, False),
            (K.SPOT_QTY, _H, True),
        ),
        *_rules(_R, (K.DUST_COST, _D, True), (K.DUST, _D, True)),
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


class EntryError(ValueError):
    """An entry that breaks its template or the balance by unit."""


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
class Posting:
    account: Account
    amount: Decimal
    label: Label

    @property
    def unit(self) -> str:
        return self.account.unit


@dataclass(frozen=True, slots=True)
class Entry:
    template: Template
    event_at: datetime
    dedupe_key: str
    request: dict[str, Any]
    postings: tuple[Posting, ...]
    closes: tuple[Account, ...] = ()
    rounding: tuple[RoundingEvent, ...] = ()
    origin_positions: tuple[str, ...] = ()
    deficit: Decimal = field(default=Decimal(0))

    @property
    def request_sha256(self) -> str:
        return hashlib.sha256(jcs.canonicalize(self.request)).hexdigest()

    def record(self) -> dict[str, Any]:
        """The entry as canonical data: what the reconciliation compares byte for byte."""
        return {
            "template": str(self.template),
            "event_at": self.event_at,
            "dedupe_key": self.dedupe_key,
            "request_sha256": self.request_sha256,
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
            "rounding": [
                {
                    "reason": r.reason,
                    "result": to_canonical(r.result),
                    "step": to_canonical(r.step),
                    "rounding": r.rounding,
                }
                for r in self.rounding
            ],
            "origin_positions": list(self.origin_positions),
            "deficit": to_canonical(self.deficit),
        }


def _scale(value: Decimal) -> int:
    exponent = value.normalize().as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else 0


def check_entry(entry: Entry) -> None:
    """The shape of the entry by its template, its labels and its balance by unit."""
    rules = {(r.kind, r.label): r for r in RULES[entry.template]}
    seen: set[tuple[Kind, LabelKind]] = set()
    positions = set()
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
        if posting.label.position is not None:
            positions.add(posting.label.position)
            own = posting.account.position
            if own is not None and own != posting.label.position:
                raise EntryError(f"{posting.account.key} labelled {posting.label.position}")
        totals[posting.unit] += amount
    missing = [
        r.kind for r in RULES[entry.template] if r.required and (r.kind, r.label) not in seen
    ]
    if missing:
        raise EntryError(f"{entry.template}: missing {', '.join(map(str, missing))}")
    if len(positions) > 1:
        raise EntryError(f"{entry.template}: postings of {len(positions)} positions")
    unbalanced = {unit: total for unit, total in totals.items() if total != 0}
    if unbalanced:
        raise EntryError(f"{entry.template}: unbalanced by unit {unbalanced}")
    allowed = CLOSES.get(entry.template, frozenset())
    for account in entry.closes:
        if account.kind not in allowed:
            raise EntryError(f"{entry.template} cannot close {account.key}")
