"""The times of the simulator and the path of a stop exit (02 §7.2.4, F5E2-01 to F5E2-03).

Five of the six times are versioned parameters (L, V, λ, c, δ) and come from the parameter
set; q is measured at each step. None has a tacit value: a missing one is
``parametro_ausente`` and nothing is simulated. The path of a stop exit is kept segment by
segment, from the τ of the crossing (``stop_triggered_at``) to ``t_con``, and is checked
twice: the whole path against the 10 s of the execution model plus L (``tau_ejec``,
§6.11.6), and the reception against L (D26). A path without ``t_con`` is open: it is never
complete or compliant, though it may already be known not to comply.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from enum import StrEnum

_ZERO = timedelta(0)
_MEDIO_MINUTO = timedelta(seconds=30)


class ParametroAusente(ValueError):
    """A time the parameter set does not give (``parametro_ausente``, with its name)."""

    def __init__(self, nombre: str) -> None:
        super().__init__(f"parametro_ausente: {nombre}")
        self.nombre = nombre


@dataclass(frozen=True, slots=True)
class Tiempos:
    """The versioned times of §7.2.4; q is not here, it is measured at each step."""

    L: timedelta  # the name of D26
    V: timedelta
    lam: timedelta
    c: timedelta
    delta: timedelta
    ejecucion: timedelta  # the 10 s of the execution model, apart from L (§6.11.6)

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if not isinstance(value, timedelta):
                raise TypeError(f"{item.name} is a timedelta")
            if value < _ZERO:
                raise ValueError(f"{item.name} must be >= 0")
        if self.V <= _ZERO:
            raise ValueError("V must be > 0: with no window, no channel is ever healthy")
        if self.delta >= _MEDIO_MINUTO:
            # the middle of a minute stands for its candle (§7.2.5), and what competes is booked
            # together only with less (§7.5.7)
            raise ValueError("delta must be < 30 s: a candle would touch other minutes")

    @property
    def tau_ejec(self) -> timedelta:
        return self.ejecucion + self.L


NOMBRES = ("L", "V", "lam", "c", "delta", "ejecucion")


def tiempos(conjunto: Mapping[str, timedelta | None]) -> Tiempos:
    """The times of a parameter set; the first missing one is ``parametro_ausente``."""
    for name in NOMBRES:
        if conjunto.get(name) is None:
            raise ParametroAusente(name)
    return Tiempos(**{name: conjunto[name] for name in NOMBRES})


def t_con(t_eco: datetime, t_lib: datetime, c: timedelta) -> datetime:
    """When the system knows an event: max(t_eco, t_lib) + c (§7.2.4)."""
    return max(t_eco, t_lib) + c


def cruce_con_velas(minuto: datetime, supervision: datetime) -> datetime:
    """The τ of a crossing seen on a candle: the start of its minute, or the start of the
    supervision if later, the end that lengthens the path (§7.2.4)."""
    return max(minuto, supervision)


class Tramo(StrEnum):
    RECEPCION = "publicacion_recepcion"  # τ of the crossing -> disponible_en
    LIBERACION = "espera_liberacion"  # disponible_en -> t_lib
    COLA = "cola"  # t_lib -> t_d (q)
    ACTUACION = "actuacion"  # t_d -> t_x (λ)
    CONFIRMACION = "confirmacion"  # t_x -> t_con (c)


class Comprobacion(StrEnum):
    TOTAL = "total"  # t_con - τ <= 10 s + L
    RECEPCION = "recepcion"  # disponible_en - τ <= L


_ORDEN = ("disponible_en", "t_lib", "t_d", "t_x", "t_con")


@dataclass(frozen=True, slots=True)
class Recorrido:
    """The path of a stop exit, with each instant known so far (F5E2-03).

    ``cruce`` is KuCoin's τ; the other instants are the system's. They are a prefix: once
    one is missing, so are the later ones, and the known ones never go back. The reception
    may be negative if the two clocks differ; it is kept as measured. An open path says
    what it waits for and since when.
    """

    cruce: datetime
    disponible_en: datetime | None = None
    t_lib: datetime | None = None
    t_d: datetime | None = None
    t_x: datetime | None = None
    t_con: datetime | None = None
    espera: str | None = None
    espera_desde: datetime | None = None

    def __post_init__(self) -> None:
        known = [getattr(self, name) for name in _ORDEN]
        seen_gap = False
        previous: datetime | None = None
        for value in known:
            if value is None:
                seen_gap = True
                continue
            if seen_gap:
                raise ValueError("the instants of a path are a prefix")
            if previous is not None and value < previous:
                raise ValueError("the instants of a path never go back")
            previous = value
        if self.t_con is not None and (self.espera is not None or self.espera_desde is not None):
            raise ValueError("a complete path waits for nothing")
        if (self.espera is None) != (self.espera_desde is None):
            raise ValueError("an open path says what it waits for and since when")

    @property
    def completo(self) -> bool:
        return self.t_con is not None

    def tramos(self) -> dict[Tramo, timedelta | None]:
        ends = (self.cruce, *(getattr(self, name) for name in _ORDEN))
        return {
            tramo: (None if b is None or a is None else b - a)
            for tramo, a, b in zip(Tramo, ends[:-1], ends[1:], strict=True)
        }


@dataclass(frozen=True, slots=True)
class Conformidad:
    completo: bool
    conforme: bool | None  # None while open and not yet known to fail
    incumple: tuple[Comprobacion, ...]
    tramo_excedido: Tramo | None  # where the 10 s + L ran out


def _tramo_donde(recorrido: Recorrido, limite: datetime) -> Tramo:
    """The segment during which the path passed ``limite``: the first whose end is later,
    or the one still open."""
    for tramo, name in zip(Tramo, _ORDEN, strict=True):
        end = getattr(recorrido, name)
        if end is None or end > limite:
            return tramo
    raise AssertionError("the path did not pass the limit")


def conformidad(
    recorrido: Recorrido, tiempos_: Tiempos, ahora: datetime | None = None
) -> Conformidad:
    """The two checks of §7.2.4. An open path is never compliant; with ``ahora`` it is
    already non-compliant once ``ahora`` passes τ + 10 s + L, or the reception L."""
    limite_total = recorrido.cruce + tiempos_.tau_ejec
    limite_recepcion = recorrido.cruce + tiempos_.L
    fails: list[Comprobacion] = []
    excedido: Tramo | None = None
    end = recorrido.t_con if recorrido.t_con is not None else ahora
    if end is not None and end > limite_total:
        fails.append(Comprobacion.TOTAL)
        excedido = _tramo_donde(recorrido, limite_total)
    reception = recorrido.disponible_en if recorrido.disponible_en is not None else ahora
    if reception is not None and reception > limite_recepcion:
        fails.append(Comprobacion.RECEPCION)
    if fails:
        return Conformidad(recorrido.completo, False, tuple(fails), excedido)
    return Conformidad(recorrido.completo, True if recorrido.completo else None, (), None)


__all__ = [
    "NOMBRES",
    "Comprobacion",
    "Conformidad",
    "ParametroAusente",
    "Recorrido",
    "Tiempos",
    "Tramo",
    "conformidad",
    "cruce_con_velas",
    "t_con",
    "tiempos",
]
