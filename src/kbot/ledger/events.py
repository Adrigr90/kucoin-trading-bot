"""The accounting events of the paper ledger (02 §5.8.1 and §5.8.3).

An event carries every input of its group of entries; its ``event_id`` and the hour of the
event come as data (P-F5-8). A fee always travels with its execution, never as an event of
its own (F5E1-02). The request is the canonical form of the inputs: the reconciliation
rebuilds the event from it and applies it again (§5.8.7).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar

from kbot.core.decimal import from_canonical
from kbot.ledger.accounts import MONEDA
from kbot.ledger.entries import Context

# The fields that are the identity of the event, not its inputs.
_IDENTITY = ("key", "event_id")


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
    event_id: str = field(default="", kw_only=True)

    def request(self) -> dict[str, Any]:
        """The canonical inputs: every field but the identity of the event."""
        data = {"event": self.name}
        for item in dataclasses.fields(self):
            if item.name in _IDENTITY:
                continue
            value = getattr(self, item.name)
            data[item.name] = dataclasses.asdict(value) if isinstance(value, Fee) else value
        return data

    def context(self) -> Context:
        return Context(
            position=getattr(self, "position", None),
            asset=getattr(self, "asset", None),
            order=getattr(self, "order", None),
        )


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
    """A Spot buy from its reservation, with its fee in the base asset or in USDT."""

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
    """A Spot sale of ``q``, with its fee in base or in USDT. If it leaves a residue below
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
class MargenFutures(Event):
    """The margin of a Futures entry or amplification, and its fee, from its reservation."""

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
    fee: Fee | None = None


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
    fee: Fee | None = None


@dataclass(frozen=True, slots=True)
class Liquidacion(Event):
    name: ClassVar[str] = "liquidacion"
    position: str
    fee: Fee | None = None


@dataclass(frozen=True, slots=True)
class VentaPolvo(Event):
    """The reduce-only sale of the dust of an asset, once it is tradeable (§5.5.1)."""

    name: ClassVar[str] = "venta_polvo"
    asset: str
    q: Decimal
    price: Decimal
    fee: Fee | None


@dataclass(frozen=True, slots=True)
class CierrePolvo(Event):
    """A Spot position with nothing tradeable left: all its open quantity to the residual
    portfolio at ``bid``, without a sale, which closes it (02 §7.2.5, F5E2-04)."""

    name: ClassVar[str] = "cierre_polvo"
    position: str
    asset: str
    bid: Decimal


@dataclass(frozen=True, slots=True)
class Correccion(Event):
    """A corrective entry of a simulated result (02 §7.2.8, F5E2-10).

    Each amount is the difference, with the sign of the postings, of a result account
    between the new branch and what is booked: their sum is ``-delta``, never negative,
    because a correction never improves a result. ``-delta`` comes out of cash_free and the
    rest goes to the deficit. ``result``, ``revision`` and ``base`` tie it to its result.
    """

    name: ClassVar[str] = "correccion"
    position: str
    result: str
    revision: int
    base: int
    realized_pnl: Decimal
    fees: Decimal
    funding: Decimal
    liquidation_loss: Decimal


EVENTS: dict[str, type[Event]] = {
    cls.name: cls
    for cls in (
        Apertura,
        Reserva,
        Liberacion,
        CompraSpot,
        VentaSpot,
        MargenFutures,
        Funding,
        CierreFutures,
        Liquidacion,
        VentaPolvo,
        CierrePolvo,
        Correccion,
    )
}


def _instant(text: object) -> datetime:
    # F5E1A-04: a stored request is read back as JSON; what is not a text is refused here,
    # before it is converted, as a ValueError the reconciliation reports.
    if type(text) is not str:
        raise ValueError(f"not an instant: {text!r}")
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError(f"not an aware instant: {text!r}")
    return moment


def from_request(key: str, event_id: str, data: dict[str, Any]) -> Event:
    """Rebuild an event from its canonical request, as read back from ``ledger.events``."""
    cls = EVENTS[data["event"]]
    values: dict[str, Any] = {"key": key, "event_id": event_id}
    for item in dataclasses.fields(cls):
        if item.name in _IDENTITY:
            continue
        raw = data[item.name]
        kind = str(item.type)
        if raw is None:
            values[item.name] = None
        elif "Fee" in kind:
            if type(raw) is not dict:
                raise ValueError(f"{item.name}: not a fee: {raw!r}")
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
    "MONEDA",
    "Apertura",
    "CierreFutures",
    "CierrePolvo",
    "CompraSpot",
    "Correccion",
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
