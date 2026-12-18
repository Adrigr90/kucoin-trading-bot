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
(``kbot.sim.ramas``); an event without its inputs (a ``T_k`` without its mark or its rate
too, F5E2A-11), or a component with nothing to book, leaves the position in suspense and the
replay stops there.

Each event is booked with its ``t_con`` as the hour of the event (F5E2A-10). The decisions of
the system that book nothing (the trigger, the state of each order, the attempt) are events
of their own (``Memoria``), so that each branch keeps its memories (F5E2A-13). A component
without a bound lets each other branch go on by itself, with its own state, up to ``hasta``:
there it is bounded if all of them share the residual state (F5E2A-14, ``_horizonte``).
"""

from __future__ import annotations

import heapq
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import MappingProxyType

from kbot.core.decimal import RoundingEvent, accounting
from kbot.ledger.book import Book, aplicar
from kbot.ledger.events import Event
from kbot.sim.libros import Desconexion, LibroRecibido, libro_admisible
from kbot.sim.lote import (
    Comision,
    Libro,
    Lote,
    Spot,
    cancelar_entrada,
    entrada_futuros,
    entrada_spot,
)
from kbot.sim.marca import Canal, CanalSucesos, admitida, marca
from kbot.sim.orden import Suceso, componentes
from kbot.sim.ordenes import (
    Disparo,
    DisparoEntrada,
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
    Memoria,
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
from kbot.sim.ramas import Rama, Resolucion, resolver
from kbot.sim.tiempos import Recorrido, Tiempos

ZERO = Decimal(0)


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
    velas: tuple[VelaLast, ...] = ()  # the last as 1-minute candles: all, or those of the gaps
    # The replay of history with candles only (§7.2.5), said expressly: every candle is a source
    # and there are no operations. Otherwise a candle is a source only in a minute of a gap of
    # the event channels (02 §7.3.6), with or without operations (F5E3A-04).
    solo_velas: bool = False


@dataclass(frozen=True, slots=True)
class NivelStop:
    """A stop level consumed by the bridge (02 §7.4.6): valid from its ``tau_c``, never
    before, and strictly closer to the price than the one before (D13)."""

    desde: datetime  # its tau_c
    nivel: Decimal


@dataclass(frozen=True, slots=True)
class SalidaPlan:
    """A ``cierre`` consumed by the bridge (02 §7.4.6): decided at its ``tau_c``, it acts at
    ``tau_c + lambda`` on what is open then, and only reduces."""

    id: str
    t_d: datetime  # its tau_c
    causa: str  # objetivo_pasado, objetivo_no_representable, tiempo or invalidacion
    cantidad: Decimal  # authorized: all that was open; nothing increases a position


CAUSAS_SALIDA = frozenset(
    {"objetivo_pasado", "objetivo_no_representable", "tiempo", "invalidacion"}
)


@dataclass(frozen=True, slots=True)
class Plan:
    """An approved entry and its exits, as the gate gives them (§6.10), and what the bridge
    consumed later (02 §7.4.6): the stop levels and the ``cierre`` exits, each from its
    ``tau_c``. ``frescura`` is the F4 freshness of the last, needed with stop levels."""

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
    stops: tuple[NivelStop, ...] = ()
    salidas: tuple[SalidaPlan, ...] = ()
    frescura: timedelta | None = None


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
    disparo: Disparo | DisparoVela | DisparoEntrada | None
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
    salida: str | None = None  # the consumed cierre the exit ran for (02 §7.4.6), if any
    # The entry on its book, exact: executed notional and quantity; P_e is their quotient.
    entrada_media: tuple[Decimal, Decimal] | None = None


# Priorities at the same instant: the liquidation first (§7.2.5), then the rest, and the
# decisions of the system (memories, the trigger) after the market events; a change of an
# order itself (a new level of the stop, a new exit order) before the memories of its state.
_LIQ, _OTRO, _ORDEN, _MEM = 0, 1, 2, 3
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
    orden: Suceso | None  # None: a decision of the system, outside every component
    prioridad: int
    # Set off by the trigger of the stop: dropped by a line that knew the position closed
    # before the trigger (§7.2.5), each line with what it knows then (F5E2A-13).
    condicional: bool = False
    # The order of emission among items of one instant and priority (F5E4A-06, 07): level k
    # of the stop is 2k, and the trigger by level k, 2k + 1; the rest 0, by id as before.
    emision: int = 0


def _t_con(t_eco: datetime, t_lib: datetime, c: timedelta) -> datetime:
    return max(t_eco, t_lib) + c


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y%m%dT%H%M%S%fZ")


def _entrada(
    posicion: Posicion, plan: Plan, mercado: Mercado, t_x: datetime, V: timedelta
) -> tuple[Lote, str | None]:
    """The entry lot and the book it executed against, or None if nothing executed: the
    consumption carries what came before the entry too, so it does not say it (F5E2A-19)."""
    libro = libro_admisible(mercado.libros, mercado.desconexiones, mercado.pruebas_libro, t_x, V)
    if libro is None:
        lote = cancelar_entrada(plan.entrada, posicion.id, t_x, plan.reservada, posicion.consumo)
        return lote, None
    if isinstance(posicion.instrumento, Spot):
        lote = entrada_spot(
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
    else:
        lote = entrada_futuros(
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
    return lote, libro.book_id if lote.taken > 0 else None


def minutos_vela(
    mercado: Mercado, hasta: datetime, L: timedelta
) -> dict[datetime, datetime] | None:
    """The minutes whose last is taken from its candle (02 §7.3.6), each with the instant ``d``
    its first gap became known: None if every one is (the replay with candles only, said
    expressly), else those of the gaps of the event channels known by ``hasta``, from the
    minute of ``a - L`` to that of ``r`` (to that of ``hasta`` while it lasts), with or without
    operations (F5E3A-04). There, the operations released after ``d`` are not taken; those
    released by ``d`` were processed then and stay (C1)."""
    if mercado.solo_velas:
        return None
    minutes: dict[datetime, datetime] = {}
    for canal in mercado.canales:
        if not isinstance(canal, CanalSucesos):
            continue
        for hueco in canal.huecos:
            if hueco.d > hasta:
                continue
            first, last = hueco.minutos(L)
            last = _floor_minute(hasta) if last is None else last
            minute = first
            while minute <= last:
                minutes[minute] = min(minutes.get(minute, hueco.d), hueco.d)
                minute += _MINUTO
    return minutes


def _floor_minute(t: datetime) -> datetime:
    return t.replace(second=0, microsecond=0)


def _velas_de_hueco(velas: list[VelaLast], de_vela: dict[datetime, datetime]) -> None:
    """A candle of a minute of a gap is a source only once the gap is known: the feed releases
    it at its ``disponible_en`` or at the ``d`` of the first gap of its minute, the later (02
    §7.3.6). Released before, the live engine would take at ``d`` a datum of an earlier step,
    which no step can receive. Checked with the map of the first ``d`` known by ``hasta``, the
    same that selects the sources: a gap known later says nothing yet (F5E3A-02)."""
    for v in velas:
        d = de_vela.get(v.minuto)
        if d is not None and v.t_lib < d:
            raise MotorError("a candle of a gap is released once the gap is known")


def fuentes(
    mercado: Mercado, hasta: datetime, L: timedelta
) -> tuple[list[Operacion], list[VelaLast]]:
    """The operations and candles released by ``hasta``. A minute of a gap takes its candle,
    and its operations only if released by the instant the gap was known: what was processed
    before is settled, and the candle comes to it as a revision (02 §7.3.6). A candle that came
    more than 24 h after its minute is not a source (F5E3A-01): it stays in the market as
    evidence for the owner."""
    ops = [o for o in mercado.operaciones if o.t_lib <= hasta]
    velas = [v for v in mercado.velas if v.t_lib <= hasta]
    de_vela = minutos_vela(mercado, hasta, L)
    if de_vela is None:
        return ops, velas
    _velas_de_hueco(velas, de_vela)
    return (
        [o for o in ops if (d := de_vela.get(_floor_minute(o.tau))) is None or o.t_lib <= d],
        [v for v in velas if v.minuto in de_vela and admitida(v.minuto, v.disponible_en)],
    )


def _market_items(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    t_x0: datetime,
    t_act: datetime,
    hasta: datetime,
    L: timedelta,
) -> list[_Item]:
    items: list[_Item] = []
    ops, velas = fuentes(mercado, hasta, L)
    vela = None
    crossing = None
    if plan.objetivo is not None and plan.objetivo_id is not None:
        vela = cruce_objetivo_velas(velas, t_act, posicion.direccion, plan.objetivo)
        # A limit order resting in the market: both crossings stand in the economic order, and
        # the first there executes it. A candle known later with an earlier crossing does not
        # undo what is booked: it is late data, and it opens the revision (C1, F5E3A-03).
        crossing = cruce_objetivo(ops, t_act, posicion.direccion, plan.objetivo)
    if plan.objetivo is not None and plan.objetivo_id is not None and vela is not None:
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
    if plan.objetivo is not None and plan.objetivo_id is not None and crossing is not None:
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
    eleccion: tuple[tuple[str, int], ...] = (),
) -> Simulacion:
    """Replay one position with everything released up to ``hasta``: the last as operations,
    or as 1-minute candles where there are no operations (§7.2.5), never both.

    ``eleccion`` picks, by the key of a component (``Resolucion.clave``), the branch the line
    follows there (by default the one booked when the component is resolved). The live mode
    uses it once a bound shows that the worst branch is another one (F5E2A-14). A key that no
    component of the line has is ignored."""
    if mercado.solo_velas and mercado.operaciones:
        raise MotorError("a replay takes the last as operations or as candles, not both")
    if (
        not mercado.solo_velas
        and mercado.velas
        and not any(isinstance(canal, CanalSucesos) and canal.huecos for canal in mercado.canales)
    ):
        # Candles only with the gaps that say which minutes take them (02 §7.3.6), or in the
        # replay with candles only, said expressly (F5E3A-04).
        raise MotorError("a replay takes the last as operations or as candles, not both")
    lam, c, V = tiempos.lam, tiempos.c, tiempos.V
    t_x0 = plan.t_d + lam
    _validar(plan, posicion.direccion, t_x0 + c)
    w = marca(mercado.canales, hasta, tiempos.L, V) if mercado.canales else None
    if t_x0 > hasta:
        return Simulacion(posicion, None, (), (), None, None, None, False, w)
    consumo_antes = posicion.consumo
    lote, entry_book = _entrada(posicion, plan, mercado, t_x0, V)
    media = _media(consumo_antes, lote, entry_book)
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
    # F5-E4 takes whole cierres (F5E4A-01): after the entry, the position only shrinks, so a
    # cierre that authorizes what the entry left open never executes more than it authorizes.
    # In Spot, what is open rounded down to the step: what the gate authorizes (``close_quantity``),
    # all that can be sold; the rest, below a step, goes to dust by the exit's own rule, as with
    # the target (F5E4B-05). In Futures, every contract open.
    # A Spot position below a step has nothing to sell: the gate answers ``nada_que_cerrar`` and
    # the cierre is the dust closure, a cierre of 0 that the exit resolves as one ``cierre_polvo``
    # (F5E4B-05, residual). Anywhere else, a cierre of 0 is refused.
    consumed = [s for s in plan.salidas if s.t_d <= hasta]
    whole = _vendible(posicion) if consumed else None
    for s in consumed:
        if whole is None or s.cantidad < whole or (s.cantidad == 0 and whole > 0):
            raise MotorError(f"{s.id}: a cierre authorizes at least what the entry left open")
    # The stop supervised from t_con0; the target decided then and active from t_act (§7.2.2):
    # memories of the position, with the instant of each state (F5E2A-13).
    orders = [Orden(plan.stop_id, "stop", "supervisado", plan.stop, t_con0)]
    if plan.objetivo_id is not None:
        orders.append(Orden(plan.objetivo_id, "objetivo", "colocado", plan.objetivo, t_con0))
    posicion = replace(posicion, ordenes=tuple(orders))
    entry = replace(entry, posicion=posicion)
    base = _market_items(posicion, plan, mercado, t_x0, t_act, hasta, tiempos.L)
    if plan.objetivo_id is not None and t_act <= hasta:
        activo = Memoria(f"activo:{plan.objetivo_id}", t_act, plan.objetivo_id, "activo")
        base.append(_memoria(activo))
    # Each stop level from its consumption, while the stop is supervised (02 §7.4.6).
    for k, nivel in enumerate(plan.stops, 1):
        if nivel.desde <= hasta:  # a level consumed after hasta does not exist yet (F5E4A-02)
            moved = Memoria(
                f"nivel:{plan.stop_id}:{k}",
                nivel.desde,
                plan.stop_id,
                "supervisado",
                precio=nivel.nivel,
            )
            base.append(_Item(moved, nivel.desde, None, _ORDEN, emision=2 * k))
    disparo: Disparo | DisparoVela | DisparoEntrada | None
    ops, velas = fuentes(mercado, hasta, tiempos.L)
    niveles = tuple((n.desde, n.nivel) for n in plan.stops if n.desde <= hasta)
    por_vela = disparo_stop_velas(velas, t_con0, posicion.direccion, plan.stop, niveles)
    por_op = disparo_stop(ops, t_con0, posicion.direccion, plan.stop, niveles, plan.frescura)
    por_entrada = (
        DisparoEntrada(t_x0, t_con0, plan.stop)
        if media is not None and _pasado(media, posicion.direccion, plan.stop)
        else None
    )
    # One source per minute: the stop triggers at the release of the first crossing (F5-E3).
    candidatos = [
        d for d in (por_entrada, por_op, por_vela) if d is not None and d.instante <= hasta
    ]
    disparo = min(candidatos, key=lambda d: (d.instante, d.cruce)) if candidatos else None
    ctx = _Ctx(plan, mercado, tiempos, q, hasta, b_ramas, eleccion, None)
    # An exit only goes on if the system does not know the position closed by then: that is
    # decided on the line without any exit, whose events all come before it. What the exit
    # sets off is scheduled anyway: a branch that goes on by itself decides it with what it
    # knows (F5E2A-13, F5E2A-14).
    sin_salida = _linea(posicion, base, ctx, entry, False)

    def con(d: Disparo | DisparoVela | DisparoEntrada | None, s: SalidaPlan | None) -> _Run:
        momento = d.instante if d is not None else s.t_d if s is not None else hasta
        ok = sin_salida.cierre_t_con is None or sin_salida.cierre_t_con > momento
        return _linea(posicion, base, replace(ctx, disparo=d, salida=s), entry, ok)

    # A position has one market exit at a time (§7.2.2): the first known runs, the trigger of
    # the stop (known at its instant, when the line books it) or the first consumed cierre (at
    # its tau_c), the stop on a tie; the later ones find it on its way and add nothing (02
    # §7.4.6). Only a cierre consumed by hasta exists in the prefix, so nothing consumed later
    # changes a trigger already known (F5E4A-02).
    primera = next((s for s in plan.salidas if s.t_d <= hasta), None)
    sin_stop = sin_salida if primera is None else con(None, primera)
    if disparo is not None and (primera is None or disparo.instante <= primera.t_d):
        run = con(disparo, None)
    else:
        run = sin_stop
    disparo = run.disparo
    precautoria: tuple[Decimal, Decimal] | None = None
    if disparo is not None and disparo.precautoria:
        # The candle of the minute the supervision started: the crossing may have come
        # before it (no trigger) or after (the exit). Two alternatives (§7.2.5, §7.2.6):
        # without the same residual state, unbounded, and the exit stays booked.
        vigentes = _vigentes(mercado, hasta)
        if estado_residual(sin_stop.posicion, vigentes) != estado_residual(run.posicion, vigentes):
            run.sin_cota = True
        else:
            both = (sin_stop.posicion.res, run.posicion.res)
            precautoria = (max(both), min(both))
            if sin_stop.posicion.res < run.posicion.res:
                run = sin_stop  # the same residual state: the worst is booked
    recorrido = _recorrido(disparo, run, q, lam, c) if disparo is not None else None
    if w is not None and run.pendiente is not None:
        w = min(w, run.pendiente - _US)
    return Simulacion(
        run.posicion,
        lote,
        (entry, *run.asentados),
        tuple(run.resoluciones),
        disparo,
        recorrido,
        run.suspenso,
        run.sin_cota,
        w,
        tuple(b for b in (entry_book, *run.libros) if b is not None),
        precautoria,
        run.pendiente,
        run.incidente,
        run.salida,
        media,
    )


def _validar(plan: Plan, direccion: int, t_con0: datetime) -> None:
    """The levels and exits of the bridge (02 §7.4.6): each consumed after the entry is known
    and after the one before; the stop only closer (D13); each exit with its own order id."""
    if plan.stops and (plan.frescura is None or plan.frescura < timedelta(0)):
        raise MotorError("stop levels need the freshness of the last (F4)")
    antes, nivel = t_con0, plan.stop
    for n in plan.stops:
        if n.desde < antes:
            raise MotorError("a stop level is consumed at or after the entry and the level before")
        closer = n.nivel > nivel if direccion == 1 else n.nivel < nivel
        if n.nivel <= 0 or not closer:
            raise MotorError("a stop level is positive and strictly closer than the one before")
        antes, nivel = n.desde, n.nivel
    ids = {plan.entrada, plan.stop_id, plan.objetivo_id}
    antes = t_con0
    for s in plan.salidas:
        if not s.id or ":" in s.id or s.id in ids:
            raise MotorError(f"{s.id!r}: an exit needs its own order id")
        if s.t_d < antes:
            raise MotorError(
                f"{s.id}: an exit is consumed at or after the entry and the exit before"
            )
        if s.causa not in CAUSAS_SALIDA or s.cantidad < 0:
            raise MotorError(f"{s.id}: an exit has a known cause and a quantity")
        ids.add(s.id)
        antes = s.t_d


def _media(antes: Mapping, lote: Lote, libro: str | None) -> tuple[Decimal, Decimal] | None:
    """The entry on its book, exact (02 §7.4.6): the notional and the quantity it executed,
    from the consumption it added (which carries what came before, F5E2A-19)."""
    if libro is None or lote.taken <= 0:
        return None
    with accounting():
        pares = [(k[2], q - antes.get(k, ZERO)) for k, q in lote.consumo.items() if k[0] == libro]
        pares = [(precio, q) for precio, q in pares if q > 0]
        nocional = sum((precio * q for precio, q in pares), ZERO)
        cantidad = sum((q for _, q in pares), ZERO)
    if cantidad != lote.taken:
        raise MotorError("the entry consumption does not add up to what it executed")
    return nocional, cantidad


def _pasado(media: tuple[Decimal, Decimal], direccion: int, stop: Decimal) -> bool:
    """Whether the entry price is at or past the stop, ``d (P_e - P_s) <= 0``, exactly."""
    nocional, cantidad = media
    with accounting():
        frontera = stop * cantidad
    return nocional <= frontera if direccion == 1 else nocional >= frontera


def _book(book: Book, event: Event) -> Book:
    return aplicar(book, replace(event, event_id=f"sim:{event.key}"))[1]


@dataclass(frozen=True, slots=True)
class _Ctx:
    plan: Plan
    mercado: Mercado
    tiempos: Tiempos
    q: timedelta
    hasta: datetime
    b_ramas: int
    eleccion: tuple[tuple[str, int], ...]
    disparo: Disparo | DisparoVela | DisparoEntrada | None
    rama: bool = False  # a branch that goes on by itself (F5E2A-14): it never forks again
    salida: SalidaPlan | None = None  # the consumed cierre this line exits by (02 §7.4.6)


# Where a branch that goes on ends at the horizon: its position and the distance of the
# bounded components it met after it; None if it has no result there.
_Hoja = tuple[Posicion, Decimal] | None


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
    disparo: Disparo | DisparoVela | DisparoEntrada | None = (
        None  # the trigger, if this line had it
    )
    salida: str | None = None  # the consumed cierre, if this line exited by it
    # Each component of the line whose branches leave different residual states: its index,
    # the branch followed, and where each other branch ends at the horizon (F5E2A-14).
    abiertas: list[tuple[int, int, list[tuple[int, _Hoja]]]] = field(default_factory=list)


@dataclass
class _Estado:
    """A line being replayed: what a branch copies to go on by itself (F5E2A-14)."""

    run: _Run
    heap: list[tuple[datetime, int, int, str, _Item]]
    attempts: int = 0
    usados: frozenset[str] = frozenset()
    stop_ids: list[str] = field(default_factory=list)
    aplicados: list[Suceso] = field(default_factory=list)
    # Whether what the trigger sets off goes on in this line: decided for the line itself;
    # None in a branch that goes on by itself, which decides it with what it knows.
    disparo_ok: bool | None = None

    def copia(self) -> _Estado:
        run = replace(
            self.run,
            asentados=list(self.run.asentados),
            resoluciones=list(self.run.resoluciones),
            libros=list(self.run.libros),
            abiertas=[],
        )
        return _Estado(
            run,
            list(self.heap),
            self.attempts,
            self.usados,
            list(self.stop_ids),
            list(self.aplicados),
            None,
        )


def _vendible(posicion: Posicion) -> Decimal:
    """What a whole cierre must authorize: in Spot, what is open rounded down to the step."""
    abierto = posicion.abierto
    if isinstance(posicion.instrumento, Spot):
        with accounting():  # exact, never the caller's context (F5E4B-06)
            return abierto - abierto % posicion.instrumento.step
    return abierto


def _push(st: _Estado, item: _Item) -> None:
    key = (item.suceso.instante, item.prioridad, item.emision, item.suceso.id)
    heapq.heappush(st.heap, (*key, item))


def _memoria(suceso: Memoria, condicional: bool = False) -> _Item:
    return _Item(suceso, suceso.instante, None, _MEM, condicional)


def _disparada(st: _Estado, ctx: _Ctx) -> bool:
    """Whether the exit goes on in this line (the trigger of the stop, or a consumed cierre):
    decided for the line, or, in a branch going on by itself, if it did not know the position
    closed by then."""
    d, s, run = ctx.disparo, ctx.salida, st.run
    if d is None and s is None:
        return False
    if st.disparo_ok is not None:
        return st.disparo_ok
    momento = d.instante if d is not None else s.t_d  # type: ignore[union-attr]
    return run.cierre_t_con is None or run.cierre_t_con > momento


def _activo(st: _Estado, ctx: _Ctx, item: _Item) -> bool:
    return not item.condicional or _disparada(st, ctx)


def _linea(
    posicion: Posicion, base: Sequence[_Item], ctx: _Ctx, entry: Asentado, disparo_ok: bool
) -> _Run:
    st = _Estado(_Run(posicion, [], []), [], aplicados=[entry_suceso(entry)])
    st.disparo_ok = disparo_ok
    for item in base:
        _push(st, item)
    if ctx.disparo is not None or ctx.salida is not None:
        _disparar(st, ctx)
    run = _seguir(st, ctx)
    run.disparo = ctx.disparo if disparo_ok else None
    run.salida = ctx.salida.id if disparo_ok and ctx.salida is not None else None
    _horizonte(run, ctx)
    return run


def _seguir(st: _Estado, ctx: _Ctx) -> _Run:
    """Replay the line from its state until nothing is left or it waits."""
    run, delta, c = st.run, ctx.tiempos.delta, ctx.tiempos.c
    while st.heap:
        *_, first = heapq.heappop(st.heap)
        if not _activo(st, ctx, first):
            continue  # this line knew the position closed before the trigger
        if isinstance(first.suceso, Memoria):
            run.posicion = aplicar_suceso(run.posicion, first.suceso).posicion
            continue
        if first.orden is None:
            raise MotorError(f"{first.suceso.id}: a market event without its order data")
        horizon = first.suceso.instante + _VENTANA
        window = [
            h[-1]
            for h in st.heap
            if h[0] <= horizon and h[-1].orden is not None and _activo(st, ctx, h[-1])
        ]
        recent = [s for s in st.aplicados if s.instante >= first.suceso.instante - _VENTANA]
        by_id = {i.orden.id: i for i in (first, *window) if i.orden is not None}
        before = run.posicion

        def cambia(a: Suceso, b: Suceso, before: Posicion = before, by_id=by_id) -> bool:
            if a.id not in by_id or b.id not in by_id:
                return False  # already applied: not reopened (first version)
            return _cambia(before, by_id[a.id].suceso, by_id[b.id].suceso)

        data = [*recent, *(i.orden for i in by_id.values() if i.orden is not None)]
        comps = componentes(data, delta, cambia)
        mine = next((cp for cp in comps if any(x.id == first.orden.id for x in cp)), None)
        group = [first]
        if mine is not None:
            ids = {x.id for x in mine}
            group = [by_id[x.id] for x in mine if x.id in by_id]
            st.heap = [h for h in st.heap if h[-1].orden is None or h[-1].orden.id not in ids]
            heapq.heapify(st.heap)
        # The accounting date of what it books: when the last of them is known (F5E2A-10).
        t_con = max(_t_con(i.suceso.instante, i.t_lib, c) for i in group)
        if len(group) == 1:
            try:
                applied = aplicar_suceso(before, _con(first.suceso, t_con))
            except SinEntrada as missing:
                run.suspenso = str(missing)
                run.pendiente = first.suceso.instante
                run.incidente = (
                    isinstance(first.suceso, FundingTk)
                    and ctx.hasta - first.suceso.instante >= _INCIDENTE
                )
                return run
            run.posicion = applied.posicion
            settled = _asentado(group, applied.eventos, c, run.posicion, applied.redondeos)
            _tras(st, ctx, group, settled, before)
            continue
        res = resolver(
            before,
            [_con(i.suceso, t_con) for i in group],
            [*recent, *(i.orden for i in group if i.orden is not None)],
            delta,
            ctx.b_ramas,
            _vigentes(ctx.mercado, max(i.suceso.instante for i in group)),
        )
        k = len(run.resoluciones)
        clave = "+".join(sorted(i.suceso.id for i in group))
        res = replace(res, clave=clave)
        choice = _eleccion(res, ctx.eleccion)
        if choice is None or res.ramas is None:
            run.resoluciones.append(res)
            run.sin_cota = True
            run.suspenso = "una componente sin ninguna rama con resultado"
            run.pendiente = min(i.suceso.instante for i in group)
            return run
        if not res.acotada and not ctx.rama:
            # Each other branch goes on by itself with its own orders, up to the horizon: a
            # bound may come later, when they all reach the same residual state (F5E2A-14).
            otras: list[tuple[int, _Hoja]] = []
            for j, rama in enumerate(res.ramas):
                if j == choice:
                    continue
                if rama.posicion is None:
                    otras.append((j, None))
                    continue
                child = st.copia()
                _rama(child, ctx, group, rama, before)
                desde = len(child.run.resoluciones)
                otras.append((j, _hoja(_seguir(child, replace(ctx, rama=True)), desde)))
            run.abiertas.append((k, choice, otras))
        run.resoluciones.append(replace(res, eleccion=choice))
        run.sin_cota = run.sin_cota or not res.acotada
        _rama(st, ctx, group, res.ramas[choice], before)
    return run


def _eleccion(res: Resolucion, eleccion: tuple[tuple[str, int], ...]) -> int | None:
    """The branch the line follows: the one asked for, if it has a result, or the booked one."""
    if res.ramas is None or res.asentada is None:
        return None
    default = next(j for j, rama in enumerate(res.ramas) if rama is res.asentada)
    asked = dict(eleccion).get(res.clave or "")
    if res.acotada or asked is None or not 0 <= asked < len(res.ramas):
        return default
    return asked if res.ramas[asked].posicion is not None else default


def _rama(st: _Estado, ctx: _Ctx, group: Sequence[_Item], rama: Rama, before: Posicion) -> None:
    if rama.posicion is None:
        raise MotorError("a branch without a result cannot be followed")
    st.run.posicion = rama.posicion
    settled = _asentado(group, rama.eventos, ctx.tiempos.c, rama.posicion, rama.redondeos)
    _tras(st, ctx, group, settled, before)


def _tras(
    st: _Estado, ctx: _Ctx, group: Sequence[_Item], settled: Asentado, before: Posicion
) -> None:
    """What follows a booked event or component: the order, the books, the closing, and the
    next attempt of an exit that left something open."""
    run = st.run
    st.aplicados.extend(i.orden for i in group if i.orden is not None)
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
        return
    for item in group:
        if isinstance(item.suceso, SalidaMercado):
            if item.suceso.libro is not None:
                st.usados = st.usados | {item.suceso.libro.book_id}
            _next_attempt(st, ctx, item.suceso.instante)


def _disparar(st: _Estado, ctx: _Ctx) -> None:
    """What the exit sets off, scheduled from the start so that it competes with what comes
    before it: its memories, its first attempt (or the wait for a book) and the cancellation
    of the target. The exit is the trigger of the stop, or a consumed cierre (02 §7.4.6),
    which ends the supervision of the stop and is born as its own exit order. Each item is
    dropped by a line that knew the position closed before it (``_disparada``)."""
    d, s, plan, m = ctx.disparo, ctx.salida, ctx.plan, ctx.mercado
    lam, V, hasta = ctx.tiempos.lam, ctx.tiempos.V, ctx.hasta
    if d is not None:
        stop = plan.stop_id
        trigger = Memoria(f"disparado:{stop}", d.instante, stop, "disparado", disparo=d.cruce)
        # Right after the level that triggered it and before the next one consumed at the same
        # reading, which finds it triggered and keeps its price (F5E4A-07).
        tied = any(n.desde == d.instante for n in plan.stops if n.desde <= hasta)
        prioridad, emision = (_ORDEN, 2 * d.tramo + 1) if tied else (_MEM, 0)
        _push(st, _Item(trigger, d.instante, None, prioridad, True, emision))
        t_d, conocida = d.instante + ctx.q, d.instante
    elif s is not None:
        stop, t_d, conocida = s.id, s.t_d, s.t_d
        ended = Memoria(f"fin:{plan.stop_id}", t_d, plan.stop_id, None)
        _push(st, _memoria(ended, True))
        born = Memoria(f"alta:{stop}", t_d, stop, "colocado", 1, tipo="salida")
        _push(st, _Item(born, t_d, None, _ORDEN, True))
    else:
        return
    t_x = t_d + lam
    if t_x <= hasta:
        first = primer_intento(m.libros, m.desconexiones, m.pruebas_libro, t_x, V)
        if first is not None:
            _intento(st, ctx, t_x, first.libro, True)
        else:
            # Decided, with no admissible book at its t_x: it waits for one (§7.2.5).
            _push(st, _memoria(Memoria(f"colocado:{stop}:1", t_d, stop, "colocado", 1), True))
            _push(st, _memoria(Memoria(f"pendiente:{stop}:1", t_x, stop, "pendiente", 1), True))
            _next_attempt(st, ctx, t_x, True)
    else:
        st.run.espera_desde = conocida
        if t_d <= hasta:
            _push(st, _memoria(Memoria(f"colocado:{stop}:1", t_d, stop, "colocado", 1), True))
    if plan.objetivo_id is not None and t_d <= hasta:
        target = plan.objetivo_id
        cancelling = Memoria(f"en_cancelacion:{target}", t_d, target, "en_cancelacion")
        _push(st, _memoria(cancelling, True))
        if t_d + lam <= hasta:
            sid = f"cancelacion:{target}"
            cancel = Cancelacion(sid, t_d + lam, target)
            _push(st, _Item(cancel, t_d + lam, Suceso(sid, t_d + lam), _OTRO, True))


def _intento(
    st: _Estado, ctx: _Ctx, t_x: datetime, libro: Libro, condicional: bool = False
) -> None:
    """An attempt of the exit (the stop, or a consumed cierre): decided at ``t_x - lambda``,
    acting at ``t_x``."""
    plan = ctx.plan
    orden = ctx.salida.id if ctx.salida is not None else plan.stop_id
    st.attempts += 1
    n = st.attempts
    sid = f"stop:{n}" if ctx.salida is None else f"{orden}:{n}"
    antes = frozenset(st.stop_ids[-1:])
    st.stop_ids.append(sid)
    decided = t_x - ctx.tiempos.lam
    placed = Memoria(f"colocado:{sid}", decided, orden, "colocado", n)
    _push(st, _memoria(placed, condicional))
    salida = SalidaMercado(sid, t_x, orden, libro, plan.comision, intento=n)
    _push(st, _Item(salida, t_x, Suceso(sid, t_x, antes=antes), _OTRO, condicional))


def _next_attempt(st: _Estado, ctx: _Ctx, desde: datetime, condicional: bool = False) -> None:
    m, lam, V = ctx.mercado, ctx.tiempos.lam, ctx.tiempos.V
    nxt = siguiente_intento(m.libros, m.desconexiones, m.pruebas_libro, desde, st.usados, V, lam)
    if nxt is None or nxt.t_x > ctx.hasta:
        st.run.espera_desde = st.run.espera_desde or desde
        return
    _intento(st, ctx, nxt.t_x, nxt.libro, condicional)


def _hoja(run: _Run, desde: int) -> _Hoja:
    """Where a branch that went on ends: no result if it waits, or if a component it met is
    not bounded; otherwise its position and the distance of those it met."""
    if run.suspenso is not None:
        return None
    met = run.resoluciones[desde:]
    if any(not r.acotada or r.mejor is None or r.peor is None for r in met):
        return None
    with accounting():
        gap = sum(
            (r.mejor - r.peor for r in met if r.mejor is not None and r.peor is not None), ZERO
        )
    return run.posicion, gap


def _horizonte(run: _Run, ctx: _Ctx) -> None:
    """Each component left open, at the horizon: bounded once every branch, gone on by itself,
    has a result and they all share the residual state, with the books still the last
    admissible now (§7.2.6; F5E2A-14). Its range is then [best, worst] of where they end, and
    ``peor_rama`` the worst of them, the followed one if it is."""
    if ctx.rama:
        return
    vigentes = _vigentes(ctx.mercado, ctx.hasta)
    main: _Hoja = (run.posicion, ZERO) if run.suspenso is None else None
    for k, choice, otras in run.abiertas:
        hojas = [(choice, main), *otras]
        ends = [(j, h) for j, h in hojas if h is not None]
        if len(ends) != len(hojas):
            continue
        if len({estado_residual(p, vigentes) for _, (p, _) in ends}) != 1:
            continue
        with accounting():
            mejor = max(p.res + gap for _, (p, gap) in ends)
        peor = min(p.res for _, (p, _) in ends)
        peor_rama = (
            choice if run.posicion.res == peor else next(j for j, (p, _) in ends if p.res == peor)
        )
        run.resoluciones[k] = replace(
            run.resoluciones[k], acotada=True, mejor=mejor, peor=peor, peor_rama=peor_rama
        )
    run.sin_cota = any(not r.acotada for r in run.resoluciones)


def _con(suceso: SucesoEconomico, at: datetime) -> SucesoEconomico:
    """The event with its accounting date, if it books anything (F5E2A-10)."""
    if isinstance(suceso, (Cancelacion, Memoria)):
        return suceso
    return replace(suceso, contable=at)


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
    "CAUSAS_SALIDA",
    "Asentado",
    "Mercado",
    "MotorError",
    "NivelStop",
    "Plan",
    "SalidaPlan",
    "Simulacion",
    "TasaFunding",
    "ValorMark",
    "simular",
]
