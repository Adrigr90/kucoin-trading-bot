"""The chart of accounts of the paper ledger (02 §5.1 and §5.8.2).

Each account kind has a fixed unit and fixed qualifiers. The Spot accounts go by position
(§5.8.2): ``spot_cost:{A}:{pos}`` and ``spot_qty:{A}:{pos}``. A posting is a signed amount,
positive on the debit side; the balance of an account is the sum of its postings.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from kbot.core.instancia import INSTANCE, INSTANCES

# That of every entry of this installation, the same as its base takes (KS5).
MONEDA = INSTANCE.currency
CURRENCIES = frozenset(one.currency for one in INSTANCES.values())


class Kind(StrEnum):
    CASH_FREE = "cash_free"
    CASH_RESERVED = "cash_reserved"
    FUTURES_MARGIN = "futures_margin"
    SPOT_COST = "spot_cost"
    SPOT_QTY = "spot_qty"
    MERCADO = "mercado"
    FEES_ESPECIE = "fees_especie"
    DUST = "dust"
    DUST_COST = "dust_cost"
    CAPITAL_INICIAL = "capital_inicial"
    REALIZED_PNL = "realized_pnl"
    FEES = "fees"
    FUNDING = "funding"
    LIQUIDATION_LOSS = "liquidation_loss"
    DEFICIT_SIMULADO = "deficit_simulado"


# The qualifiers of each kind, in the order of the canonical key.
QUALIFIERS: dict[Kind, tuple[str, ...]] = {
    Kind.CASH_FREE: (),
    Kind.CASH_RESERVED: ("order",),
    Kind.FUTURES_MARGIN: ("position",),
    Kind.SPOT_COST: ("asset", "position"),
    Kind.SPOT_QTY: ("asset", "position"),
    Kind.MERCADO: ("asset",),
    Kind.FEES_ESPECIE: ("asset",),
    Kind.DUST: ("asset",),
    Kind.DUST_COST: ("asset",),
    Kind.CAPITAL_INICIAL: (),
    Kind.REALIZED_PNL: (),
    Kind.FEES: (),
    Kind.FUNDING: (),
    Kind.LIQUIDATION_LOSS: (),
    Kind.DEFICIT_SIMULADO: (),
}

# The only kinds whose unit is the asset A (§5.8.2): so the identity of A is the balance
# by unit of every entry.
ASSET_UNIT = frozenset({Kind.SPOT_QTY, Kind.MERCADO, Kind.FEES_ESPECIE, Kind.DUST})

RESULT = frozenset({Kind.REALIZED_PNL, Kind.FEES, Kind.FUNDING, Kind.LIQUIDATION_LOSS})

# Balances that are never negative (§5.8.2). The deficit, a liability, never has a
# positive balance (its amount is minus its balance).
NON_NEGATIVE = frozenset(
    {
        Kind.CASH_FREE,
        Kind.CASH_RESERVED,
        Kind.SPOT_QTY,
        Kind.SPOT_COST,
        Kind.DUST,
        Kind.DUST_COST,
    }
)
NON_POSITIVE = frozenset({Kind.DEFICIT_SIMULADO})


class AccountError(ValueError):
    """An account key that breaks the chart of accounts."""


@dataclass(frozen=True, slots=True, order=True)
class Account:
    kind: Kind
    asset: str | None = None
    position: str | None = None
    order: str | None = None

    def __post_init__(self) -> None:
        wanted = QUALIFIERS[self.kind]
        for name in ("asset", "position", "order"):
            value = getattr(self, name)
            if (name in wanted) != (value is not None):
                raise AccountError(
                    f"{self.kind}: qualifier {name} {'missing' if value is None else 'not allowed'}"
                )
            if value is not None and (not value or ":" in value):
                raise AccountError(f"{self.kind}: bad {name} {value!r}")
        if self.asset in CURRENCIES:
            raise AccountError(f"{self.asset} is the unit of a ledger, not an asset A")

    @property
    def unit(self) -> str:
        return self.asset if self.kind in ASSET_UNIT and self.asset else MONEDA

    @property
    def key(self) -> str:
        parts = [str(self.kind)] + [getattr(self, name) for name in QUALIFIERS[self.kind]]
        return ":".join(parts)

    @classmethod
    def from_key(cls, key: str) -> Account:
        kind_text, *rest = key.split(":")
        try:
            kind = Kind(kind_text)
        except ValueError as error:
            raise AccountError(f"unknown kind in {key!r}") from error
        names = QUALIFIERS[kind]
        if len(rest) != len(names):
            raise AccountError(f"{key!r}: {kind} takes {len(names)} qualifiers")
        return cls(kind, **dict(zip(names, rest, strict=True)))


CASH_FREE = Account(Kind.CASH_FREE)
CAPITAL_INICIAL = Account(Kind.CAPITAL_INICIAL)
REALIZED_PNL = Account(Kind.REALIZED_PNL)
FEES = Account(Kind.FEES)
FUNDING = Account(Kind.FUNDING)
LIQUIDATION_LOSS = Account(Kind.LIQUIDATION_LOSS)
DEFICIT = Account(Kind.DEFICIT_SIMULADO)


def reserved(order: str) -> Account:
    return Account(Kind.CASH_RESERVED, order=order)


def margin(position: str) -> Account:
    return Account(Kind.FUTURES_MARGIN, position=position)


def spot_cost(asset: str, position: str) -> Account:
    return Account(Kind.SPOT_COST, asset=asset, position=position)


def spot_qty(asset: str, position: str) -> Account:
    return Account(Kind.SPOT_QTY, asset=asset, position=position)


def mercado(asset: str) -> Account:
    return Account(Kind.MERCADO, asset=asset)


def fees_especie(asset: str) -> Account:
    return Account(Kind.FEES_ESPECIE, asset=asset)


def dust(asset: str) -> Account:
    return Account(Kind.DUST, asset=asset)


def dust_cost(asset: str) -> Account:
    return Account(Kind.DUST_COST, asset=asset)
