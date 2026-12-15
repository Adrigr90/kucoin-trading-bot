"""The live mode: the main line booked when it is known, and the revision that a competitor
released later opens (02 §7.2.6, «Qué se asienta», consulta C1; §7.2.8).

Each step replays the position with everything released up to its ``hasta``
(``kbot.sim.motor``) and books, in the order of their instants, the events of the line it
follows already known (``t_con <= hasta``), each once. If the new replay does not keep what is
booked, some data released after the previous step belongs to the period already booked: a
late competitor, which could have arrived within its normal term. It opens a revision:

* the **settled line** is the replay without those late data (``pendientes``): what is booked
  is kept, and its future is simulated on it;
* the **new line** is the replay with them. It is compared with what is settled where it
  covers the same events: the events up to the instant of the last booked one, and those
  that share a component with a booked one;
* with all its branches with a result and the same complete residual state (bounded), the
  revision ends: if the new line is worse, the corrective entry to it against what is settled
  (``kbot.sim.correccion``), and the line followed is the new one (``corregida``; with the
  same result accounts there is nothing to post, ``confirmada``); if it is better, what is
  retained never improves (§7.2.7): the settled line stays and the late data are left out
  for good (``conservada``);
* without a bound, what is confirmed stays as a record of the model, the ledger is not undone
  and the account is blocked (``sin_cota``; ``bloqueada``: ``reconciled`` false, §6.10.2).
  A component is bounded when it was resolved, or later, once all its branches are closed with
  the same residual state with the books that are still the last admissible. Every later step
  compares the two lines again, and the block ends by itself when the bound arrives, by new
  evidence or because both lines reach the same state.

A step never uses a book released after an execution to redo it (the admissible book of each
attempt is the one of its ``t_x``), and it is a pure function of its inputs: the same state
and the same data give the same events, so a step repeated books nothing twice (F5-E5 makes
it a transaction).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from kbot.ledger.events import Correccion, Event
from kbot.sim.correccion import correccion as asiento_correctivo
from kbot.sim.correccion import corregible
from kbot.sim.motor import Asentado, Mercado, MotorError, Plan, Simulacion, ValorMark, simular
from kbot.sim.ordenes import Operacion, VelaLast
from kbot.sim.posicion import Posicion, estado_residual
from kbot.sim.tiempos import Tiempos

Dato = Operacion | VelaLast | ValorMark  # trades or candles of the last, and marks

Desenlace = Literal["corregida", "confirmada", "conservada", "sin_cota"]


@dataclass(frozen=True, slots=True)
class Revision:
    """What a revision decided at a step."""

    numero: int  # the revision of the result it applies, or would apply
    hasta: datetime
    desenlace: Desenlace
    correccion: Correccion | None  # None: no correction (or one without any difference)


@dataclass(frozen=True, slots=True)
class Vivo:
    """What is settled of one position after a step."""

    linea: Simulacion  # the line followed
    asentados: int  # how many of its events are booked
    hasta: datetime
    excluidos: frozenset[Dato] = frozenset()  # late data left out for good
    pendientes: frozenset[Dato] = frozenset()  # late data of a revision without a bound
    revision: int = 1  # the last revision of the result (1: the original)
    base: int = 1  # the revision of what is settled
    cota: bool = True  # the line followed has a bound now (``_acotada`` at ``hasta``)

    @property
    def bloqueada(self) -> bool:
        """An uncertainty without a bound: the account takes no risk (§7.2.6, F5E2-13)."""
        return bool(self.pendientes) or not self.cota


@dataclass(frozen=True, slots=True)
class Paso:
    vivo: Vivo
    eventos: tuple[Event, ...]  # what this step books, in order
    revision: Revision | None


def _sin(mercado: Mercado, fuera: frozenset[Dato]) -> Mercado:
    if not fuera:
        return mercado
    return replace(
        mercado,
        operaciones=tuple(o for o in mercado.operaciones if o not in fuera),
        velas=tuple(v for v in mercado.velas if v not in fuera),
        marks=tuple(m for m in mercado.marks if m not in fuera),
    )


def _instante(dato: Dato) -> datetime:
    return dato.minuto if isinstance(dato, VelaLast) else dato.tau


def _tardios(mercado: Mercado, desde: datetime, limite: datetime) -> frozenset[Dato]:
    """Released after ``desde`` with an instant not after ``limite``: they may come before, or
    compete with, what is booked."""
    datos: Iterable[Dato] = (*mercado.operaciones, *mercado.velas, *mercado.marks)
    return frozenset(d for d in datos if d.t_lib > desde and _instante(d) <= limite)


def _conocidos(linea: Simulacion, desde: int, hasta: datetime) -> int:
    """The events of the line known at ``hasta``, booked in the order of their instants."""
    n = desde
    while n < len(linea.asentados) and linea.asentados[n].t_con <= hasta:
        n += 1
    return n


def _sucesos(asentado: Asentado) -> set[str]:
    return set(asentado.suceso.split("+"))


def _cubre(linea: Simulacion, asentados: tuple[Asentado, ...]) -> int:
    """How many events of ``linea`` cover the booked ones: up to the instant of the last booked,
    and every one that shares a component with a booked one."""
    limite = max(a.t_eco for a in asentados)
    ids = set().union(*(_sucesos(a) for a in asentados))
    m = 0
    for i, a in enumerate(linea.asentados):
        if a.t_eco <= limite or _sucesos(a) & ids:
            m = i + 1
    return m


def _acotada(linea: Simulacion, m: int, vigentes: frozenset[str]) -> bool:
    """The first ``m`` events of the line have a bound now: each component bounded when it
    was resolved, or with all its branches closed and the same residual state with the books
    still the last admissible now (closed, nothing else can set them apart, §7.2.6)."""
    componentes = sum(1 for a in linea.asentados[:m] if "+" in a.suceso)
    resoluciones = linea.resoluciones[:componentes]
    if linea.sin_cota and all(r.acotada for r in linea.resoluciones):
        return False  # the precautionary exit of the first candle (§7.2.5)
    for r in resoluciones:
        if r.acotada:
            continue
        if r.ramas is None:
            return False
        finales = [rama.posicion for rama in r.ramas]
        if any(f is None or not f.cerrada for f in finales):
            return False
        if len({estado_residual(f, vigentes) for f in finales if f is not None}) != 1:
            return False
    return True


def _vigentes(mercado: Mercado, at: datetime) -> frozenset[str]:
    known = [r for r in mercado.libros if r.disponible_en <= at]
    return frozenset({known[-1].libro.book_id}) if known else frozenset()


def _paso(
    mercado: Mercado, vivo: Vivo, eventos: tuple[Event, ...], revision: Revision | None
) -> Paso:
    linea = vivo.linea
    cota = _acotada(linea, len(linea.asentados), _vigentes(mercado, vivo.hasta))
    return Paso(replace(vivo, cota=cota), eventos, revision)


def iniciar(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    b_ramas: int,
) -> Paso:
    """The first step: the line of what is released up to ``hasta``, booked as far as known."""
    linea = simular(posicion, plan, mercado, tiempos, q, hasta, b_ramas)
    n = _conocidos(linea, 0, hasta)
    eventos = tuple(e for a in linea.asentados[:n] for e in a.eventos)
    return _paso(mercado, Vivo(linea, n, hasta), eventos, None)


def avanzar(
    vivo: Vivo,
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    b_ramas: int,
    resultado: str,
) -> Paso:
    """One step from ``vivo.hasta`` to ``hasta``: the events known since, and the revision
    that late data open or close. ``posicion`` is the position before its entry, as given to
    the first step."""
    if hasta <= vivo.hasta:
        raise MotorError("a step goes forward in time")

    def replay(fuera: frozenset[Dato]) -> Simulacion:
        return simular(posicion, plan, _sin(mercado, fuera), tiempos, q, hasta, b_ramas)

    booked = vivo.linea.asentados[: vivo.asentados]
    pendientes = vivo.pendientes
    abre = False
    seguida = replay(vivo.excluidos | pendientes)
    if seguida.asentados[: len(booked)] != booked:
        limite = max(a.t_eco for a in booked) + tiempos.delta
        nuevos = _tardios(_sin(mercado, vivo.excluidos | pendientes), vivo.hasta, limite)
        pendientes = pendientes | nuevos
        abre = True
        seguida = replay(vivo.excluidos | pendientes)
        if seguida.asentados[: len(booked)] != booked:
            raise MotorError("what is booked does not come back without the late data")
    if not pendientes:
        n = _conocidos(seguida, vivo.asentados, hasta)
        eventos = tuple(e for a in seguida.asentados[vivo.asentados : n] for e in a.eventos)
        return _paso(mercado, replace(vivo, linea=seguida, asentados=n, hasta=hasta), eventos, None)

    # A revision is open: the settled line against the new one, where they cover the same.
    n = _conocidos(seguida, vivo.asentados, hasta)
    settled = seguida.asentados[n - 1].posicion
    nueva = replay(vivo.excluidos)
    m = _cubre(nueva, seguida.asentados[:n])
    rama = nueva.asentados[m - 1].posicion if m else None
    if settled is None:
        raise MotorError("a booked event without its position")
    vigentes = _vigentes(mercado, hasta)
    numero = vivo.revision + 1
    # The new line is known when all it covers is (its t_con): until then, no bound yet.
    acotada = (
        rama is not None
        and all(a.t_con <= hasta for a in nueva.asentados[:m])
        and _acotada(nueva, m, vigentes)
        and corregible(settled, rama, vigentes)
    )
    eventos = tuple(e for a in seguida.asentados[vivo.asentados : n] for e in a.eventos)
    if not acotada:
        if not abre:
            return _paso(
                mercado, replace(vivo, linea=seguida, asentados=n, hasta=hasta), eventos, None
            )
        revision = Revision(numero, hasta, "sin_cota", None)
        estado = replace(
            vivo, linea=seguida, asentados=n, hasta=hasta, pendientes=pendientes, revision=numero
        )
        return _paso(mercado, estado, eventos, revision)
    if rama is None:
        raise MotorError("a bounded revision without its branch")
    if rama.res > settled.res:
        # What is retained never improves (§7.2.7): the settled line stays, for good.
        revision = Revision(numero, hasta, "conservada", None)
        estado = replace(
            vivo,
            linea=seguida,
            asentados=n,
            hasta=hasta,
            excluidos=vivo.excluidos | pendientes,
            pendientes=frozenset(),
            revision=numero,
        )
        return _paso(mercado, estado, eventos, revision)
    fix = asiento_correctivo(settled, rama, vigentes, resultado, numero, vivo.base, hasta)
    m2 = _conocidos(nueva, m, hasta)
    despues = tuple(e for a in nueva.asentados[m:m2] for e in a.eventos)
    revision = Revision(numero, hasta, "corregida" if fix else "confirmada", fix)
    estado = Vivo(nueva, m2, hasta, vivo.excluidos, frozenset(), numero, numero)
    return _paso(mercado, estado, (*eventos, *((fix,) if fix else ()), *despues), revision)


__all__ = ["Desenlace", "Paso", "Revision", "Vivo", "avanzar", "iniciar"]
