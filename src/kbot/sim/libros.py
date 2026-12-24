"""The admissible book at t_x, decided only with what is known at t_x (02 §7.2.5, F5E2-01).

It is the last book of the channel with ``disponible_en <= t_x``, if it meets three
conditions: it passed the checks of §3.3 on arrival; no disconnection of its channel known by
``t_x`` happened from its ``disponible_en`` to ``t_x``; and the channel has a proof of life
with ``disponible_en`` in ``[t_x - V, t_x]``. If the last one fails, there is no admissible
book: an older one is never used. The terminal state of the 10 s interval that holds ``t_x``
(§3.5) arrives later and never changes the execution; only the classifier uses it, so it is
not an input here.
"""

from __future__ import annotations

import heapq
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from operator import attrgetter
from typing import Self

from kbot.sim.lote import Libro


class LibrosError(ValueError):
    """Books or proofs out of order."""


@dataclass(frozen=True, slots=True)
class LibroRecibido:
    libro: Libro
    disponible_en: datetime
    comprobado: bool  # it passed the consistency checks of §3.3 on arrival


@dataclass(frozen=True, slots=True)
class Desconexion:
    """A disconnection of the channel: when it happened and when the system knew it."""

    instante: datetime
    disponible_en: datetime


_DISPONIBLE = attrgetter("disponible_en")


class Libros(tuple[LibroRecibido, ...]):
    """Books in the order of their ``disponible_en``, checked once, when they are put together:
    every query looks them up by bisection."""

    __slots__ = ()

    def __new__(cls, items: Iterable[LibroRecibido] = ()) -> Self:
        if type(items) is cls:
            return items
        out = super().__new__(cls, items)
        llegadas = [r.disponible_en for r in out]
        if llegadas != sorted(llegadas):
            raise LibrosError("the books in the order of their disponible_en")
        return out

    def conocido(self, hasta: datetime) -> Libros:
        """Those received by ``hasta``."""
        n = recibidos(self, hasta)
        return self if n == len(self) else Libros(self[:n])


class Pruebas(tuple[datetime, ...]):
    """The proofs of life of a channel, in order, checked once (``Libros``)."""

    __slots__ = ()

    def __new__(cls, items: Iterable[datetime] = ()) -> Self:
        if type(items) is cls:
            return items
        out = super().__new__(cls, items)
        if list(out) != sorted(out):
            raise LibrosError("the proofs in the order of their disponible_en")
        return out

    def conocido(self, hasta: datetime) -> Pruebas:
        """Those that had come by ``hasta``."""
        n = bisect_right(self, hasta)
        return self if n == len(self) else Pruebas(self[:n])


def recibidos(libros: Sequence[LibroRecibido], at: datetime) -> int:
    """How many of the books had been received by ``at``."""
    return bisect_right(libros, at, key=_DISPONIBLE)


def ultimo_libro(libros: Sequence[LibroRecibido], at: datetime) -> LibroRecibido | None:
    """The last book received by ``at``, whatever it is worth."""
    n = recibidos(libros, at)
    return libros[n - 1] if n else None


def libros_vigentes(libros: Sequence[LibroRecibido], at: datetime) -> frozenset[str]:
    """The book still the last one received by ``at``: its consumed liquidity matters."""
    last = ultimo_libro(libros, at)
    return frozenset({last.libro.book_id}) if last is not None else frozenset()


def llegadas(
    libros: Sequence[LibroRecibido], pruebas: Sequence[datetime], desde: datetime
) -> Iterator[datetime]:
    """When a book arrives or a proof of life comes after ``desde``, in order."""
    books = libros[recibidos(libros, desde) :]
    return heapq.merge((r.disponible_en for r in books), pruebas[bisect_right(pruebas, desde) :])


def libro_admisible(
    libros: Sequence[LibroRecibido],
    desconexiones: Sequence[Desconexion],
    pruebas: Sequence[datetime],
    t_x: datetime,
    V: timedelta,
) -> Libro | None:
    """The admissible book at ``t_x``, or None (an entry is then cancelled and an exit waits
    for a new book). ``libros`` and ``pruebas`` come in order (``Libros``, ``Pruebas``)."""
    last = ultimo_libro(libros, t_x)
    if last is None or not last.comprobado:
        return None
    for cut in desconexiones:
        if cut.disponible_en <= t_x and last.disponible_en <= cut.instante <= t_x:
            return None
    n = bisect_right(pruebas, t_x)
    if n == 0 or pruebas[n - 1] < t_x - V:
        return None
    return last.libro


__all__ = [
    "Desconexion",
    "LibroRecibido",
    "Libros",
    "LibrosError",
    "Pruebas",
    "libro_admisible",
    "libros_vigentes",
    "llegadas",
    "recibidos",
    "ultimo_libro",
]
