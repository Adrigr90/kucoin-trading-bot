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
  ``kbot.sim.alternativas`` in its joint worlds (F5E2A-17, F5E2C-05): ``parcial`` if they are
  bounded, ``falla`` if they are not or were not simulated. The minutes are those of the windows
  of the line of every world: its ends are in the range.
* **F2-M:** only if the family declares it: the flow in S1 and an admissible book in every
  minute of ``[t_d, t_x]`` of each execution at market.
* **F3:** the terminal state of the interval of each book used, by what is booked or by any
  branch, line or world that the bound and the range rest on (F5E2C-06): ``valida`` fulfils,
  anything else fails; a book without its terminal state leaves the result unclassified.

The range of ``Res_p`` is ``[best, worst]``: the worst is what is booked. In one line, each
component whose branches share the residual state when it is resolved adds the distance between
its best and its worst, because they have the same future from there; those that go on apart, and
the lines of a precautionary exit, give the ends of complete lines. The worlds of the doubtful
minutes are complete lines too: the range is that of all of them, and nothing is added. A result
with a worse world not booked yet is not classified.

**What it supposes** (§7.6.1) goes with it (``Evaluacion.dependencias``): the minutes that a list
showed without trades, those of the mark that the index discarded, and each T_k settled without its
mark. The minute of one of these is ``parcial`` if its two ends give a range
(``kbot.sim.alternativas``), and ``falla`` if not.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING

from kbot.core.decimal import accounting
from kbot.sim.clasificador import Criterio, Criterios
from kbot.sim.motor import Mercado, Plan, Simulacion, Tiempos, Vida, cobros
from kbot.sim.orden import compite_desde, compite_hasta
from kbot.sim.posicion import Alcance, Posicion, alcance
from kbot.sim.ventanas import (
    MINUTE,
    Dimension,
    Minuto,
    MinutoLast,
    MinutoMark,
    Serie,
    SinClasificar,
    Uso,
    VelaIndex,
    Ventana,
    f2v,
    minuto_entero,
    minuto_last,
    minuto_liquidacion,
    minuto_mark,
    ventana_cruce,
    ventana_liquidacion,
    ventana_mirada,
    ventana_objetivo,
    ventana_stop,
)

if TYPE_CHECKING:
    from kbot.sim.alternativas import Mundos

ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class Series:
    """What is known of each minute: of the last and of the mark."""

    last: Mapping[datetime, MinutoLast]
    mark: Mapping[datetime, MinutoMark]


@dataclass(frozen=True, slots=True)
class Dependencia:
    """Something supposed that a result rests on (§7.6.6): ``lista_sin_saltos``, that a minute had
    no trades; ``index_25``, that its marks were within the interval of its candle of the index;
    ``index_5``, that the mark of a T_k was within that of the candles of the two minutes that touch
    it, with the ``valor`` that it was settled with. And what the owner declared (§7.6.6):
    ``minuto_vacio``, that a minute had no trades; and ``tasa``, the rate of a T_k, with the
    ``valor`` declared."""

    supuesto: str
    minuto: datetime  # or the T_k
    registrada: datetime  # when the credit, or the last candle, was recorded
    vela: tuple[Decimal, Decimal] | None = None  # the ends of the index
    intervalo: tuple[Decimal, Decimal] | None = None
    velas: tuple[VelaIndex, ...] = ()  # the two of a T_k, in order
    valor: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Evaluacion:
    criterios: Criterios
    rango: tuple[Decimal, Decimal] | None  # [best, worst], with a partial criterion
    ventanas: tuple[Ventana, ...]
    dependencias: tuple[Dependencia, ...] = ()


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


def _sucesos(vida: Vida, mercado: Mercado) -> list[tuple[str, datetime, tuple[str, ...]]]:
    """Each event of a line: its id, its instant and the names of the events of its group."""
    out = []
    for a in vida.asentados:
        names = tuple(e.name for e in a.eventos)
        for sid in a.suceso.split("+"):
            out.append((sid, _momento(sid, a.t_eco, mercado), names))
    return out


def ventanas(
    sim: Simulacion,
    plan: Plan,
    tiempos: Tiempos,
    futuros: bool,
    hasta: datetime,
    mercado: Mercado,
) -> tuple[Ventana, ...]:
    """The table of windows of the position (§7.2.7, F5E2-09): those of each line and branch that
    its result rests on, followed or not, while it lives (§7.2.12, point 15)."""
    if not sim.asentados or sim.entrada is None or sim.entrada.cancelled:
        return ()
    out: list[Ventana] = []
    for vida in sim.vidas:
        for ventana in _de_vida(sim, vida, plan, tiempos, futuros, hasta, mercado):
            if not any(_dentro(ventana, otra) for otra in out):
                out = [otra for otra in out if not _dentro(otra, ventana)]
                out.append(ventana)
    # From the last one received to the look that it set off the stop at (F5E2C-07).
    out += [
        ventana_mirada(sim.posicion.direccion, m.recibida.tau, m.instante)
        for m in sim.miradas
        if m.dispara and m.recibida is not None
    ]
    return tuple(out)


def _dentro(una: Ventana, otra: Ventana) -> bool:
    """Whether a window is a part of another one of the same."""
    return (
        (una.serie, una.dimension, una.uso, una.motivo)
        == (otra.serie, otra.dimension, otra.uso, otra.motivo)
        and otra.desde <= una.desde
        and una.hasta <= otra.hasta
    )


def _de_vida(
    sim: Simulacion,
    vida: Vida,
    plan: Plan,
    tiempos: Tiempos,
    futuros: bool,
    hasta: datetime,
    mercado: Mercado,
) -> list[Ventana]:
    """The windows of a line, or of a branch that goes on by itself. What closes the position or
    cancels the target does not end them at its instant: an event that competes with it by the
    minutes may come before, so they go on to the last one that does (``compite_hasta``)."""
    entry = sim.asentados[0]
    direction = sim.posicion.direccion
    fin = vida.fin(hasta, tiempos.delta)
    sucesos = _sucesos(vida, mercado)
    out: list[Ventana] = []
    stop_end = min(vida.disparo.instante, fin) if vida.disparo is not None else fin
    if vida.salida is not None:  # a consumed cierre ends the supervision at its tau_c (F5E4A-04)
        stop_end = min(stop_end, next(s.t_d for s in plan.salidas if s.id == vida.salida))
    if entry.t_con <= stop_end:
        # From the last one that the stop looks at when it begins (§7.2.2; F5E2C-07).
        seen = [m.recibida.tau for m in sim.miradas[:1] if m.recibida is not None]
        out.append(ventana_stop(direction, min([entry.t_con, *seen]), stop_end))
    if vida.disparo is not None:
        dim = Dimension.MINIMO if direction == 1 else Dimension.MAXIMO
        out.append(ventana_cruce(Serie.LAST, dim, _floor(vida.disparo.cruce), "stop"))
    if plan.objetivo_id is not None:
        t_act = entry.t_con + tiempos.lam
        ends = [fin]
        for sid, t_eco, names in sucesos:
            if sid.startswith("objetivo:") and names:
                ends.append(t_eco)
                dim = Dimension.MAXIMO if direction == 1 else Dimension.MINIMO
                out.append(ventana_cruce(Serie.LAST, dim, _floor(t_eco), "objetivo"))
            elif sid == f"cancelacion:{plan.objetivo_id}":
                ends.append(min(compite_hasta(t_eco, tiempos.delta), hasta))
        if t_act <= min(ends):
            out.append(ventana_objetivo(direction, t_act, min(ends)))
    if futuros:
        # Up to the closing: in a component, another branch may not be liquidated at its mark.
        liq = [m for sid, m, n in sucesos if sid.startswith("mark:") and "liquidacion" in n]
        out.append(ventana_liquidacion(direction, entry.t_eco, fin))
        for moment in liq:
            dim = Dimension.MINIMO if direction == 1 else Dimension.MAXIMO
            out.append(ventana_cruce(Serie.MARK, dim, _floor(moment), "liquidacion"))
        for sid, t_k, _ in sucesos:
            if sid.startswith("funding:"):
                out.append(ventana_cruce(Serie.MARK, None, _floor(t_k), "funding"))
    return out


Descartes = Mapping[datetime, Minuto]


def _tramos(
    sim: Simulacion, vida: Vida, delta: timedelta, hasta: datetime
) -> Iterator[tuple[datetime, datetime, Posicion, frozenset[str]]]:
    """What a line has open and when, from its first execution to ``hasta``, with the events that
    had been applied by then. Around an event, whatever competes with it can find the position of
    before it or that of after it."""
    posicion, desde = sim.asentados[0].posicion, sim.asentados[0].t_eco
    hechos: frozenset[str] = frozenset()
    for a in vida.asentados:
        if posicion is None or a.posicion is None:
            raise SinClasificar(f"{a.suceso}: the position after it is not known")
        yield desde, min(compite_hasta(a.t_eco, delta), hasta), posicion, hechos
        posicion = a.posicion
        desde = compite_desde(min(p.suceso.instante for p in a.partes), delta)
        hechos |= {p.suceso.id for p in a.partes}
    if posicion is not None:
        yield desde, hasta, posicion, hechos


def descartes(
    lineas: Iterable[tuple[Simulacion, Mercado]],
    plan: Plan,
    tiempos: Tiempos,
    hasta: datetime,
    series: Series,
) -> Descartes:
    """The minutes without an S1 candle of the mark in which something was open in any of the lines
    or of their branches, each with what the index says of it (§7.6.5): it fulfils only if it
    does with all that was open in it, in each of them, and with the least margin that the fundings
    still to come by its end can leave."""
    faltan = [m for m in sorted(series.mark) if minuto_mark(series.mark[m]) is not Minuto.CUMPLE]
    out: dict[datetime, Minuto] = {}
    if not faltan or plan.r_mod is None:
        return out
    delta = tiempos.delta
    for sim, mercado in lineas:
        if not sim.asentados:
            continue
        due = cobros(sim.posicion.direccion, mercado, sim.asentados[0].t_eco, hasta)
        since = {c.id: compite_desde(c.instante, delta) for c in due}
        for vida in sim.vidas:
            fin = vida.fin(hasta, delta)
            for desde, until, posicion, hechos in _tramos(sim, vida, delta, fin):
                reaches: dict[int, Alcance | None] = {}
                for m in faltan:
                    if not _floor(desde) <= m <= until:
                        continue
                    end = m + MINUTE
                    pend = [c for c in due if since[c.id] < end and c.id not in hechos]
                    if len(pend) not in reaches:  # they only grow with the minute
                        reaches[len(pend)] = alcance(posicion, plan.r_mod, pend)
                    reach = reaches[len(pend)]
                    state = (
                        Minuto.CUMPLE
                        if reach is None
                        else minuto_liquidacion(series.mark[m], posicion.direccion, reach.puede)
                    )
                    out[m] = max(out.get(m, state), state, key=_PEOR.index)
    return out


_PEOR = (Minuto.CUMPLE, Minuto.ESPERA, Minuto.FALLA)


def sin_mark(sim: Simulacion) -> dict[datetime, Decimal]:
    """The T_k that any of its lines and branches settles without their mark (§7.6.5), each with
    the value used."""
    return {
        s.instante: s.mark
        for vida in sim.vidas
        for a in vida.asentados
        for s in a.supuestos
        if s.mark is not None
    }


def declaradas(sim: Simulacion) -> dict[datetime, Decimal]:
    """The T_k that any of its lines and branches settles with a declared rate (§7.6.6), and it."""
    return {
        s.instante: s.tasa
        for vida in sim.vidas
        for a in vida.asentados
        for s in a.declaradas
        if s.tasa is not None
    }


def dependencias(
    tabla: tuple[Ventana, ...],
    series: Series,
    descartados: Descartes,
    lineas: Iterable[tuple[Simulacion, Mercado]] = (),
) -> tuple[Dependencia, ...]:
    """What the minutes of the windows are supposed to be: the credited ones, from the first window
    to the last, because one of a gap also lets what comes after it be processed; those of the
    mark that fulfil by the index; and each T_k that any of the lines settles without its mark or
    with a declared rate."""
    if not tabla:
        return ()
    first, last = _floor(min(v.desde for v in tabla)), max(v.hasta for v in tabla)
    out = []
    for m, s in sorted(series.last.items()):
        if first <= m <= last and s.acreditado is not None:
            out.append(Dependencia("lista_sin_saltos", m, s.acreditado))
        elif first <= m <= last and s.declarado is not None:
            out.append(Dependencia("minuto_vacio", m, s.declarado))
    for m, state in sorted(descartados.items()):
        index: VelaIndex | None = series.mark[m].index
        if state is Minuto.CUMPLE and index is not None:
            ends = index.bajo, index.alto
            out.append(Dependencia("index_25", m, index.registrada, ends, index.intervalo()))
    used: dict[datetime, Dependencia] = {}
    rates: dict[datetime, Dependencia] = {}
    for sim, mercado in lineas:
        said = {f.t_k: f.t_lib or f.t_k for f in mercado.declaradas}
        for t_k, value in declaradas(sim).items():
            rates.setdefault(t_k, Dependencia("tasa", t_k, said[t_k], valor=value))
        around = {s.t_k: s for s in mercado.sin_mark}
        for t_k, value in sin_mark(sim).items():
            if t_k in used:
                continue  # the value of the line that is followed, which comes first
            s = around[t_k]
            ends = min(v.bajo for v in s.velas), max(v.alto for v in s.velas)
            used[t_k] = Dependencia(
                "index_5", t_k, s.registrada, ends, s.intervalo(), s.velas, value
            )
    return (*out, *(used[t_k] for t_k in sorted(used)), *(rates[t_k] for t_k in sorted(rates)))


def _minutos(
    ventana: Ventana, series: Series, descartados: Descartes, sin: Mapping[datetime, Minuto]
) -> list[tuple[datetime, Minuto]]:
    """The state of each minute of the window, with its minute. ``sin``: those of the T_k without
    their mark or their rate, whatever else came of the minute."""
    out: list[tuple[datetime, Minuto]] = []
    liquidacion = ventana.motivo == "liquidacion" and ventana.uso is Uso.DESCARTE
    for minute in ventana.minutos():
        if ventana.serie is Serie.LAST:
            last = series.last.get(minute)
            if last is None:
                raise SinClasificar(f"no state for the minute {minute:%H:%M} of the last")
            if ventana.dimension is None:
                raise SinClasificar("a window of the last without its dimension")
            whole = ventana.uso is Uso.MIRADA
            state = minuto_entero(last) if whole else minuto_last(last, ventana.dimension)
            if last.declarado is not None:
                state = Minuto.FALLA
            out.append((minute, state))
        else:
            mark = series.mark.get(minute)
            if mark is None:
                raise SinClasificar(f"no state for the minute {minute:%H:%M} of the mark")
            state = minuto_mark(mark)
            if ventana.motivo == "funding":
                state = sin.get(minute, state)
            out.append((minute, descartados.get(minute, state) if liquidacion else state))
    return out


def f1(sim: Simulacion) -> Criterio:
    compiten = [r for r in sim.resoluciones if not r.igual]
    if not compiten:
        return Criterio.CUMPLE
    return Criterio.PARCIAL if all(r.acotada for r in compiten) else Criterio.FALLA


def f2_vela(
    sim: Simulacion,
    tabla: tuple[Ventana, ...],
    series: Series,
    mundos: Mundos | None = None,
    descartados: Descartes = MappingProxyType({}),
) -> Criterio:
    """The minutes of the windows (``tabla``: those of the line of every world). Each alternative
    minute needs its versions simulated, in the joint worlds of the result
    (``kbot.sim.alternativas``), and these a bound, and the precautionary exit its own: then
    ``parcial``; without a bound, or not simulated, ``falla``. A T_k without its mark, the same
    with its two ends (``Mundos.mejor``). What the owner declared ``falla`` always (§7.6.6)."""
    lines = (sim, *(w.linea for w in (mundos.todos if mundos else ())))
    con = mundos is not None and mundos.mejor is not None
    sin = {
        _floor(t): Minuto.ALTERNATIVA if con else Minuto.FALLA for x in lines for t in sin_mark(x)
    }
    sin |= {_floor(t): Minuto.FALLA for x in lines for t in declaradas(x)}
    minutos: list[Minuto] = []
    pedidas: set[tuple[datetime, str]] = set()
    for v in tabla:
        for m, s in _minutos(v, series, descartados, sin):
            clave = (m, v.motivo)
            # One with the same extreme in both versions, that a version of its own changes.
            abierto = s is Minuto.CUMPLE and mundos is not None and clave in mundos.dudosos
            if v.serie is Serie.LAST and (s is Minuto.ALTERNATIVA or abierto):
                pedidas.add(clave)
                s = Minuto.ALTERNATIVA
            minutos.append(s)
    if mundos is not None and not mundos.acotados:
        return Criterio.FALLA
    con_rango = not pedidas or (mundos is not None and pedidas <= mundos.dudosos)
    # The line booked may be the one without that exit (§7.2.12).
    if sim.precautoria is not None or (sim.disparo is not None and sim.disparo.precautoria):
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


def libros_de(
    sim: Simulacion, mundos: Mundos | None = None, asentados: Iterable[str] = ()
) -> frozenset[str]:
    """The books that a result rests on: those of its line and of every branch and line that it
    does not follow (``Simulacion.soporte``), those of the worlds of its range, and, in live
    mode, those of what is booked (``asentados``) (§7.2.12; F5E2C-06)."""
    worlds = mundos.soporte if mundos is not None else frozenset()
    return frozenset((*sim.libros, *sim.soporte, *worlds, *asentados))


def f3(
    sim: Simulacion, intervalos: Mapping[str, str | None], libros: Iterable[str] = ()
) -> Criterio:
    """F3 when classifying: the terminal state of the interval of each book of the result
    (``libros_de``). A book still without it leaves the result provisional, even if another one
    already fails: a known failure does not end the wait for the rest of the evidence
    (F5E2A-18)."""
    if sim.entrada is None:
        return Criterio.NO_APLICA
    books = sorted({*sim.libros, *sim.soporte, *libros})
    for book in books:
        if intervalos.get(book) is None:
            raise SinClasificar(f"the interval of the book {book} has no terminal state")
    if any(intervalos[book] != "valida" for book in books):
        return Criterio.FALLA
    return Criterio.CUMPLE


def rango(sim: Simulacion) -> tuple[Decimal, Decimal]:
    """[best, worst] of ``Res_p`` in one line: the settled (worst) result and how far above it the
    best of its branches ends (``Simulacion.distancia``), exactly in the accounting context,
    whatever the caller's (F5E2A-15)."""
    with accounting():
        worst = sim.posicion.res
        return worst + sim.distancia, worst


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
    tiempos: Tiempos,
    futuros: bool,
    hasta: datetime,
    series: Series,
    intervalos: Mapping[str, str | None],
    mercado: Mercado,
    f2m: Criterio = Criterio.NO_APLICA,
    mundos: Mundos | None = None,
    asentados: Iterable[str] = (),
) -> Evaluacion:
    """The criteria of the result and, with a partial one, its range. ``sim`` is the line that
    is followed, with its ``mercado``: with doubtful minutes, that of the worst of its joint
    worlds (``mundos``); ``asentados``, the books of what the live mode has booked. Only a result
    that can be classified: a provisional one raises SinClasificar (F5E2A-18), and so does one
    with a worse world not booked yet (F5E2A-17), or with a minute of the windows of some world
    still without its state."""
    reason = provisional(sim, hasta)
    worse = mundos is not None and mundos.peor.linea.posicion.res < sim.posicion.res
    if reason is None and worse:
        reason = "a worse world is not booked yet"
    if reason is not None:
        raise SinClasificar(f"provisional: {reason}")
    own = ventanas(sim, plan, tiempos, futuros, hasta, mercado)
    others = (v for w in mundos.todos for v in w.tabla) if mundos is not None else ()
    tabla = tuple(dict.fromkeys((*own, *others)))  # each once, those of ``sim`` first
    lines = [(sim, mercado), *((w.linea, w.mercado) for w in (mundos.todos if mundos else ()))]
    found = descartes(lines, plan, tiempos, hasta, series) if futuros else {}
    f2 = f2_vela(sim, tabla, series, mundos, found)
    books = libros_de(sim, mundos, asentados)
    criterios = Criterios(f1(sim), f2, f2m, f3(sim, intervalos, books))
    # a range only for acotada: partial and nothing fails (§7.1); a failure is no_verificable
    parcial = Criterio.PARCIAL in criterios.all() and Criterio.FALLA not in criterios.all()
    ends = mundos.rango if mundos is not None else rango(sim)
    rests = dependencias(tabla, series, found, lines)
    return Evaluacion(criterios, ends if parcial else None, tabla, rests)


__all__ = [
    "Dependencia",
    "Evaluacion",
    "Series",
    "criterios_venta_polvo",
    "dependencias",
    "descartes",
    "es_operacion",
    "evaluar",
    "f1",
    "f2_micro",
    "f2_vela",
    "f3",
    "libros_de",
    "provisional",
    "rango",
    "sin_mark",
    "ventanas",
]
