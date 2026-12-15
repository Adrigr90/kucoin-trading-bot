"""The simulation of one position over released data (02 §7.2.2 to §7.2.6). First version:
a replay of everything released up to ``hasta``, one position, one instrument.

The entry acts at ``t_x = t_d + lambda`` with the admissible book of ``t_x`` (or is cancelled
and releases its reservation). The system knows it at ``t_con = t_x + c``: from then the stop
is supervised and the target is decided, active from ``t_act = t_con + lambda``. After that,
the economic events (§7.2.6, «Los sucesos») apply to the position in the order of their
economic hours, the liquidation before anything else at the same instant:

* the target crossed by the first operation after ``t_act`` (``kbot.sim.ordenes``);
* each released mark, which liquidates a Futures position if it reaches ``P_liq(M_act)``;
* each ``T_k`` after the entry, with its rate and the mark of ``T_k``;
* the stop: triggered at the release of the first operation that crosses it, decided at
  ``t_d = t_lib + q``, acting at ``t_x = t_d + lambda``; each attempt with the admissible book
  of its ``t_x``, and the rest, or the attempt without a book, waits for a new book; the
  cancellation of the target, decided at that ``t_d`` and effective at ``t_d + lambda``.

The stop only triggers while the system does not know the position closed: an event that
closes it with ``t_con`` before the trigger cancels the stop. The events whose order is
unknown (``kbot.sim.orden``) form a component, resolved by its branches
(``kbot.sim.ramas``); an event without its inputs, or a component with nothing to book,
leaves the position in suspense and the replay stops there.
"""

from __future__ import annotations

import heapq
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import MappingProxyType

from kbot.core.decimal import RoundingEvent
from kbot.ledger.book import Book, aplicar
from kbot.ledger.events import Event
from kbot.sim.libros import Desconexion, LibroRecibido, libro_admisible
from kbot.sim.lote import (
    Comision,
    Lote,
    Spot,
    cancelar_entrada,
    entrada_futuros,
    entrada_spot,
)
from kbot.sim.marca import Canal, marca
from kbot.sim.orden import Suceso, componentes
from kbot.sim.ordenes import (
    Disparo,
    DisparoVela,
    Operacion,
    VelaLast,
    cruce_objetivo,
    cruce_objetivo_velas,
    disparo_stop,
    disparo_stop_velas,
    primer_intento,
    siguiente_intento,
)
from kbot.sim.posicion import (
    Cancelacion,
    FundingTk,
    Limitada,
    MarkLiquidacion,
    Orden,
    Posicion,
    SalidaMercado,
    SinEntrada,
    SucesoEconomico,
    aplicar_suceso,
    contable,
    estado_residual,
    liquida,
)
from kbot.sim.ramas import Resolucion, resolver
from kbot.sim.tiempos import Recorrido, Tiempos


class MotorError(ValueError):
    """Inputs the replay cannot use."""


@dataclass(frozen=True, slots=True)
class ValorMark:
    tau: datetime
    valor: Decimal
    t_lib: datetime


@dataclass(frozen=True, slots=True)
class TasaFunding:
    t_k: datetime
    tasa: Decimal
    t_lib: datetime | None = None  # its release; None: at T_k


@dataclass(frozen=True, slots=True)
class Mercado:
    """What the replay reads of one instrument, already released (``t_lib``, §7.2.3)."""

    operaciones: tuple[Operacion, ...] = ()
    marks: tuple[ValorMark, ...] = ()
    libros: tuple[LibroRecibido, ...] = ()
    pruebas_libro: tuple[datetime, ...] = ()
    desconexiones: tuple[Desconexion, ...] = ()
    funding: tuple[TasaFunding, ...] = ()
    # The settlements T_k expected (the schedule of the instrument): a T_k without its rate is
    # still expected (F5E2A-11). Each rate's T_k is expected too.
    tks: tuple[datetime, ...] = ()
    canales: tuple[Canal, ...] = ()  # the last and the mark of the instrument, for W
    velas: tuple[VelaLast, ...] = ()  # replay with candles: the last as 1-minute candles


@dataclass(frozen=True, slots=True)
class Plan:
    """An approved entry and its exits, as the gate gives them (§6.10)."""

    entrada: str
    stop_id: str
    t_d: datetime
    aprobada: Decimal  # base units in Spot, contracts in Futures
    reservada: Decimal
    stop: Decimal
    comision: Comision
    objetivo_id: str | None = None
    objetivo: Decimal | None = None
    r_mod: Decimal | None = None  # Futures: MMR of the tier at opening + LFR^mod (§6.3)


@dataclass(frozen=True, slots=True)
class Asentado:
    """An economic event of the main line, with its two chronologies (§7.2.4)."""

    suceso: str
    t_eco: datetime
    t_lib: datetime
    t_con: datetime
    eventos: tuple[Event, ...]
    # The position just after it: what is settled when it is the last booked (live mode).
    posicion: Posicion | None = field(default=None, compare=False)
    redondeos: tuple[RoundingEvent, ...] = ()  # the simulator's own roundings (§6.9.4)


@dataclass(frozen=True, slots=True)
class Simulacion:
    posicion: Posicion
    entrada: Lote | None  # None: its t_x is after hasta
    asentados: tuple[Asentado, ...]
    resoluciones: tuple[Resolucion, ...]
    disparo: Disparo | DisparoVela | None
    recorrido: Recorrido | None
    suspenso: str | None  # what the position waits for, if it is in suspense
    sin_cota: bool
    procesado_hasta: datetime | None = None  # W at hasta: everything up to it is processed
    libros: tuple[str, ...] = ()  # the books of the market executions, entry first (F3)
    precautoria: tuple[Decimal, Decimal] | None = None  # [best, worst] of a bounded one
    # The instant of the first event not processed, in suspense (F5E2A-11): nothing from it
    # on is processed, so ``procesado_hasta`` stays before it.
    pendiente: datetime | None = None
    incidente: bool = False  # a T_k still without its mark or rate 24 h later (§7.2.8)


# Priorities at the same instant: the liquidation first (§7.2.5), then the rest.
_LIQ, _OTRO = 0, 1
# Beyond two minutes the order is known by the minutes (with delta below a minute).
_VENTANA = timedelta(minutes=2)
_MINUTO = timedelta(minutes=1)
_MEDIO_MINUTO = timedelta(seconds=30)  # stands for a candle minute in the order (delta < 30 s)
_CLOSES_BY_EXIT = frozenset({"venta_spot", "cierre_futures", "cierre_polvo"})
_US = timedelta(microseconds=1)
_INCIDENTE = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class _Item:
    suceso: SucesoEconomico
    t_lib: datetime
    orden: Suceso
    prioridad: int


def _t_con(t_eco: datetime, t_lib: datetime, c: timedelta) -> datetime:
    return max(t_eco, t_lib) + c


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y%m%dT%H%M%S%fZ")


def _entrada(posicion: Posicion, plan: Plan, mercado: Mercado, t_x: datetime, V: timedelta):
    libro = libro_admisible(mercado.libros, mercado.desconexiones, mercado.pruebas_libro, t_x, V)
    if libro is None:
        return cancelar_entrada(plan.entrada, posicion.id, t_x, plan.reservada, posicion.consumo)
    if isinstance(posicion.instrumento, Spot):
        return entrada_spot(
            plan.entrada,
            posicion.id,
            t_x,
            libro,
            posicion.consumo,
            posicion.instrumento,
            plan.aprobada,
            plan.reservada,
            plan.comision,
        )
    return entrada_futuros(
        plan.entrada,
        posicion.id,
        t_x,
        libro,
        posicion.consumo,
        posicion.instrumento,
        posicion.direccion,
        int(plan.aprobada),
        plan.reservada,
        plan.comision,
    )


def _market_items(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    t_x0: datetime,
    t_act: datetime,
    hasta: datetime,
) -> list[_Item]:
    items: list[_Item] = []
    ops = [o for o in mercado.operaciones if o.t_lib <= hasta]
    if plan.objetivo is not None and plan.objetivo_id is not None and mercado.velas:
        velas = [v for v in mercado.velas if v.t_lib <= hasta]
        vela = cruce_objetivo_velas(velas, t_act, posicion.direccion, plan.objetivo)
        if vela is not None:
            # With a candle its economic hour is its minute, an interval: the minute stands for
            # it in the order (it competes with all of its minute), and the ledger event takes
            # the end of the minute, the first instant it surely happened (§7.2.5).
            stamp = _stamp(vela.minuto)
            sid = f"objetivo:vela:{stamp}"
            items.append(
                _Item(
                    Limitada(
                        sid,
                        vela.minuto + _MEDIO_MINUTO,
                        plan.objetivo_id,
                        plan.objetivo,
                        f"vela:{stamp}",
                        plan.comision,
                    ),
                    vela.t_lib,
                    Suceso(sid, vela.minuto + _MEDIO_MINUTO, "last"),
                    _OTRO,
                )
            )
    elif plan.objetivo is not None and plan.objetivo_id is not None:
        crossing = cruce_objetivo(ops, t_act, posicion.direccion, plan.objetivo)
        if crossing is not None:
            sid = f"objetivo:op:{crossing.secuencia}"
            items.append(
                _Item(
                    Limitada(
                        sid,
                        crossing.tau,
                        plan.objetivo_id,
                        plan.objetivo,
                        f"op:{crossing.secuencia}",
                        plan.comision,
                    ),
                    crossing.t_lib,
                    Suceso(sid, crossing.tau, "last", crossing.secuencia),
                    _OTRO,
                )
            )
    if posicion.spot:
        return items
    marks = [m for m in mercado.marks if m.t_lib <= hasta]
    if plan.r_mod is None:
        raise MotorError("a Futures plan needs r_mod for its liquidation")
    for m in marks:
        if m.tau < t_x0:
            continue
        sid = f"mark:{_stamp(m.tau)}"
        items.append(
            _Item(
                MarkLiquidacion(sid, m.tau, m.valor, plan.r_mod),
                m.t_lib,
                Suceso(sid, m.tau, "mark"),
                _LIQ,
            )
        )
    by_tau = {m.tau: m for m in marks}
    rates = {f.t_k: f for f in mercado.funding if _lib(f) <= hasta}
    previous: frozenset[str] = frozenset()
    for t_k in sorted({*mercado.tks, *(f.t_k for f in mercado.funding)}):
        if t_k <= t_x0 or t_k > hasta:
            continue  # before the first execution, or not due yet
        # A T_k due without its rate or its mark is kept, and leaves the position in suspense
        # at T_k until they are released (F5E2A-11, §7.2.8).
        rate, mark = rates.get(t_k), by_tau.get(t_k)
        sid = f"funding:{_stamp(t_k)}"
        released = max(_lib(rate), mark.t_lib) if rate is not None and mark is not None else t_k
        items.append(
            _Item(
                FundingTk(
                    sid,
                    t_k,
                    rate.tasa if rate is not None else None,
                    mark.valor if mark is not None else None,
                ),
                released,
                Suceso(sid, t_k, antes=previous),  # each T_k after the one before (C25)
                _OTRO,
            )
        )
        previous = frozenset({sid})
    return items


def _lib(rate: TasaFunding) -> datetime:
    return rate.t_lib if rate.t_lib is not None else rate.t_k


def simular(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    b_ramas: int,
) -> Simulacion:
    """Replay one position with everything released up to ``hasta``: the last as operations,
    or as 1-minute candles where there are no operations (§7.2.5), never both."""
    if mercado.operaciones and mercado.velas:
        raise MotorError("a replay takes the last as operations or as candles, not both")
    lam, c, V = tiempos.lam, tiempos.c, tiempos.V
    t_x0 = plan.t_d + lam
    w = marca(mercado.canales, hasta, tiempos.L, V) if mercado.canales else None
    if t_x0 > hasta:
        return Simulacion(posicion, None, (), (), None, None, None, False, w)
    lote = _entrada(posicion, plan, mercado, t_x0, V)
    book = posicion.book
    # The ledger books the entry at its t_con (F5E2A-10).
    events = tuple(contable(event, t_x0 + c) for event in lote.events)
    for event in events:
        book = _book(book, event)
    entry = Asentado("entrada", t_x0, t_x0, t_x0 + c, events, redondeos=lote.trace)
    posicion = replace(posicion, book=book, consumo=MappingProxyType(dict(lote.consumo)))
    if lote.cancelled:
        entry = replace(entry, posicion=posicion)
        return Simulacion(posicion, lote, (entry,), (), None, None, None, False, w)
    t_con0 = t_x0 + c
    t_act = t_con0 + lam
    orders = [Orden(plan.stop_id, "stop", "supervisado", plan.stop)]
    if plan.objetivo_id is not None:
        orders.append(Orden(plan.objetivo_id, "objetivo", "activo", plan.objetivo))
    posicion = replace(posicion, ordenes=tuple(orders))
    entry = replace(entry, posicion=posicion)
    base = _market_items(posicion, plan, mercado, t_x0, t_act, hasta)
    disparo: Disparo | DisparoVela | None
    precautoria: tuple[Decimal, Decimal] | None = None
    if mercado.velas:
        velas = [v for v in mercado.velas if v.t_lib <= hasta]
        disparo = disparo_stop_velas(velas, t_con0, posicion.direccion, plan.stop)
    else:
        ops = [o for o in mercado.operaciones if o.t_lib <= hasta]
        disparo = disparo_stop(ops, t_con0, posicion.direccion, plan.stop)
    # The stop only triggers if the system does not know the position closed by then: that
    # is decided on the line without the stop, whose events all come before its trigger.
    run = _linea(posicion, plan, mercado, base, None, tiempos, q, hasta, b_ramas, entry)
    if disparo is not None and (run.cierre_t_con is None or run.cierre_t_con > disparo.instante):
        sin_stop = run
        run = _linea(posicion, plan, mercado, base, disparo, tiempos, q, hasta, b_ramas, entry)
        if disparo.precautoria:
            # The candle of the minute the supervision started: the crossing may have come
            # before it (no trigger) or after (the exit). Two alternatives (§7.2.5, §7.2.6):
            # without the same residual state, unbounded, and the exit stays booked.
            vigentes = _vigentes(mercado, hasta)
            if estado_residual(sin_stop.posicion, vigentes) != estado_residual(
                run.posicion, vigentes
            ):
                run.sin_cota = True
            else:
                both = (sin_stop.posicion.res, run.posicion.res)
                precautoria = (max(both), min(both))
                if sin_stop.posicion.res < run.posicion.res:
                    run = sin_stop  # the same residual state: the worst is booked
    else:
        disparo = None
    recorrido = _recorrido(disparo, run, q, lam, c) if disparo is not None else None
    entry_book = next(iter(lote.consumo), (None,))[0]  # the book of the entry
    if w is not None and run.pendiente is not None:
        w = min(w, run.pendiente - _US)
    return Simulacion(
        run.posicion,
        lote,
        (entry, *run.asentados),
        run.resoluciones,
        disparo,
        recorrido,
        run.suspenso,
        run.sin_cota,
        w,
        tuple(b for b in (entry_book, *run.libros) if b is not None),
        precautoria,
        run.pendiente,
        run.incidente,
    )


def _book(book: Book, event: Event) -> Book:
    return aplicar(book, replace(event, event_id=f"sim:{event.key}"))[1]


@dataclass
class _Run:
    posicion: Posicion
    asentados: list[Asentado]
    resoluciones: list[Resolucion]
    suspenso: str | None = None
    sin_cota: bool = False
    cierre_t_con: datetime | None = None
    salida_t_x: datetime | None = None  # the t_x of the attempt that closed by the stop
    espera_desde: datetime | None = None
    libros: list[str] = field(default_factory=list)
    pendiente: datetime | None = None
    incidente: bool = False


def _linea(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    base: Sequence[_Item],
    disparo: Disparo | DisparoVela | None,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    b_ramas: int,
    entry: Asentado,
) -> _Run:
    lam, c, V, delta = tiempos.lam, tiempos.c, tiempos.V, tiempos.delta
    run = _Run(posicion, [], [])
    heap: list[tuple[datetime, int, str, _Item]] = []

    def push(item: _Item) -> None:
        heapq.heappush(heap, (item.suceso.instante, item.prioridad, item.suceso.id, item))

    for item in base:
        push(item)
    attempts = 0
    usados: frozenset[str] = frozenset()
    stop_ids: list[str] = []

    def attempt(t_x: datetime, libro) -> None:
        nonlocal attempts
        attempts += 1
        sid = f"stop:{attempts}"
        antes = frozenset(stop_ids[-1:])
        stop_ids.append(sid)
        push(
            _Item(
                SalidaMercado(sid, t_x, plan.stop_id, libro, plan.comision),
                t_x,
                Suceso(sid, t_x, antes=antes),
                _OTRO,
            )
        )

    if disparo is not None:
        t_d = disparo.instante + q
        t_x = t_d + lam
        if t_x <= hasta:
            first = primer_intento(
                mercado.libros, mercado.desconexiones, mercado.pruebas_libro, t_x, V
            )
            if first is not None:
                attempt(t_x, first.libro)
            else:
                _next_attempt(run, mercado, t_x, usados, V, lam, hasta, attempt)
        else:
            run.espera_desde = disparo.instante
        if plan.objetivo_id is not None and t_d + lam <= hasta:
            sid = f"cancelacion:{plan.objetivo_id}"
            push(
                _Item(
                    Cancelacion(sid, t_d + lam, plan.objetivo_id),
                    t_d + lam,
                    Suceso(sid, t_d + lam),
                    _OTRO,
                )
            )

    applied_order: list[Suceso] = [entry_suceso(entry)]
    while heap:
        _, _, _, first_item = heapq.heappop(heap)
        horizon = first_item.suceso.instante + _VENTANA
        window = [h[3] for h in heap if h[0] <= horizon]
        recent = [s for s in applied_order if s.instante >= first_item.suceso.instante - _VENTANA]
        by_id = {i.orden.id: i for i in (first_item, *window)}
        before = run.posicion

        def cambia(a: Suceso, b: Suceso, before: Posicion = before, by_id=by_id) -> bool:
            if a.id not in by_id or b.id not in by_id:
                return False  # already applied: not reopened (first version)
            return _cambia(before, by_id[a.id].suceso, by_id[b.id].suceso)

        data = [*recent, *(i.orden for i in by_id.values())]
        comps = componentes(data, delta, cambia)
        mine = next((cp for cp in comps if any(x.id == first_item.orden.id for x in cp)), None)
        group = [first_item]
        if mine is not None:
            ids = {x.id for x in mine}
            group = [by_id[x.id] for x in mine if x.id in by_id]
            heap = [h for h in heap if h[3].orden.id not in ids]
            heapq.heapify(heap)
        # The accounting date of what it books: when the last of them is known (F5E2A-10).
        t_con = max(_t_con(i.suceso.instante, i.t_lib, c) for i in group)
        if len(group) == 1:
            try:
                applied = aplicar_suceso(before, _con(first_item.suceso, t_con))
            except SinEntrada as missing:
                run.suspenso = str(missing)
                run.pendiente = first_item.suceso.instante
                run.incidente = (
                    isinstance(first_item.suceso, FundingTk)
                    and hasta - first_item.suceso.instante >= _INCIDENTE
                )
                return run
            run.posicion = applied.posicion
            settled = _asentado(group, applied.eventos, c, run.posicion, applied.redondeos)
        else:
            res = resolver(
                before,
                [_con(i.suceso, t_con) for i in group],
                [*recent, *(i.orden for i in group)],
                delta,
                b_ramas,
                _vigentes(mercado, max(i.suceso.instante for i in group)),
            )
            run.resoluciones.append(res)
            run.sin_cota = run.sin_cota or not res.acotada
            if res.asentada is None or res.asentada.posicion is None:
                run.suspenso = "una componente sin ninguna rama con resultado"
                run.pendiente = min(i.suceso.instante for i in group)
                return run
            run.posicion = res.asentada.posicion
            settled = _asentado(
                group, res.asentada.eventos, c, run.posicion, res.asentada.redondeos
            )
        applied_order.extend(i.orden for i in group)
        run.asentados.append(settled)
        run.libros.extend(
            i.suceso.libro.book_id
            for i in group
            if isinstance(i.suceso, SalidaMercado) and i.suceso.libro is not None
        )
        if before.abierto != 0 and run.posicion.cerrada and run.cierre_t_con is None:
            run.cierre_t_con = settled.t_con
            exits = [i.suceso.instante for i in group if isinstance(i.suceso, SalidaMercado)]
            if exits and any(e.name in _CLOSES_BY_EXIT for e in settled.eventos):
                run.salida_t_x = max(exits)
        if run.posicion.cerrada:
            continue
        for item in group:
            if isinstance(item.suceso, SalidaMercado):
                if item.suceso.libro is not None:
                    usados = usados | {item.suceso.libro.book_id}
                _next_attempt(run, mercado, item.suceso.instante, usados, V, lam, hasta, attempt)
    return run


def _con(suceso: SucesoEconomico, at: datetime) -> SucesoEconomico:
    """The event with its accounting date, if it books anything (F5E2A-10)."""
    return suceso if isinstance(suceso, Cancelacion) else replace(suceso, contable=at)


def _cambia(before: Posicion, a: SucesoEconomico, b: SucesoEconomico) -> bool:
    """Whether the order of two events changes the result or the residual state, from the
    state before them. A mark that liquidates in neither order changes nothing."""
    for mark, other in ((a, b), (b, a)):
        if isinstance(mark, MarkLiquidacion):
            try:
                after_other = aplicar_suceso(before, other).posicion
            except SinEntrada:
                return True
            if not liquida(before, mark.mark, mark.r_mod) and not liquida(
                after_other, mark.mark, mark.r_mod
            ):
                return False
    outcomes = []
    for first, second in ((a, b), (b, a)):
        try:
            mid = aplicar_suceso(before, first).posicion
            end = aplicar_suceso(mid, second).posicion
        except SinEntrada:
            return True
        outcomes.append((estado_residual(end, frozenset(k[0] for k in end.consumo)), end.res))
    return outcomes[0] != outcomes[1]


def _vigentes(mercado: Mercado, at: datetime) -> frozenset[str]:
    """The book still the last one received by ``at``: its consumed liquidity matters."""
    known = [r for r in mercado.libros if r.disponible_en <= at]
    return frozenset({known[-1].libro.book_id}) if known else frozenset()


def entry_suceso(entry: Asentado) -> Suceso:
    return Suceso("entrada", entry.t_eco)


def _asentado(
    group: Sequence[_Item],
    events: tuple[Event, ...],
    c: timedelta,
    posicion: Posicion,
    redondeos: tuple[RoundingEvent, ...] = (),
) -> Asentado:
    """One event, or a whole component: known when the last of them is (§7.2.4)."""
    t_eco = max(i.suceso.instante for i in group)
    t_lib = max(i.t_lib for i in group)
    t_con = max(_t_con(i.suceso.instante, i.t_lib, c) for i in group)
    return Asentado(
        "+".join(i.suceso.id for i in group), t_eco, t_lib, t_con, events, posicion, redondeos
    )


def _next_attempt(run, mercado, desde, usados, V, lam, hasta, attempt) -> None:
    nxt = siguiente_intento(
        mercado.libros, mercado.desconexiones, mercado.pruebas_libro, desde, usados, V, lam
    )
    if nxt is None or nxt.t_x > hasta:
        run.espera_desde = run.espera_desde or desde
        return
    attempt(nxt.t_x, nxt.libro)


def _recorrido(
    disparo: Disparo | DisparoVela, run: _Run, q: timedelta, lam: timedelta, c: timedelta
):
    t_d = disparo.instante + q
    cruce, disponible = disparo.cruce, disparo.disponible_en
    if run.salida_t_x is not None:
        return Recorrido(
            cruce, disponible, disparo.instante, t_d, run.salida_t_x, run.salida_t_x + c
        )
    return Recorrido(
        cruce,
        disponible,
        disparo.instante,
        t_d,
        espera="libro",
        espera_desde=run.espera_desde or disparo.instante,
    )


__all__ = [
    "Asentado",
    "Mercado",
    "MotorError",
    "Plan",
    "Simulacion",
    "TasaFunding",
    "ValorMark",
    "simular",
]
