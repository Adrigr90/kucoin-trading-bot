"""The criteria of one simulated result and its range (02 §7.1, §7.2.7): the windows of the
position, F1, F2-V, F2-M and F3, from the replay and the state of its data.

* **The windows** (F5E2-09): a discard window for each order while it is active (the stop from
  its supervision, the target from ``t_act``, the liquidation of Futures from the first
  execution), until it acts, is cancelled or the position closes; a crossing window for each
  event the market triggers (the minute of the stop's crossing, of the target's execution, of
  the liquidating mark, and the mark of each ``T_k``). A minute outside them does not count,
  even if it fails.
* **F1:** ``cumple`` without competing events; ``parcial`` if they compete and every component
  is bounded; ``falla`` otherwise.
* **F2-V:** the minutes of the windows (``kbot.sim.ventanas``). The precautionary exit of the
  first candle is an alternative of its crossing minute, and each other alternative minute (a
  ``discrepante`` one, or one without operations, probable) is simulated by
  ``kbot.sim.alternativas`` (F5E2A-17): ``parcial`` if every one is bounded, ``falla`` if one
  is not or was not simulated.
* **F2-M:** only if the family declares it: the flow in S1 and an admissible book in every
  minute of ``[t_d, t_x]`` of each execution at market.
* **F3:** the terminal state of the interval of each book used: ``valida`` fulfils, anything
  else fails; a book without its terminal state leaves the result unclassified.

The range of ``Res_p`` is ``[best, worst]``: the worst is what is booked, and each bounded
component (or bounded precautionary exit, or bounded alternative of a minute) adds the
distance between its best and its worst, because branches with the same residual state have
the same future. A result with a worse alternative not booked yet is not classified.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from kbot.core.decimal import accounting
from kbot.sim.clasificador import Criterio, Criterios
from kbot.sim.motor import Mercado, Plan, Simulacion
from kbot.sim.ventanas import (
    MINUTE,
    Dimension,
    Minuto,
    MinutoLast,
    MinutoMark,
    Serie,
    SinClasificar,
    Ventana,
    f2v,
    minuto_last,
    minuto_mark,
    ventana_cruce,
    ventana_liquidacion,
    ventana_objetivo,
    ventana_stop,
)

if TYPE_CHECKING:
    from kbot.sim.alternativas import Alternativa

ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class Series:
    """What is known of each minute: of the last and of the mark."""

    last: Mapping[datetime, MinutoLast]
    mark: Mapping[datetime, MinutoMark]


@dataclass(frozen=True, slots=True)
class Evaluacion:
    criterios: Criterios
    rango: tuple[Decimal, Decimal] | None  # [best, worst], with a partial criterion
    ventanas: tuple[Ventana, ...]


def _floor(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _instante(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)


def _momento(sid: str, t_eco: datetime, mercado: Mercado) -> datetime:
    """The instant of one event: from its id, or the group's if it has none."""
    kind, _, rest = sid.partition(":")
    if kind in ("mark", "funding"):
        return _instante(rest)
    if sid.startswith("objetivo:vela:"):
        return _instante(sid.removeprefix("objetivo:vela:"))
    if sid.startswith("objetivo:op:"):
        seq = int(sid.removeprefix("objetivo:op:"))
        return next(o.tau for o in mercado.operaciones if o.secuencia == seq)
    return t_eco


def _sucesos(sim: Simulacion, mercado: Mercado) -> list[tuple[str, datetime, tuple[str, ...]]]:
    """Each booked event: its id, its instant and the names of the events of its group."""
    out = []
    for a in sim.asentados:
        names = tuple(e.name for e in a.eventos)
        for sid in a.suceso.split("+"):
            out.append((sid, _momento(sid, a.t_eco, mercado), names))
    return out


def _cierre(sim: Simulacion, hasta: datetime) -> datetime:
    """When the position closed, or ``hasta`` while it is open."""
    for a in sim.asentados[1:]:
        if a.posicion is not None and a.posicion.cerrada:
            return a.t_eco
    return hasta


def ventanas(
    sim: Simulacion,
    plan: Plan,
    lam: timedelta,
    futuros: bool,
    hasta: datetime,
    mercado: Mercado,
) -> tuple[Ventana, ...]:
    """The table of windows of the position (§7.2.7, F5E2-09)."""
    if not sim.asentados or sim.entrada is None or sim.entrada.cancelled:
        return ()
    entry = sim.asentados[0]
    direction = sim.posicion.direccion
    fin = _cierre(sim, hasta)
    sucesos = _sucesos(sim, mercado)
    out: list[Ventana] = []
    stop_end = min(sim.disparo.instante, fin) if sim.disparo is not None else fin
    if sim.salida is not None:  # a consumed cierre ends the supervision at its tau_c (F5E4A-04)
        stop_end = min(stop_end, next(s.t_d for s in plan.salidas if s.id == sim.salida))
    if entry.t_con <= stop_end:
        out.append(ventana_stop(direction, entry.t_con, stop_end))
    if sim.disparo is not None:
        dim = Dimension.MINIMO if direction == 1 else Dimension.MAXIMO
        out.append(ventana_cruce(Serie.LAST, dim, _floor(sim.disparo.cruce), "stop"))
    if plan.objetivo_id is not None:
        t_act = entry.t_con + lam
        ends = [fin]
        for sid, t_eco, names in sucesos:
            if sid.startswith("objetivo:") and names:
                ends.append(t_eco)
                dim = Dimension.MAXIMO if direction == 1 else Dimension.MINIMO
                out.append(ventana_cruce(Serie.LAST, dim, _floor(t_eco), "objetivo"))
            elif sid == f"cancelacion:{plan.objetivo_id}":
                ends.append(t_eco)
        if t_act <= min(ends):
            out.append(ventana_objetivo(direction, t_act, min(ends)))
    if futuros:
        liq = [m for sid, m, n in sucesos if sid.startswith("mark:") and "liquidacion" in n]
        liq_end = min([fin, *liq])
        out.append(ventana_liquidacion(direction, entry.t_eco, liq_end))
        for moment in liq:
            dim = Dimension.MINIMO if direction == 1 else Dimension.MAXIMO
            out.append(ventana_cruce(Serie.MARK, dim, _floor(moment), "liquidacion"))
        for sid, t_k, _ in sucesos:
            if sid.startswith("funding:"):
                out.append(ventana_cruce(Serie.MARK, None, _floor(t_k), "funding"))
    return tuple(out)


def _minutos(ventana: Ventana, series: Series) -> list[tuple[datetime, Minuto]]:
    """The state of each minute of the window, with its minute."""
    out: list[tuple[datetime, Minuto]] = []
    for minute in ventana.minutos():
        if ventana.serie is Serie.LAST:
            last = series.last.get(minute)
            if last is None:
                raise SinClasificar(f"no state for the minute {minute:%H:%M} of the last")
            if ventana.dimension is None:
                raise SinClasificar("a window of the last without its dimension")
            out.append((minute, minuto_last(last, ventana.dimension)))
        else:
            mark = series.mark.get(minute)
            if mark is None:
                raise SinClasificar(f"no state for the minute {minute:%H:%M} of the mark")
            out.append((minute, minuto_mark(mark)))
    return out


def f1(sim: Simulacion) -> Criterio:
    if not sim.resoluciones:
        return Criterio.CUMPLE
    return Criterio.PARCIAL if all(r.acotada for r in sim.resoluciones) else Criterio.FALLA


def f2_vela(
    sim: Simulacion,
    tabla: tuple[Ventana, ...],
    series: Series,
    alternativas: Sequence[Alternativa] = (),
) -> Criterio:
    """The minutes of the windows. Each alternative minute needs its alternative simulated
    and bounded (``kbot.sim.alternativas``), and the precautionary exit its own: then
    ``parcial``; one without a bound, or not simulated, ``falla``."""
    minutos: list[Minuto] = []
    pedidas: set[tuple[datetime, str]] = set()
    for v in tabla:
        states = _minutos(v, series)
        minutos.extend(s for _, s in states)
        pedidas |= {(m, v.motivo) for m, s in states if s is Minuto.ALTERNATIVA}
    hechas = {(a.minuto, a.motivo) for a in alternativas if a.acotada}
    con_rango = pedidas <= hechas and all(a.acotada for a in alternativas)
    if sim.disparo is not None and sim.disparo.precautoria:
        minutos.append(Minuto.ALTERNATIVA)
        return f2v(minutos, sim.precautoria is not None and con_rango)
    return f2v(minutos, con_rango)


def f2_micro(
    declarada: bool,
    tramos: tuple[tuple[datetime, datetime], ...],
    flujo: Mapping[datetime, str],
    libro_admisible: Callable[[datetime], bool],
) -> Criterio:
    """F2-M: every minute of ``[t_d, t_x]`` of each execution at market with the flow in S1
    and an admissible book."""
    if not declarada:
        return Criterio.NO_APLICA
    for t_d, t_x in tramos:
        minute = _floor(t_d)
        while minute <= t_x:
            if flujo.get(minute) != "S1" or not libro_admisible(minute):
                return Criterio.FALLA
            minute += MINUTE
    return Criterio.CUMPLE


def f3(sim: Simulacion, intervalos: Mapping[str, str | None]) -> Criterio:
    """F3 when classifying: the terminal state of the interval of each book used. A book
    still without it leaves the result provisional, even if another one already fails: a known
    failure does not end the wait for the rest of the evidence (F5E2A-18)."""
    if sim.entrada is None:
        return Criterio.NO_APLICA
    for book in sim.libros:
        if book not in intervalos or intervalos[book] is None:
            raise SinClasificar(f"the interval of the book {book} has no terminal state")
    if any(intervalos[book] != "valida" for book in sim.libros):
        return Criterio.FALLA
    return Criterio.CUMPLE


def rango(sim: Simulacion, alternativas: Sequence[Alternativa] = ()) -> tuple[Decimal, Decimal]:
    """[best, worst] of ``Res_p``: the settled (worst) result plus the distance of each bounded
    alternative, added exactly in the accounting context, whatever the caller's (F5E2A-15)."""
    with accounting():
        worst = sim.posicion.res
        gap = ZERO
        for r in sim.resoluciones:
            if r.mejor is not None and r.peor is not None:
                gap += r.mejor - r.peor
        if sim.precautoria is not None:
            gap += sim.precautoria[0] - sim.precautoria[1]
        best = worst + gap
        # Each bounded alternative of a minute adds what its best goes beyond the line's.
        extra = sum((max(ZERO, a.mejor - best) for a in alternativas if a.mejor is not None), ZERO)
        return (best + extra, worst)


def criterios_venta_polvo(libro: str, intervalos: Mapping[str, str | None]) -> Criterios:
    """A sale of the residual portfolio: it leaves from its book (F3 with that book's
    terminal state); F1, F2-V and F2-M do not apply (§7.2.7). Each sale is a revision of the
    residual result."""
    if libro not in intervalos or intervalos[libro] is None:
        raise SinClasificar(f"the interval of the book {libro} has no terminal state")
    f3_ = Criterio.CUMPLE if intervalos[libro] == "valida" else Criterio.FALLA
    return Criterios(Criterio.NO_APLICA, Criterio.NO_APLICA, Criterio.NO_APLICA, f3_)


def provisional(sim: Simulacion, hasta: datetime) -> str | None:
    """Why the result is still provisional at ``hasta``, or None once it can be classified:
    its position closed, or its entry cancelled without an execution, and known (§7.2.7,
    «Cuándo se clasifica»; F5E2A-18). The minutes and the books wait apart (SinClasificar)."""
    if sim.entrada is None:
        return "the entry has not acted yet"
    if sim.suspenso is not None:
        return f"in suspense: {sim.suspenso}"
    if not sim.posicion.cerrada:
        return "the position is still open"
    if any(a.t_con > hasta for a in sim.asentados):
        return "its closing is not known yet"
    return None


def es_operacion(sim: Simulacion) -> bool:
    """A cycle counts as an operation only if its entry executed something: a cancelled
    entry, or one whose ``t_x`` has not come, is a cycle without an operation (§7.1)."""
    return sim.entrada is not None and not sim.entrada.cancelled and sim.entrada.taken > 0


def evaluar(
    sim: Simulacion,
    plan: Plan,
    lam: timedelta,
    futuros: bool,
    hasta: datetime,
    series: Series,
    intervalos: Mapping[str, str | None],
    mercado: Mercado,
    f2m: Criterio = Criterio.NO_APLICA,
    alternativas: Sequence[Alternativa] = (),
) -> Evaluacion:
    """The criteria of the result and, with a partial one, its range. Only a result that can
    be classified: a provisional one raises SinClasificar (F5E2A-18), and so does one with a
    worse alternative of a minute not booked yet (F5E2A-17). ``alternativas`` are those of
    the minutes of its windows (``kbot.sim.alternativas``)."""
    reason = provisional(sim, hasta)
    if reason is None and any(a.linea is not None for a in alternativas):
        reason = "a worse alternative of a minute is not booked yet"
    if reason is not None:
        raise SinClasificar(f"provisional: {reason}")
    tabla = ventanas(sim, plan, lam, futuros, hasta, mercado)
    f2 = f2_vela(sim, tabla, series, alternativas)
    criterios = Criterios(f1(sim), f2, f2m, f3(sim, intervalos))
    # a range only for acotada: partial and nothing fails (§7.1); a failure is no_verificable
    parcial = Criterio.PARCIAL in criterios.all() and Criterio.FALLA not in criterios.all()
    return Evaluacion(criterios, rango(sim, alternativas) if parcial else None, tabla)


__all__ = [
    "Evaluacion",
    "Series",
    "criterios_venta_polvo",
    "es_operacion",
    "evaluar",
    "f1",
    "f2_micro",
    "f2_vela",
    "f3",
    "provisional",
    "rango",
    "ventanas",
]
