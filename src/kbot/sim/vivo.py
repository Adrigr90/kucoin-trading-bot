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
  A component is bounded when it was resolved, or later, at the horizon of a step: once every
  branch, gone on by itself with its own orders (``kbot.sim.motor``, F5E2A-14), has a result
  and they all share the residual state with the books that are still the last admissible.
  Every later step compares the two lines again, and the block ends by itself when the bound
  arrives, by new evidence or because both lines reach the same state.

A component bounded later whose worst branch is not the one followed is not resolved yet: the
account stays blocked until both lines are known (every event of each with ``t_con <=
hasta``). Then the line follows the worst branch (``Vivo.eleccion``) and one corrective entry
moves what is booked to it, as a revision (``corregida``); what is retained never improves.

The alternatives of the minutes of the windows (``kbot.sim.alternativas``, F5E2A-17), when
the step receives the state of the minutes (``series``), count the same way: one without a
bound blocks the account until evidence bounds it or removes it, and a bounded one that is
worse moves the line to it with one correction, once both lines are known (its suppositions
stay with the line: ``Vivo.supuestos`` and ``Vivo.descartados``).

A step never uses a book released after an execution to redo it (the admissible book of each
attempt is the one of its ``t_x``), and it is a pure function of its inputs: the same state
and the same data give the same events, so a step repeated books nothing twice (F5-E5 makes
it a transaction).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from kbot.ledger.events import Correccion, Event
from kbot.sim.alternativas import Alternativa, Supuesto, alternativas, con_supuestos
from kbot.sim.correccion import correccion as asiento_correctivo
from kbot.sim.correccion import corregible
from kbot.sim.motor import (
    Asentado,
    Mercado,
    MotorError,
    Plan,
    Simulacion,
    TasaFunding,
    ValorMark,
    simular,
)
from kbot.sim.orden import Suceso, orden_directo
from kbot.sim.ordenes import Operacion, VelaLast
from kbot.sim.posicion import Posicion
from kbot.sim.ramas import Resolucion
from kbot.sim.resultado import Series
from kbot.sim.tiempos import Tiempos

# Trades or candles of the last, marks and funding rates: what a late release can change.
Dato = Operacion | VelaLast | ValorMark | TasaFunding

_MEDIO_MINUTO = timedelta(seconds=30)  # a candle stands at the middle of its minute (§7.2.5)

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
    # The branch followed in each component bounded later by another worst (F5E2A-14), by
    # the key of the component.
    eleccion: tuple[tuple[str, int], ...] = ()
    # What the line supposes of the market, from a worse alternative of a minute it follows.
    supuestos: frozenset[Supuesto] = frozenset()
    descartados: frozenset[Supuesto] = frozenset()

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
        funding=tuple(f for f in mercado.funding if f not in fuera),
    )


def _instante(dato: Dato) -> datetime:
    """Its t_eco for the order rules: the tau, the minute of a candle, or the T_k."""
    if isinstance(dato, VelaLast):
        return dato.minuto + _MEDIO_MINUTO
    if isinstance(dato, TasaFunding):
        return dato.t_k
    return dato.tau


def _liberado(dato: Dato) -> datetime:
    if isinstance(dato, TasaFunding):
        return dato.t_lib if dato.t_lib is not None else dato.t_k
    return dato.t_lib


def _datos(mercado: Mercado) -> Iterable[Dato]:
    return (*mercado.operaciones, *mercado.velas, *mercado.marks, *mercado.funding)


def _tardios(
    mercado: Mercado, desde: datetime, hasta: datetime, ultimo: datetime, delta: timedelta
) -> frozenset[Dato]:
    """Released in (``desde``, ``hasta``] and not known to come after the last booked event
    (its t_eco ``ultimo``) by the order rules of C2 (§7.2.6), the same that form the
    components: they may come before it or compete with it (F5E2A-12). What is released
    after ``hasta`` is not known yet: it is left for the step that receives it."""
    booked = Suceso("asentado", ultimo)
    return frozenset(
        d
        for d in _datos(mercado)
        if desde < _liberado(d) <= hasta
        and orden_directo(booked, Suceso("dato", _instante(d)), delta) != -1
    )


def _nuevos(mercado: Mercado, desde: datetime, hasta: datetime) -> frozenset[Dato]:
    return frozenset(d for d in _datos(mercado) if desde < _liberado(d) <= hasta)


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


def _resuelta(r: Resolucion) -> bool:
    """Bounded, and following its worst branch (§7.2.6)."""
    return r.acotada and (r.peor_rama is None or r.peor_rama == r.eleccion)


def _acotada(linea: Simulacion, m: int) -> bool:
    """The first ``m`` events of the line have a bound now: each component bounded when it
    was resolved, or at the horizon of the replay (``kbot.sim.motor``), and following its
    worst branch."""
    componentes = sum(1 for a in linea.asentados[:m] if "+" in a.suceso)
    if linea.sin_cota and all(r.acotada for r in linea.resoluciones):
        return False  # the precautionary exit of the first candle (§7.2.5)
    return all(_resuelta(r) for r in linea.resoluciones[:componentes])


def _cambio(linea: Simulacion, eleccion: tuple[tuple[str, int], ...]) -> tuple | None:
    """The choice that follows the worst branch of the first component bounded later by
    another one, or None if there is none."""
    for r in linea.resoluciones:
        if r.acotada and r.peor_rama is not None and r.peor_rama != r.eleccion and r.clave:
            return (*((k, j) for k, j in eleccion if k != r.clave), (r.clave, r.peor_rama))
    return None


def _peores(
    replay, fuera: frozenset[Dato], eleccion: tuple[tuple[str, int], ...], linea: Simulacion
) -> tuple[Simulacion, tuple[tuple[str, int], ...]]:
    """The line that follows the worst branch of every component bounded later."""
    for _ in range(len(linea.resoluciones) + 1):
        cambio = _cambio(linea, eleccion)
        if cambio is None:
            return linea, eleccion
        eleccion = cambio
        linea = replay(fuera, eleccion)
    raise MotorError("the worst branches of the line do not settle")


def _alternativa(
    vivo: Vivo, juez: Juez, hasta: datetime, vigentes: frozenset[str]
) -> Alternativa | None:
    """The worst alternative of a minute that is worse than the line, bounded, and with both
    lines known (every event with ``t_con <= hasta``), or None."""
    linea = vivo.linea
    if vivo.asentados != len(linea.asentados):
        return None
    worse = [
        a
        for a in juez(vivo)
        if a.acotada
        and a.linea is not None
        and all(x.t_con <= hasta for x in a.linea.asentados)
        and corregible(linea.posicion, a.linea.posicion, vigentes)
    ]
    return min(worse, key=lambda a: a.linea.posicion.res) if worse else None  # type: ignore[union-attr]


def _vigentes(mercado: Mercado, at: datetime) -> frozenset[str]:
    known = [r for r in mercado.libros if r.disponible_en <= at]
    return frozenset({known[-1].libro.book_id}) if known else frozenset()


Juez = Callable[[Vivo], tuple[Alternativa, ...]]


def _sin_juez(_: Vivo) -> tuple[Alternativa, ...]:
    return ()


def _paso(vivo: Vivo, eventos: tuple[Event, ...], revision: Revision | None, juez: Juez) -> Paso:
    """The step, with the bound of the line followed now: its components, and each
    alternative of a minute bounded and not worse (F5E2A-17)."""
    linea = vivo.linea
    alts = juez(vivo)
    cota = _acotada(linea, len(linea.asentados)) and all(
        a.acotada and a.linea is None for a in alts
    )
    return Paso(replace(vivo, cota=cota), eventos, revision)


def _juez(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    b_ramas: int,
    series: Series | None,
) -> Juez:
    if series is None:
        return _sin_juez

    def juez(vivo: Vivo) -> tuple[Alternativa, ...]:
        m = con_supuestos(
            _sin(mercado, vivo.excluidos | vivo.pendientes), vivo.supuestos, vivo.descartados
        )
        return alternativas(
            vivo.linea, posicion, plan, m, tiempos, q, vivo.hasta, b_ramas, series, vivo.eleccion
        )

    return juez


def iniciar(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    b_ramas: int,
    series: Series | None = None,
) -> Paso:
    """The first step: the line of what is released up to ``hasta``, booked as far as known.
    With ``series``, the state of the minutes, its alternatives count for its bound."""
    linea = simular(posicion, plan, mercado, tiempos, q, hasta, b_ramas)
    n = _conocidos(linea, 0, hasta)
    eventos = tuple(e for a in linea.asentados[:n] for e in a.eventos)
    juez = _juez(posicion, plan, mercado, tiempos, q, b_ramas, series)
    return _paso(Vivo(linea, n, hasta), eventos, None, juez)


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
    series: Series | None = None,
) -> Paso:
    """One step from ``vivo.hasta`` to ``hasta``: the events known since, and the revision
    that late data open or close. ``posicion`` is the position before its entry, as given to
    the first step."""
    if hasta <= vivo.hasta:
        raise MotorError("a step goes forward in time")

    juez = _juez(posicion, plan, mercado, tiempos, q, b_ramas, series)

    def replay(fuera: frozenset[Dato], eleccion=vivo.eleccion) -> Simulacion:
        m = con_supuestos(_sin(mercado, fuera), vivo.supuestos, vivo.descartados)
        return simular(posicion, plan, m, tiempos, q, hasta, b_ramas, eleccion)

    booked = vivo.linea.asentados[: vivo.asentados]
    pendientes = vivo.pendientes
    abre = False
    seguida = replay(vivo.excluidos | pendientes)
    if seguida.asentados[: len(booked)] != booked:
        ultimo = max(a.t_eco for a in booked)
        sin = _sin(mercado, vivo.excluidos | pendientes)
        pendientes = pendientes | _tardios(sin, vivo.hasta, hasta, ultimo, tiempos.delta)
        abre = True
        seguida = replay(vivo.excluidos | pendientes)
        if seguida.asentados[: len(booked)] != booked:
            # Never a failure for legitimate evidence: then all that came since the last step.
            pendientes = pendientes | _nuevos(sin, vivo.hasta, hasta)
            seguida = replay(vivo.excluidos | pendientes)
        if seguida.asentados[: len(booked)] != booked:
            raise MotorError("what is booked does not come back without what came since")
    if not pendientes:
        n = _conocidos(seguida, vivo.asentados, hasta)
        eventos = tuple(e for a in seguida.asentados[vivo.asentados : n] for e in a.eventos)
        peor, eleccion = _peores(replay, vivo.excluidos, vivo.eleccion, seguida)
        vigentes = _vigentes(mercado, hasta)
        if (
            peor is not seguida
            and n == len(seguida.asentados)
            and all(a.t_con <= hasta for a in peor.asentados)
            and corregible(seguida.posicion, peor.posicion, vigentes)
        ):
            # A component bounded later by another worst branch: one correction to it, once
            # both lines are known (F5E2A-14).
            numero = vivo.revision + 1
            fix = asiento_correctivo(
                seguida.posicion, peor.posicion, vigentes, resultado, numero, vivo.base, hasta
            )
            revision = Revision(numero, hasta, "corregida" if fix else "confirmada", fix)
            estado = replace(
                vivo,
                linea=peor,
                asentados=len(peor.asentados),
                hasta=hasta,
                revision=numero,
                base=numero,
                eleccion=eleccion,
            )
            return _paso(estado, (*eventos, *((fix,) if fix else ())), revision, juez)
        estado = replace(vivo, linea=seguida, asentados=n, hasta=hasta)
        cambio = _alternativa(estado, juez, hasta, vigentes)
        if cambio is not None:
            # A worse alternative of a minute, bounded: one correction to it (F5E2A-17).
            numero = vivo.revision + 1
            fix = asiento_correctivo(
                seguida.posicion,
                cambio.linea.posicion,
                vigentes,
                resultado,
                numero,
                vivo.base,
                hasta,
            )
            revision = Revision(numero, hasta, "corregida" if fix else "confirmada", fix)
            estado = replace(
                estado,
                linea=cambio.linea,
                asentados=len(cambio.linea.asentados),
                revision=numero,
                base=numero,
                supuestos=vivo.supuestos | cambio.supuestos,
                descartados=vivo.descartados | cambio.descartados,
            )
            return _paso(estado, (*eventos, *((fix,) if fix else ())), revision, juez)
        return _paso(estado, eventos, None, juez)

    # A revision is open: the settled line against the new one, where they cover the same.
    n = _conocidos(seguida, vivo.asentados, hasta)
    settled = seguida.asentados[n - 1].posicion
    nueva, eleccion = _peores(replay, vivo.excluidos, vivo.eleccion, replay(vivo.excluidos))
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
        and _acotada(nueva, m)
        and corregible(settled, rama, vigentes)
    )
    eventos = tuple(e for a in seguida.asentados[vivo.asentados : n] for e in a.eventos)
    if not acotada:
        if not abre:
            return _paso(
                replace(vivo, linea=seguida, asentados=n, hasta=hasta), eventos, None, juez
            )
        revision = Revision(numero, hasta, "sin_cota", None)
        estado = replace(
            vivo, linea=seguida, asentados=n, hasta=hasta, pendientes=pendientes, revision=numero
        )
        return _paso(estado, eventos, revision, juez)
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
        return _paso(estado, eventos, revision, juez)
    fix = asiento_correctivo(settled, rama, vigentes, resultado, numero, vivo.base, hasta)
    m2 = _conocidos(nueva, m, hasta)
    despues = tuple(e for a in nueva.asentados[m:m2] for e in a.eventos)
    revision = Revision(numero, hasta, "corregida" if fix else "confirmada", fix)
    estado = replace(
        vivo,
        linea=nueva,
        asentados=m2,
        hasta=hasta,
        pendientes=frozenset(),
        revision=numero,
        base=numero,
        eleccion=eleccion,
    )
    return _paso(estado, (*eventos, *((fix,) if fix else ()), *despues), revision, juez)


__all__ = ["Desenlace", "Paso", "Revision", "Vivo", "avanzar", "iniciar"]
