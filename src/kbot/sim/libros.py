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

import itertools
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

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


def libro_admisible(
    libros: Sequence[LibroRecibido],
    desconexiones: Sequence[Desconexion],
    pruebas: Sequence[datetime],
    t_x: datetime,
    V: timedelta,
) -> Libro | None:
    """The admissible book at ``t_x``, or None (an entry is then cancelled and an exit waits
    for a new book)."""
    if any(b.disponible_en < a.disponible_en for a, b in itertools.pairwise(libros)):
        raise LibrosError("the books in the order of their disponible_en")
    if any(b < a for a, b in itertools.pairwise(pruebas)):
        raise LibrosError("the proofs in the order of their disponible_en")
    known = [r for r in libros if r.disponible_en <= t_x]
    if not known:
        return None
    last = known[-1]
    if not last.comprobado:
        return None
    for cut in desconexiones:
        if cut.disponible_en <= t_x and last.disponible_en <= cut.instante <= t_x:
            return None
    n = bisect_right(pruebas, t_x)
    if n == 0 or pruebas[n - 1] < t_x - V:
        return None
    return last.libro


__all__ = ["Desconexion", "LibroRecibido", "LibrosError", "libro_admisible"]
