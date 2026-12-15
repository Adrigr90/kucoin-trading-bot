"""The decisions of the order life cycle that depend only on released data (02 §7.2.2,
§7.2.4 and §7.2.5): when a stop triggers, when the target is crossed, and which book each
exit attempt uses.

* **The stop** is crossed when ``d (P - P_s) <= 0`` (§6.4.1). Its supervision starts when
  the system knows the entry (``t_con``): it looks first at the last ``last`` released by
  then, and triggers at that instant if it is already crossed; afterwards, at the release of
  the first operation that crosses it. ``stop_triggered_at`` is the tau of that operation.
* **The target** (a limit order) is crossed only strictly: an operation above its price when
  selling, below when buying, with ``tau >= t_act``. Touching it is not enough.
* **An exit attempt** acts at ``t_x`` with the admissible book of ``t_x``. Without one, or
  without liquidity left in it, the exit waits for a new book: its next attempt is at the
  first ``t`` with a new admissible book, plus lambda. A book is new if no attempt of the
  order used it before.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from kbot.sim.libros import Desconexion, LibroRecibido, libro_admisible
from kbot.sim.lote import Libro


class OrdenesError(ValueError):
    """Inputs the life cycle cannot use."""


@dataclass(frozen=True, slots=True)
class Operacion:
    """One operation of the last, as released: its tau, price and sequence, and when the
    system had it (``disponible_en``) and released it (``t_lib``, §7.2.3)."""

    tau: datetime
    precio: Decimal
    secuencia: int
    disponible_en: datetime
    t_lib: datetime


@dataclass(frozen=True, slots=True)
class Disparo:
    """A stop trigger: the operation that crosses it and the instant the system knows it."""

    operacion: Operacion
    instante: datetime  # its t_lib, or the start of the supervision if later

    @property
    def cruce(self) -> datetime:
        return self.operacion.tau  # stop_triggered_at


def stop_atravesado(direccion: int, stop: Decimal, precio: Decimal) -> bool:
    if direccion not in (1, -1):
        raise OrdenesError("a direction is +1 or -1")
    return precio <= stop if direccion == 1 else precio >= stop  # exact, in any context


def objetivo_atravesado(direccion: int, objetivo: Decimal, precio: Decimal) -> bool:
    """A long sells its target: crossed by a price strictly above it; a short, below."""
    if direccion not in (1, -1):
        raise OrdenesError("a direction is +1 or -1")
    return precio > objetivo if direccion == 1 else precio < objetivo


def _released(operaciones: Sequence[Operacion]) -> list[Operacion]:
    return sorted(operaciones, key=lambda o: (o.t_lib, o.tau, o.secuencia))


def disparo_stop(
    operaciones: Sequence[Operacion],
    inicio: datetime,
    direccion: int,
    stop: Decimal,
) -> Disparo | None:
    """The trigger of a stop supervised from ``inicio`` (the ``t_con`` of the entry)."""
    known = [o for o in operaciones if o.t_lib <= inicio]
    if known:
        last = max(known, key=lambda o: (o.tau, o.secuencia))
        if stop_atravesado(direccion, stop, last.precio):
            return Disparo(last, inicio)
    for op in _released(operaciones):
        if op.t_lib > inicio and stop_atravesado(direccion, stop, op.precio):
            return Disparo(op, op.t_lib)
    return None


def cruce_objetivo(
    operaciones: Sequence[Operacion],
    t_act: datetime,
    direccion: int,
    objetivo: Decimal,
) -> Operacion | None:
    """The first operation, by tau and sequence, that crosses the target after ``t_act``."""
    crossing = [
        o
        for o in operaciones
        if o.tau >= t_act and objetivo_atravesado(direccion, objetivo, o.precio)
    ]
    return min(crossing, key=lambda o: (o.tau, o.secuencia)) if crossing else None


@dataclass(frozen=True, slots=True)
class Intento:
    """An exit attempt: when it acts and with which admissible book."""

    t_x: datetime
    libro: Libro


def primer_intento(
    libros: Sequence[LibroRecibido],
    desconexiones: Sequence[Desconexion],
    pruebas: Sequence[datetime],
    t_x: datetime,
    V: timedelta,
) -> Intento | None:
    """The attempt at ``t_x``, or None if there is no admissible book then (it waits)."""
    libro = libro_admisible(libros, desconexiones, pruebas, t_x, V)
    return Intento(t_x, libro) if libro is not None else None


def siguiente_intento(
    libros: Sequence[LibroRecibido],
    desconexiones: Sequence[Desconexion],
    pruebas: Sequence[datetime],
    desde: datetime,
    usados: frozenset[str],
    V: timedelta,
    lam: timedelta,
) -> Intento | None:
    """The next attempt of an exit that waits since ``desde``: the first ``t > desde`` with an
    admissible book not used before (a book arrives, or a proof of life makes it admissible),
    acting at ``t + lambda`` with the admissible book of that instant. If there is none then,
    it waits again from ``t + lambda``. None while none comes."""
    while True:
        starts = sorted(
            {r.disponible_en for r in libros if r.disponible_en > desde}
            | {p for p in pruebas if p > desde}
        )
        found = next(
            (
                t
                for t in starts
                if (libro := libro_admisible(libros, desconexiones, pruebas, t, V)) is not None
                and libro.book_id not in usados
            ),
            None,
        )
        if found is None:
            return None
        t_x = found + lam
        acting = libro_admisible(libros, desconexiones, pruebas, t_x, V)
        if acting is not None and acting.book_id not in usados:
            return Intento(t_x, acting)
        desde = t_x


__all__ = [
    "Disparo",
    "Intento",
    "Operacion",
    "OrdenesError",
    "cruce_objetivo",
    "disparo_stop",
    "objetivo_atravesado",
    "primer_intento",
    "siguiente_intento",
    "stop_atravesado",
]
