"""The live mode: what is booked as it is known, and the revision that late evidence opens
(02 §7.2.6, «Qué se asienta», consulta C1; §7.2.8; §7.2.12).

Each step replays the position twice (``kbot.sim.motor``) with all that is known at its
``hasta``: what happened and was released by ``hasta - c``, whose ``t_con`` has come by then:

* the **settled line** starts with what is booked, as it was, and goes on with what comes after
  it. The step books its next events in order, each once. Nothing that is booked is ever undone
  or reordered;
* the **free line** has no such start: it is what the evidence of ``hasta`` says of the whole
  position, following the worst branch of each component that is bounded and the worst of the
  joint worlds of its doubtful minutes, once they have a bound (``kbot.sim.alternativas``,
  F5E2A-17, F5E2C-05). It is a pure function of the data, so the path of the steps never
  changes it.

While both do the same, there is nothing to compare: the same events with an effect, in the same
order and with the same amounts, the same residual state and the same wait. The date of an event
and the events without effect are in the record, and change nothing. When they differ, some
evidence came after what was booked, or a component got its bound later, or an alternative is
worse. They are compared if neither waits for data that the other does not, and the free line has
a bound:

* with the same complete residual state, what is retained moves to the free line if it is worse,
  with one corrective entry (``kbot.sim.correccion``) against what is settled, the corrections
  before it included (``corregida``; without any difference to post, ``confirmada``). If it is
  better, what is retained never improves (§7.2.7): nothing changes (``conservada``);
* otherwise there is no bound: what is confirmed stays as a record of the model, and the account
  is blocked (``sin_cota``; ``bloqueada``: ``reconciled`` false, §6.10.2). Each step compares
  again, and the block ends by itself when the bound arrives: by new evidence, or because the two
  lines reach the same state.

A step is a pure function of what is booked and of the data: the same state and the same data
give the same events, so a step repeated books nothing twice (F5-E5 makes it a transaction), and
what the ledger holds is enough to go on after a restart (``retomar``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from kbot.ledger.events import Correccion, Event
from kbot.sim.alternativas import Mundo, Mundos, mundos, peor_rama
from kbot.sim.clasificador import Criterio
from kbot.sim.correccion import correccion, corregible, delta, retenido
from kbot.sim.libros import libros_vigentes
from kbot.sim.lote import Futuros
from kbot.sim.motor import (
    Asentado,
    Fijado,
    Mercado,
    MotorError,
    Plan,
    Simulacion,
    id_cobro,
    simular,
)
from kbot.sim.posicion import Posicion, contable
from kbot.sim.resultado import Evaluacion, Series, evaluar
from kbot.sim.tiempos import Tiempos
from kbot.sim.trabajo import B_TRABAJO, SinTrabajo, Trabajo

Desenlace = Literal["corregida", "confirmada", "conservada", "sin_cota"]
# The worlds of a step: worked out, without enough work for them, or left for a later step
Alcance = Literal["completos", "agotados", "aplazados"]


@dataclass(frozen=True, slots=True)
class Caso:
    """One position and how it is simulated: what does not change from step to step."""

    posicion: Posicion  # before its entry
    plan: Plan
    tiempos: Tiempos
    q: timedelta
    b_ramas: int
    resultado: str  # its result, which the corrections name
    b_trabajo: int = B_TRABAJO  # events played for the settled line, and for the free one


@dataclass(frozen=True, slots=True)
class Revision:
    """What a revision decided at a step."""

    numero: int  # the revision of the result it applies, or would apply
    hasta: datetime
    desenlace: Desenlace
    correccion: Correccion | None  # None: no correction (or one without any difference)


@dataclass(frozen=True, slots=True)
class Vivo:
    """What is settled of one position after a step: what the ledger holds of it, and how it
    compares with what is known. It is all that a step takes from the one before."""

    hasta: datetime
    entrada: bool  # whether the entry is booked
    fijado: tuple[Fijado, ...]  # what is booked after it, in order
    correcciones: tuple[Correccion, ...] = ()
    revision: int = 1  # the last revision of the result (1: the original)
    base: int = 1  # the revision of the last correction (1: none)
    distinta: bool = False  # the two lines do not book the same
    bloqueada: bool = False  # an uncertainty without a bound: the account takes no risk
    # The books of the lines that the corrections moved to: what is retained rests on them, even
    # if the evidence later leaves those lines out (F5E2C-06).
    corregidos: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Paso:
    vivo: Vivo
    linea: Simulacion  # the settled line: what is booked, and what follows it
    libre: (
        Simulacion  # the free line, with all that is known (the settled one, without work for it)
    )
    asentados: tuple[Asentado, ...]  # what this step books, in order, and then its correction
    revision: Revision | None
    mundos: Mundos  # the worlds of the free line: its bound, its range and what they rest on
    alcance: Alcance = "completos"

    @property
    def retenido(self) -> Decimal:
        """``Res`` of the settled line, with its corrections."""
        return retenido(self.linea.posicion, self.vivo.correcciones)

    @property
    def libros(self) -> frozenset[str]:
        """The books that the result rests on: those of what is booked, with its corrections, and
        those of every branch, line and world of what the evidence says (F3; F5E2C-06)."""
        return frozenset((*self.linea.libros, *self.vivo.corregidos, *self.mundos.soporte))

    @property
    def eventos(self) -> tuple[Event, ...]:
        fix = self.revision.correccion if self.revision is not None else None
        return (*(e for a in self.asentados for e in a.eventos), *((fix,) if fix else ()))


def _efectivos(linea: Simulacion) -> tuple[Asentado, ...]:
    """What the line books after its entry."""
    return tuple(a for a in linea.asentados[1:] if a.efecto)


def _hechos(linea: Simulacion) -> tuple[object, ...]:
    """What the line does after its entry, in order: each event with an effect, with its instant
    and what it books, without the date of the booking."""
    return tuple(
        (p.suceso.id, p.suceso.instante, *(contable(e, p.suceso.instante) for e in p.eventos))
        for a in linea.asentados[1:]
        for p in a.partes
        if p.efecto
    )


def _sin_los_llegados(mercado: Mercado, hasta: datetime, fijado: tuple[Fijado, ...]) -> Mercado:
    """Without what the index leaves of a T_k whose mark has come by ``hasta``: it is seen at
    ``c`` later, and meanwhile nothing is supposed in its place, because the cut has the true one
    (02 §7.6.6, R18). The same with a declared rate (R19). What was booked with them stays."""
    came = {m.tau for m in mercado.marks if m.t_lib <= hasta}
    used = {name for f in fijado for name, _ in f.supuestos}
    kept = tuple(s for s in mercado.sin_mark if s.t_k not in came or id_cobro(s.t_k) in used)
    rated = {f.t_k for f in mercado.funding if (f.t_lib or f.t_k) <= hasta}
    settled = {name for f in fijado for name, _ in f.declaradas}
    said = tuple(f for f in mercado.declaradas if f.t_k not in rated or id_cobro(f.t_k) in settled)
    return replace(mercado, sin_mark=kept, declaradas=said)


def _asentada(
    caso: Caso, mercado: Mercado, hasta: datetime, fijado: tuple[Fijado, ...]
) -> Simulacion:
    """The settled line: what is booked, that has to come back the same, and what follows it. Its
    limit of work also pays for playing again what is booked (F5E2C-09)."""
    c, trabajo = caso, Trabajo(caso.b_trabajo)
    linea = peor_rama(
        lambda eleccion: simular(
            c.posicion,
            c.plan,
            mercado,
            c.tiempos,
            c.q,
            hasta - c.tiempos.c,
            c.b_ramas,
            eleccion,
            fijado,
            trabajo,
        )
    )
    if tuple(a.fijado() for a in _efectivos(linea)[: len(fijado)]) != fijado:
        raise MotorError("what is booked does not come back")
    return linea


def _evaluar(
    vivo: Vivo | None,
    caso: Caso,
    mercado: Mercado,
    hasta: datetime,
    series: Series | None,
    aplazar: bool,
) -> Paso:
    """What is booked at ``hasta``, from what was (``vivo``), and the comparison with the free
    line.

    Each of the two lines has its limit of work (``kbot.sim.trabajo``). Without enough for the
    settled one, ``SinTrabajo``: the step books nothing at all. Without enough for the free one,
    what is settled goes on, as the stops need, but nothing can be compared: the account is
    blocked, there is no revision, and what was known of the difference stays as it was. The same
    without working it out (``aplazar``)."""
    c = caso
    visto = hasta - c.tiempos.c
    fijado = vivo.fijado if vivo is not None else ()
    mercado = _sin_los_llegados(mercado, hasta, fijado)
    linea = _asentada(c, mercado, hasta, fijado)
    # Without the state of the minutes (``series``), only what was observed.
    alcance: Alcance = "aplazados" if aplazar else "completos"
    found = Mundos((Mundo((), linea, (), mercado),), False, falta="the worlds wait")
    if not aplazar:
        try:
            found = mundos(
                c.posicion, c.plan, mercado, c.tiempos, c.q, visto, c.b_ramas, series, c.b_trabajo
            )
        except SinTrabajo as error:
            alcance, found = "agotados", replace(found, falta=str(error))
    agotada = alcance != "completos"
    libre, cota = found.peor.linea, found.acotados
    entry, after = linea.asentados[:1], _efectivos(linea)
    nuevos = (*(entry if vivo is None or not vivo.entrada else ()), *after[len(fijado) :])
    fijado = tuple(a.fijado() for a in after)
    correcciones = vivo.correcciones if vivo is not None else ()
    corregidos: frozenset[str] = vivo.corregidos if vivo is not None else frozenset()
    base, last = (vivo.base, vivo.revision) if vivo is not None else (1, 1)
    vigentes = libros_vigentes(mercado.libros, visto)
    iguales = (linea.suspenso, linea.pendiente) == (libre.suspenso, libre.pendiente) and corregible(
        linea.posicion, libre.posicion, vigentes
    )
    distinta = not iguales or _hechos(linea) != _hechos(libre)
    if agotada:
        distinta = vivo is not None and vivo.distinta
    comparable = cota and iguales
    bloqueada = not cota or (distinta and not comparable)
    estado = Vivo(
        hasta,
        bool(entry),
        fijado,
        correcciones,
        last,
        base,
        distinta,
        bloqueada,
        corregidos,
    )
    if agotada:
        return Paso(estado, linea, libre, nuevos, None, found, alcance)
    numero = last + 1
    desenlace: Desenlace | None = None
    fix: Correccion | None = None
    if distinta and comparable:
        gap = delta(linea.posicion, libre.posicion, correcciones)
        if gap <= 0:
            fix = correccion(
                linea.posicion,
                libre.posicion,
                vigentes,
                c.resultado,
                numero,
                base,
                hasta,
                correcciones,
            )
        if fix is not None:
            desenlace = "corregida"
        elif vivo is None or not vivo.distinta or vivo.bloqueada:
            desenlace = "conservada" if gap > 0 else "confirmada"
    elif bloqueada and distinta and not (vivo and vivo.bloqueada and vivo.distinta):
        desenlace = "sin_cota"
    if desenlace is None:
        return Paso(estado, linea, libre, nuevos, None, found)
    if fix is not None:
        moved = corregidos | frozenset(libre.libros)
        estado = replace(estado, correcciones=(*correcciones, fix), base=numero, corregidos=moved)
    revision = Revision(numero, hasta, desenlace, fix)
    return Paso(replace(estado, revision=numero), linea, libre, nuevos, revision, found)


def iniciar(caso: Caso, mercado: Mercado, hasta: datetime, series: Series | None = None) -> Paso:
    """The first step. With ``series``, the state of the minutes known by ``hasta - c``, their
    alternatives count."""
    return _evaluar(None, caso, mercado, hasta, series, False)


def avanzar(
    vivo: Vivo,
    caso: Caso,
    mercado: Mercado,
    hasta: datetime,
    series: Series | None = None,
    aplazar: bool = False,
) -> Paso:
    """One step from ``vivo.hasta`` to ``hasta``: what is known since, and the revision that late
    evidence opens or closes. With ``aplazar`` the worlds wait (``trabajo.Agotados``): it books
    the same, and the account is blocked."""
    if hasta <= vivo.hasta:
        raise MotorError("a step goes forward in time")
    return _evaluar(vivo, caso, mercado, hasta, series, aplazar)


def retomar(
    caso: Caso,
    mercado: Mercado,
    hasta: datetime,
    entrada: bool,
    fijado: tuple[Fijado, ...],
    correcciones: tuple[Correccion, ...] = (),
    revision: int = 1,
    base: int = 1,
    corregidos: frozenset[str] = frozenset(),
    *,
    distinta: bool,
    bloqueada: bool,
) -> Vivo:
    """The state after the step of ``hasta``, from what the base holds of it. What is booked has to
    come back the same. ``corregidos``: the books of the lines that its corrections moved to, which
    the evidence of each one keeps. ``distinta`` and ``bloqueada``: what the last comparison said,
    also from the evidence. They are never worked out again: the step may have lacked the work for
    it, and with another limit the answer would not be the one that the next step needs
    (F5E2C-10). It plays what the step played, no more: the same limit of work is enough
    (F5E5C-01)."""
    _asentada(caso, _sin_los_llegados(mercado, hasta, fijado), hasta, fijado)
    return Vivo(
        hasta, entrada, fijado, correcciones, revision, base, distinta, bloqueada, corregidos
    )


def clasificar(
    paso: Paso,
    caso: Caso,
    series: Series,
    intervalos: Mapping[str, str | None],
    f2m: Criterio = Criterio.NO_APLICA,
) -> Evaluacion:
    """The criteria and the range of the result after a step (§7.2.7, §7.2.12): those of the line
    that the evidence follows, with its worlds; F3, also of the books of what is booked."""
    world = paso.mundos.peor
    return evaluar(
        world.linea,
        caso.plan,
        caso.tiempos,
        isinstance(caso.posicion.instrumento, Futuros),
        paso.vivo.hasta,
        series,
        intervalos,
        world.mercado,
        f2m,
        paso.mundos,
        paso.libros,
    )


__all__ = [
    "Alcance",
    "Caso",
    "Desenlace",
    "Paso",
    "Revision",
    "Vivo",
    "avanzar",
    "clasificar",
    "iniciar",
    "retomar",
]
