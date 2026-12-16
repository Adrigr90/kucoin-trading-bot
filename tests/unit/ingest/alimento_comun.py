"""What the tests of the feed (``kbot.ingest.alimento``, rules R) share."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from kbot.ingest.alimento import Alimento, Alta, Libro, Lote, Mark, Operacion, Prueba

T0 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
BTC = ("SPOT", "BTC-USDT")
ETH = ("SPOT", "ETH-USDT")
XBT = ("FUTURES", "XBTUSDTM")
OUT = ("SPOT", "OUT-USDT")  # never in the universe
UNIVERSO = [BTC, ETH, XBT]


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def trade(key: tuple[str, str], s: float, seq: int = 1, price: str = "100") -> Operacion:
    return Operacion(*key, "1", str(seq), price, "1", "buy", at(s))


def book(key: tuple[str, str], s: float, seq: int = 1, depth: int = 5) -> Libro:
    return Libro(*key, depth, at(s), True, seq, at(s), (("100", "1"),), (("101", "1"),))


def bad_book(key: tuple[str, str], s: float, depth: int = 5) -> Libro:
    return Libro(*key, depth, at(s), False, reason="secuencia")


def mark(s: float, value: str = "100") -> Mark:
    return Mark(XBT[1], "1", value, at(s))


def proof(market: str, s: float) -> Prueba:
    return Prueba(market, at(s))


def alta(i: int, key: tuple[str, str], s: float) -> Alta:
    return Alta(i, *key, at(s))


def feed() -> Alimento:
    f = Alimento(T0)
    f.universo(UNIVERSO)
    return f


def both(f: Alimento, s: float) -> None:
    f.frontera("SPOT", at(s))
    f.frontera("FUTURES", at(s))


def write(f: Alimento) -> Lote | None:
    lote = f.lote()
    if lote is not None:
        f.escrito(lote)
    return lote
