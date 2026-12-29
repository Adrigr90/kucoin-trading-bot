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

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from kbot.sim.libros import Desconexion, LibroRecibido, libro_admisible, llegadas
from kbot.sim.lote import Libro
from kbot.sim.tiempos import cruce_con_velas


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
    # The level that triggered it (02 §7.4.6; F5E4A-03, 07): 0 the stop, k its k-th level.
    tramo: int = 0
    nivel: Decimal | None = None
    # Whether it was the last one released when the level began (``ultimo_liberado``), and not
    # the first one released after it.
    al_mirar: bool = False

    @property
    def cruce(self) -> datetime:
        return self.operacion.tau  # stop_triggered_at

    @property
    def disponible_en(self) -> datetime:
        return self.operacion.disponible_en

    @property
    def precautoria(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class DisparoEntrada:
    """The stop triggered by the entry itself (02 §7.4.6): its mean price ``P_e`` already at
    or past the stop, ``d (P_e - P_s) <= 0``. The supervisor knows it with the entry, at its
    ``t_con``; ``cruce`` is the ``t_x`` of the entry."""

    ejecucion: datetime
    instante: datetime
    nivel: Decimal | None = None  # the stop it is at or past
    tramo: int = 0

    @property
    def cruce(self) -> datetime:
        return self.ejecucion

    @property
    def disponible_en(self) -> datetime:
        return self.instante

    @property
    def precautoria(self) -> bool:
        return False


_MINUTO = timedelta(minutes=1)
# A stop level consumed after the start of the supervision (§7.4.6): valid from its tau_c.
Tramo = tuple[datetime, Decimal]


@dataclass(frozen=True, slots=True)
class VelaLast:
    """A 1-minute candle of the last, ``[minuto, minuto + 60 s)``, as released (replay,
    §7.2.3): an interval, not an instant.

    ``apertura``, only of an exchange whose candles open at the close of the one before (Kraken,
    §7.12.5): its extremes include a price that no trade of the minute may have had."""

    minuto: datetime
    alto: Decimal
    bajo: Decimal
    disponible_en: datetime
    t_lib: datetime
    apertura: Decimal | None = None


@dataclass(frozen=True, slots=True)
class DisparoVela:
    """A stop trigger seen on a candle. ``cruce`` is the start of its minute, or the start of
    the supervision if later (§7.2.4). The candle of the minute in which the supervision
    started also triggers it: a precautionary exit of the model, which does not prove the
    crossing came after the entry (§7.2.5)."""

    vela: VelaLast
    instante: datetime
    cruce: datetime
    precautoria: bool
    tramo: int = 0
    nivel: Decimal | None = None

    @property
    def disponible_en(self) -> datetime:
        return self.vela.disponible_en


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


def ultimo_liberado(operaciones: Iterable[Operacion], at: datetime) -> Operacion | None:
    """What the stop looks at when a level begins (§7.2.2 and §7.4.6): the last of the channel
    among those released by then."""
    known = [o for o in operaciones if o.t_lib <= at]
    return max(known, key=lambda o: (o.tau, o.secuencia)) if known else None


def disparo_stop(
    operaciones: Sequence[Operacion],
    inicio: datetime,
    direccion: int,
    stop: Decimal,
    niveles: Sequence[Tramo] = (),
    frescura: timedelta | None = None,
) -> Disparo | None:
    """The trigger of a stop supervised from ``inicio`` (the ``t_con`` of the entry).

    ``niveles`` are the levels consumed later, each ``(tau_c, level)`` (02 §7.4.6). Each
    level judges the operations released after its ``tau_c``, up to the next one; the one
    before it judges those released up to it. At its ``tau_c`` it looks at the last released
    then, only if it is fresh (its age from its tau at most ``frescura``, the F4 rule): if not,
    the level is judged with the first operation released after it."""
    tramos = [(inicio, stop), *niveles]
    released = _released(operaciones)
    for k, (desde, nivel) in enumerate(tramos):
        fin = tramos[k + 1][0] if k + 1 < len(tramos) else None
        last = ultimo_liberado(operaciones, desde)
        if last is not None:
            fresh = k == 0 or (frescura is not None and desde - last.tau <= frescura)
            if fresh and stop_atravesado(direccion, nivel, last.precio):
                return Disparo(last, desde, k, nivel, al_mirar=True)
        for op in released:
            if op.t_lib <= desde or (fin is not None and op.t_lib > fin):
                continue
            if stop_atravesado(direccion, nivel, op.precio):
                return Disparo(op, op.t_lib, k, nivel)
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


def disparo_stop_velas(
    velas: Sequence[VelaLast],
    inicio: datetime,
    direccion: int,
    stop: Decimal,
    niveles: Sequence[Tramo] = (),
) -> DisparoVela | None:
    """The trigger of a stop supervised from ``inicio`` with candles: at the release of the
    first candle, not wholly before ``inicio``, whose extreme crosses it.

    With ``niveles`` (02 §7.4.6), each level judges the candles not wholly before its
    ``tau_c`` and not wholly from the next one on; the candle of the minute of its ``tau_c``
    is a precautionary one, as at the start of the supervision. The earliest wins."""
    tramos = [(inicio, stop), *niveles]
    found = [
        d
        for k, (desde, nivel) in enumerate(tramos)
        if (
            d := _disparo_velas(
                velas,
                desde,
                tramos[k + 1][0] if k + 1 < len(tramos) else None,
                direccion,
                nivel,
                k,
            )
        )
        is not None
    ]
    return min(found, key=lambda d: (d.instante, d.cruce)) if found else None


def _disparo_velas(
    velas: Sequence[VelaLast],
    inicio: datetime,
    fin: datetime | None,
    direccion: int,
    stop: Decimal,
    tramo: int = 0,
) -> DisparoVela | None:
    for v in sorted(velas, key=lambda v: (v.t_lib, v.minuto)):
        if v.minuto + _MINUTO <= inicio:
            continue  # wholly before the supervision
        if fin is not None and v.minuto >= fin:
            continue  # wholly from the next level on: that one judges it
        extreme = v.bajo if direccion == 1 else v.alto
        if stop_atravesado(direccion, stop, extreme):
            return DisparoVela(
                v,
                max(v.t_lib, inicio),
                cruce_con_velas(v.minuto, inicio),
                v.minuto <= inicio,
                tramo,
                stop,
            )
    return None


def vela_atraviesa(direccion: int, objetivo: Decimal, vela: VelaLast) -> bool:
    """Whether a candle proves a trade past the target (KS3, §7.12.5): its extreme is past it and,
    if it inherits its open, past the open too. One that is not may still have had that trade: the
    order waits, and nothing is made up."""
    extreme = vela.alto if direccion == 1 else vela.bajo
    if vela.apertura is not None and not objetivo_atravesado(direccion, vela.apertura, extreme):
        return False
    return objetivo_atravesado(direccion, objetivo, extreme)


def cruce_objetivo_velas(
    velas: Sequence[VelaLast],
    t_act: datetime,
    direccion: int,
    objetivo: Decimal,
) -> VelaLast | None:
    """The first candle that proves a crossing after the target was active: only a candle
    with ``minuto >= t_act``; the candle of the minute it was placed in never executes it."""
    crossing = [v for v in velas if v.minuto >= t_act and vela_atraviesa(direccion, objetivo, v)]
    return min(crossing, key=lambda v: v.minuto) if crossing else None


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
        found = next(
            (
                t
                for t in llegadas(libros, pruebas, desde)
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
    "DisparoEntrada",
    "DisparoVela",
    "Intento",
    "Operacion",
    "OrdenesError",
    "Tramo",
    "VelaLast",
    "cruce_objetivo",
    "cruce_objetivo_velas",
    "disparo_stop",
    "disparo_stop_velas",
    "objetivo_atravesado",
    "primer_intento",
    "siguiente_intento",
    "stop_atravesado",
    "ultimo_liberado",
    "vela_atraviesa",
]
