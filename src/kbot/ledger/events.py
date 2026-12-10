"""The accounting events of the paper ledger, one per template (02 §5.8.1 and §5.8.3).

An event carries every input of its entry, and the hour of the event comes as data
(P-F5-8). Its request is the canonical form of those inputs: the reconciliation rebuilds
the event from it and applies it again (§5.8.7).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

from kbot.core.decimal import from_canonical
from kbot.ledger.accounts import USDT


@dataclass(frozen=True, slots=True)
class Fee:
    """A commission with its currency, rate, source and time (02 §5.5)."""

    amount: Decimal
    currency: str
    rate: Decimal
    source: str
    at: datetime


@dataclass(frozen=True, slots=True)
class Event:
    name: ClassVar[str] = ""
    at: datetime
    key: str

    def request(self) -> dict[str, Any]:
        """The canonical inputs: every field but the idempotency key."""
        data = {"event": self.name}
        for item in dataclasses.fields(self):
            if item.name == "key":
                continue
            value = getattr(self, item.name)
            data[item.name] = dataclasses.asdict(value) if isinstance(value, Fee) else value
        return data


@dataclass(frozen=True, slots=True)
class Apertura(Event):
    name: ClassVar[str] = "apertura"
    capital: Decimal


@dataclass(frozen=True, slots=True)
class Reserva(Event):
    name: ClassVar[str] = "reserva"
    order: str
    position: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Liberacion(Event):
    name: ClassVar[str] = "liberacion"
    order: str
    position: str
    amount: Decimal
    final: bool


@dataclass(frozen=True, slots=True)
class CompraSpot(Event):
    """A Spot buy from its reservation. A fee in the base asset goes here; a fee in USDT
    is a separate ``Comision``."""

    name: ClassVar[str] = "compra_spot"
    order: str
    position: str
    asset: str
    q: Decimal
    price: Decimal
    fee: Fee | None
    final: bool


@dataclass(frozen=True, slots=True)
class VentaSpot(Event):
    """A Spot sale of ``q`` (plus a fee in base). If it leaves a residue below
    ``min_base``, the same event moves it to the residual portfolio at ``bid`` (§5.5.1)."""

    name: ClassVar[str] = "venta_spot"
    position: str
    asset: str
    q: Decimal
    price: Decimal
    fee: Fee | None
    min_base: Decimal
    bid: Decimal


@dataclass(frozen=True, slots=True)
class Comision(Event):
    """A fee in USDT, from a reservation (``order``) or from ``cash_free``."""

    name: ClassVar[str] = "comision"
    position: str
    fee: Fee
    order: str | None
    final: bool


@dataclass(frozen=True, slots=True)
class MargenFutures(Event):
    """The margin of a Futures entry or amplification, from its reservation."""

    name: ClassVar[str] = "margen_futures"
    order: str
    position: str
    symbol: str
    direction: int
    multiplier: Decimal
    contracts: int
    price: Decimal
    margin: Decimal
    final: bool


@dataclass(frozen=True, slots=True)
class Funding(Event):
    """Funding against the isolated margin: ``paid`` > 0 is paid, < 0 is received."""

    name: ClassVar[str] = "funding"
    position: str
    paid: Decimal


@dataclass(frozen=True, slots=True)
class CierreFutures(Event):
    name: ClassVar[str] = "cierre_futures"
    position: str
    contracts: int
    price: Decimal


@dataclass(frozen=True, slots=True)
class Liquidacion(Event):
    name: ClassVar[str] = "liquidacion"
    position: str


@dataclass(frozen=True, slots=True)
class VentaPolvo(Event):
    """The reduce-only sale of the dust of an asset, once it is tradeable (§5.5.1)."""

    name: ClassVar[str] = "venta_polvo"
    asset: str
    q: Decimal
    price: Decimal
    fee: Fee | None


EVENTS: dict[str, type[Event]] = {
    cls.name: cls
    for cls in (
        Apertura,
        Reserva,
        Liberacion,
        CompraSpot,
        VentaSpot,
        Comision,
        MargenFutures,
        Funding,
        CierreFutures,
        Liquidacion,
        VentaPolvo,
    )
}


def _instant(text: str) -> datetime:
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError(f"not an aware instant: {text!r}")
    return moment


def from_request(key: str, data: dict[str, Any]) -> Event:
    """Rebuild an event from its canonical request, as read back from ``ledger.journal``."""
    cls = EVENTS[data["event"]]
    values: dict[str, Any] = {"key": key}
    for item in dataclasses.fields(cls):
        if item.name == "key":
            continue
        raw = data[item.name]
        kind = str(item.type)
        if raw is None:
            values[item.name] = None
        elif "Fee" in kind:
            values[item.name] = Fee(
                amount=from_canonical(raw["amount"]),
                currency=raw["currency"],
                rate=from_canonical(raw["rate"]),
                source=raw["source"],
                at=_instant(raw["at"]),
            )
        elif "Decimal" in kind:
            values[item.name] = from_canonical(raw)
        elif "datetime" in kind:
            values[item.name] = _instant(raw)
        else:
            values[item.name] = raw
    return cls(**values)


__all__ = [
    "EVENTS",
    "USDT",
    "Apertura",
    "CierreFutures",
    "Comision",
    "CompraSpot",
    "Event",
    "Fee",
    "Funding",
    "Liberacion",
    "Liquidacion",
    "MargenFutures",
    "Reserva",
    "VentaPolvo",
    "VentaSpot",
    "from_request",
]
