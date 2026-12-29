"""A Kraken of the tests: its true book and trades, and the messages it would send.

Written apart from ``kbot.kraken``: it keeps the whole book, sorts it each time and computes
the checksum from numbers, so that an error of the translator is not repeated here."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zlib import crc32

T0 = datetime(2026, 12, 27, 10, 0, tzinfo=UTC)
PRECIO, CANTIDAD = 2, 1  # the decimals of the contract of the tests


def hora(ns: int) -> str:
    whole = T0 + timedelta(seconds=ns // 10**9)
    return f"{whole:%Y-%m-%dT%H:%M:%S}.{ns % 10**9:09d}Z"


def precio(ticks: int) -> str:
    return f"{Decimal(ticks) / 100:.2f}"


def cantidad(steps: int) -> str:
    return f"{Decimal(steps) / 10:.1f}"


@dataclass
class Libro:
    bids: dict[int, int] = field(default_factory=dict)  # price in ticks -> size in steps
    asks: dict[int, int] = field(default_factory=dict)

    def mejores(self, n: int) -> tuple[list[list[str]], list[list[str]]]:
        bids = sorted(self.bids.items(), reverse=True)[:n]
        asks = sorted(self.asks.items())[:n]
        return tuple([[precio(p), cantidad(q)] for p, q in side] for side in (bids, asks))  # type: ignore[return-value]

    def suma(self) -> int:
        asks = sorted(self.asks.items())[:10]
        bids = sorted(self.bids.items(), reverse=True)[:10]
        return crc32("".join(f"{p}{q}" for p, q in asks + bids).encode())


@dataclass
class Kraken:
    """Each change gives the message that Kraken would send for a book cut to ``profundidad``."""

    profundidad: int
    nombre: str = "PF_XBTUSD"
    libro: Libro = field(default_factory=Libro)
    estados: list[tuple[int, Libro]] = field(default_factory=list)  # after each message

    def _visto(self) -> tuple[dict[int, int], dict[int, int]]:
        bids = dict(sorted(self.libro.bids.items(), reverse=True)[: self.profundidad])
        return bids, dict(sorted(self.libro.asks.items())[: self.profundidad])

    def _mensaje(self, kind: str, ns: int, bids: Any, asks: Any) -> dict[str, Any]:
        self.estados.append((ns, Libro(dict(self.libro.bids), dict(self.libro.asks))))
        row = {
            "symbol": self.nombre,
            "bids": [{"price": precio(p), "qty": cantidad(q)} for p, q in bids],
            "asks": [{"price": precio(p), "qty": cantidad(q)} for p, q in asks],
            "checksum": str(self.libro.suma()),
            "timestamp": hora(ns),
        }
        return {"channel": "book", "type": kind, "data": [row]}

    def snapshot(self, ns: int) -> dict[str, Any]:
        bids, asks = self._visto()
        return self._mensaje("snapshot", ns, bids.items(), asks.items())

    def cambia(self, ns: int, compra: bool, ticks: int, steps: int) -> dict[str, Any]:
        before = self._visto()
        side = self.libro.bids if compra else self.libro.asks
        if steps:
            side[ticks] = steps
        else:
            side.pop(ticks, None)
        after = self._visto()
        changes = []
        for old, new in zip(before, after, strict=True):
            level = [(p, q) for p, q in new.items() if old.get(p) != q]
            # what falls out of the depth by an insertion is not reported: only a removal is
            gone = [
                (p, 0)
                for p in old
                if p not in new
                and not (compra and steps and old is before[0])
                and not (not compra and steps and old is before[1])
            ]
            changes.append(gone + level)
        return self._mensaje("update", ns, *changes)


def operacion(
    trade_id: int, ns: int, ticks: int, steps: int, side: str = "buy", nombre: str = "PF_XBTUSD"
) -> dict[str, Any]:
    row = {
        "symbol": nombre,
        "side": side,
        "price": precio(ticks),
        "qty": cantidad(steps),
        "ord_type": "limit",
        "trade_id": str(trade_id),
        "timestamp": hora(ns),
    }
    return {"channel": "trade", "type": "update", "data": [row]}
