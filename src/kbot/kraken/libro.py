"""The local book of one contract, from Kraken's ``book`` channel (02 §7.10.5), without I/O.

Kraken sends a snapshot and then the levels that change; each message carries the CRC32 of
the ten best levels of each side after it. The book keeps the text of every price and size:
no number goes through a float.
"""

from __future__ import annotations

from bisect import bisect_left, insort
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Any
from zlib import crc32

NIVELES_SUMA = 10  # the levels of each side that Kraken's checksum covers

Nivel = list[str]  # [price, size], as text


class LibroError(ValueError):
    """A message that cannot be applied: the book is no longer known."""


def texto(value: object) -> str:
    """A number as Kraken wrote it, never in exponent form."""
    if not isinstance(value, str):
        raise LibroError(f"not the text of a number: {value!r}")
    if "e" in value or "E" in value:
        try:
            return format(Decimal(value), "f")
        except InvalidOperation:
            raise LibroError(f"not a number: {value!r}") from None
    return value


def _numero(value: str) -> Decimal:
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise LibroError(f"not a number: {value!r}") from None
    if not number.is_finite():
        raise LibroError(f"not finite: {value!r}")
    return number


def positivo(value: object) -> str:
    """The text of a price or of a size, which are finite and above zero."""
    text = texto(value)
    if _numero(text) <= 0:
        raise LibroError(f"not above zero: {value!r}")
    return text


def finito(value: object) -> str:
    """The text of a finite number, of any sign."""
    text = texto(value)
    _numero(text)
    return text


class _Lado:
    """One side: the levels by price, and the prices in ascending order."""

    def __init__(self, mejor_alto: bool) -> None:
        self.mejor_alto = mejor_alto  # the bids: the best price is the highest
        self.niveles: dict[Decimal, tuple[str, str]] = {}
        self.precios: list[Decimal] = []

    def pon(self, raw: Any, profundidad: int) -> None:
        if not isinstance(raw, dict):
            raise LibroError("a level is not an object")
        price_text, size_text = texto(raw.get("price")), texto(raw.get("qty"))
        price, size = _numero(price_text), _numero(size_text)
        if price <= 0 or size < 0:
            raise LibroError("a price is not positive, or a size is negative")
        known = price in self.niveles
        if size == 0:
            if known:  # one beyond the depth followed is not known here
                del self.niveles[price]
                del self.precios[bisect_left(self.precios, price)]
            return
        self.niveles[price] = (price_text, size_text)
        if known:
            return
        insort(self.precios, price)
        if len(self.precios) > profundidad:
            # Kraken no longer reports what falls out: kept, it would be a stale level later.
            del self.niveles[self.precios.pop(0 if self.mejor_alto else -1)]

    def mejores(self, n: int) -> list[tuple[str, str]]:
        prices = reversed(self.precios[-n:]) if self.mejor_alto else iter(self.precios[:n])
        return [self.niveles[price] for price in prices]


class LibroLocal:
    """The book of one contract, cut to the depth subscribed."""

    def __init__(self, profundidad: int, decimales_precio: int, decimales_cantidad: int) -> None:
        if profundidad < NIVELES_SUMA:
            raise ValueError("the checksum needs ten levels of each side")
        self.profundidad = profundidad
        self._decimales = (max(decimales_precio, 0), max(decimales_cantidad, 0))
        self._compras, self._ventas = _Lado(True), _Lado(False)

    def empieza(self, bids: object, asks: object) -> None:
        self._compras, self._ventas = _Lado(True), _Lado(False)
        self.aplica(bids, asks)

    def aplica(self, bids: object, asks: object) -> None:
        for lado, levels in ((self._compras, bids), (self._ventas, asks)):
            if not isinstance(levels, list):
                raise LibroError("a side of the book is not a list")
            for level in levels:
                lado.pon(level, self.profundidad)

    def niveles(self, n: int) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """The ``n`` best levels of each side, bids and asks, the best first."""
        return self._compras.mejores(n), self._ventas.mejores(n)

    def suma(self) -> int:
        """Kraken's checksum: asks and then bids, the best first, price and size of each with
        the decimals of the contract, without the point nor the zeros on the left."""
        precio, cantidad = self._decimales
        parts: list[str] = []
        for lado in (self._ventas, self._compras):
            for price, size in lado.mejores(NIVELES_SUMA):
                parts.append(_cifras(price, precio))
                parts.append(_cifras(size, cantidad))
        return crc32("".join(parts).encode())


def _cifras(value: str, decimales: int) -> str:
    whole, _, fraction = value.partition(".")
    if len(fraction) > decimales:
        if fraction[decimales:].strip("0"):
            raise LibroError(f"more decimals than the contract has: {value!r}")
        fraction = fraction[:decimales]
    return (whole + fraction.ljust(decimales, "0")).lstrip("0")


def contiene(levels: Iterable[tuple[str, str]]) -> list[Nivel]:
    """The levels as the recorder takes them: ``[price, size]``."""
    return [[price, size] for price, size in levels]
