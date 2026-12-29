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
from bisect import bisect_left
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import MappingProxyType

from kbot.core.decimal import RoundingEvent, accounting
from kbot.ledger.book import Book, aplicar
from kbot.ledger.events import Event, Liquidacion
from kbot.sim.libros import (
    Desconexion,
    LibroRecibido,
    Libros,
    Pruebas,
    libro_admisible,
    libros_vigentes,
)
from kbot.sim.lote import (
    Comision,
    Libro,
    Lote,
    Spot,
    cancelar_entrada,
    entrada_futuros,
    entrada_spot,
)
from kbot.sim.marca import Canal, Canales, CanalSucesos, admitida, marca
from kbot.sim.orden import Suceso, cierre, compite_hasta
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
    ultimo_liberado,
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
    SucesoEconomico,
    alcance,
    aplicar_suceso,
    contable,
    estado_residual,
)
from kbot.sim.ramas import Rama, Resolucion, resolver
from kbot.sim.ramas import simular as simular_rama
from kbot.sim.tiempos import Recorrido, Tiempos
from kbot.sim.trabajo import Trabajo
from kbot.sim.ventanas import INDEX_5, VelaIndex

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
class SinMark:
    """The candles of the index of the two minutes that touch a T_k: the one that ends at it and the
    one that begins (02 §7.6.5). If the mark goes past T_k without its value, that value is supposed
    within a 5 % of them (``index_5``)."""

    t_k: datetime
    velas: tuple[VelaIndex, VelaIndex]

    @property
    def registrada(self) -> datetime:
        return max(v.registrada for v in self.velas)

    def intervalo(self) -> tuple[Decimal, Decimal]:
        with accounting():  # exact, never in the caller's context
            low, high = min(v.bajo for v in self.velas), max(v.alto for v in self.velas)
            return low * (1 - INDEX_5), high * (1 + INDEX_5)

    def valor(self, paga: bool, mejor: bool) -> Decimal:
        """The end that the position settles with: the one that takes the most from it, or that
        gives it the least; with ``mejor``, the other one."""
        bajo, alto = self.intervalo()
        return alto if paga is not mejor else bajo


@dataclass(frozen=True, slots=True)
class Variante:
    """One of the versions of an operation that came with more than one: its tau, its price, and
    when it was received."""

    tau: datetime
    precio: Decimal
    secuencia: int
    disponible_en: datetime


def contradichas(variantes: Iterable[Variante]) -> tuple[Variante, ...]:
    """The versions of the operations that came with more than one, another time or another price,
    in the order of their times. Each version goes once, when it was first received: a copy of it
    says nothing else (F5E5B-11)."""
    by_id: dict[int, dict[tuple[datetime, Decimal], Variante]] = {}
    for v in variantes:
        said = by_id.setdefault(v.secuencia, {})
        before = said.get((v.tau, v.precio))
        if before is None or v.disponible_en < before.disponible_en:
            said[v.tau, v.precio] = v
    found = [v for said in by_id.values() if len(said) > 1 for v in said.values()]
    return tuple(sorted(found, key=lambda v: (v.tau, v.secuencia, v.disponible_en, v.precio)))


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
    # Operations received whose price a version of their minute does not confirm (§7.2.6): they
    # cross nothing, and they still say that the last had reached their instant.
    sin_confirmar: tuple[Operacion, ...] = ()
    # Those of ``operaciones`` that were not received: a version of their minute supposes them.
    supuestas: frozenset[Operacion] = frozenset()
    # All the versions of the operations that came with more than one (F5E5B-09). Only the first
    # one received is in ``operaciones``, and nothing says which of them is true.
    variantes: tuple[Variante, ...] = ()
    # The index around the T_k whose mark may not come (02 §7.6.5). A funding is settled with the
    # worst end of its interval, or in the replay that gives the best end of the range, the best.
    sin_mark: tuple[SinMark, ...] = ()
    mejor_index: bool = False
    # The rates that the owner declared (02 §7.6.6), also of a T_k whose true one came later: it may
    # have been settled with it.
    declaradas: tuple[TasaFunding, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "libros", Libros(self.libros))
        object.__setattr__(self, "pruebas_libro", Pruebas(self.pruebas_libro))
        object.__setattr__(self, "canales", Canales(self.canales))

    def conocido(self, hasta: datetime) -> Mercado:
        """What was known of it at ``hasta``: the values released and the deliveries received
        by then. The calendar of its T_k is known ahead."""
        return replace(
            self,
            operaciones=tuple(o for o in self.operaciones if o.t_lib <= hasta),
            sin_confirmar=tuple(o for o in self.sin_confirmar if o.t_lib <= hasta),
            marks=tuple(m for m in self.marks if m.t_lib <= hasta),
            velas=tuple(v for v in self.velas if v.t_lib <= hasta),
            funding=tuple(f for f in self.funding if (f.t_lib or f.t_k) <= hasta),
            tks=tuple(sorted({*self.tks, *(f.t_k for f in self.funding)})),
            libros=Libros(self.libros).conocido(hasta),
            pruebas_libro=Pruebas(self.pruebas_libro).conocido(hasta),
            desconexiones=tuple(d for d in self.desconexiones if d.disponible_en <= hasta),
            canales=Canales(c.conocido(hasta) for c in self.canales),
            variantes=contradichas(v for v in self.variantes if v.disponible_en <= hasta),
            sin_mark=tuple(s for s in self.sin_mark if s.registrada <= hasta),
            declaradas=tuple(f for f in self.declaradas if _lib(f) <= hasta),
        )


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
class Parte:
    """An event of what is booked, in the order of its branch: what it books there. A T_k of 0
    of an open position has an effect without any event of the ledger."""

    suceso: SucesoEconomico
    t_lib: datetime
    eventos: tuple[Event, ...]
    efecto: bool
    abierto: Decimal  # what it leaves open


@dataclass(frozen=True, slots=True)
class Visto:
    """An event of the market that a replay takes, and when the system knew that it had
    happened (§7.2.6): the first release of an observation of its channel that is not before it,
    itself included. For a T_k, the marks: its rate comes later. None if there is none yet."""

    id: str
    instante: datetime
    visto: datetime | None


@dataclass(frozen=True, slots=True)
class Fijado:
    """What is booked already, as it was: an event alone or a component, in the order of its
    branch, each with its economic instant and whether it had an effect, and when it was known:
    what comes later never changes that date. ``supuestos``: the fundings settled without their
    mark, each with the value used (02 §7.6.5), which the true one does not change either; and
    ``declaradas``, those settled with a rate that the owner declared (§7.6.6), each with it."""

    sucesos: tuple[tuple[str, datetime, bool], ...]
    t_con: datetime
    eventos: tuple[Event, ...]
    supuestos: tuple[tuple[str, Decimal], ...] = ()
    declaradas: tuple[tuple[str, Decimal], ...] = ()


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
    partes: tuple[Parte, ...] = field(default=(), compare=False)

    @property
    def efecto(self) -> bool:
        """Whether it books anything: a component whose branch does nothing does not."""
        return any(p.efecto for p in self.partes)

    def fijado(self) -> Fijado:
        events = tuple((p.suceso.id, p.suceso.instante, p.efecto) for p in self.partes)
        done = [s for s in (p.suceso for p in self.partes if p.efecto) if isinstance(s, FundingTk)]
        supuestos = tuple((s.id, s.mark) for s in done if s.supuesto and s.mark is not None)
        declaradas = tuple((s.id, s.tasa) for s in done if s.declarada and s.tasa is not None)
        return Fijado(events, self.t_con, self.eventos, supuestos, declaradas)

    @property
    def supuestos(self) -> tuple[FundingTk, ...]:
        """The fundings of it settled without their mark (02 §7.6.5)."""
        return tuple(s for s in self._cobros() if s.supuesto)

    @property
    def declaradas(self) -> tuple[FundingTk, ...]:
        """The fundings of it settled with a declared rate (02 §7.6.6)."""
        return tuple(s for s in self._cobros() if s.declarada)

    def _cobros(self) -> tuple[FundingTk, ...]:
        found = (p.suceso for p in self.partes)
        return tuple(s for s in found if isinstance(s, FundingTk))


@dataclass(frozen=True, slots=True)
class Mirada:
    """What the stop looks at when one of its levels begins (§7.2.2, §7.4.6; F5E2C-07): the last
    operation received among those released by then, and whether it sets off the stop of a line."""

    instante: datetime
    recibida: Operacion | None
    dispara: bool


@dataclass(frozen=True, slots=True)
class Vida:
    """What a line did after its entry, or a branch that goes on by itself: while it lives, its
    orders have their windows (§7.2.7)."""

    asentados: tuple[Asentado, ...]
    disparo: Disparo | DisparoVela | DisparoEntrada | None
    salida: str | None

    def fin(self, hasta: datetime, delta: timedelta) -> datetime:
        """The last instant that something can still happen to the position in it: the last that
        competes with its closing, by ``hasta``; or ``hasta`` while it is open."""
        for a in self.asentados:
            if a.posicion is not None and a.posicion.cerrada:
                return min(compite_hasta(a.t_eco, delta), hasta)
        return hasta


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
    vistos: tuple[Visto, ...] = ()  # the events of the market it takes, in effect or not
    # How far above its result the best of its branches ends: those of its components and the
    # other line of a bounded precautionary exit (§7.2.12).
    distancia: Decimal = ZERO
    # The books of the executions of every branch and every line simulated, followed or not:
    # what its bound and its range rest on (§7.2.12; F3).
    soporte: frozenset[str] = frozenset()
    # Whether an attempt of the exit leaves something open, in any of them.
    parcial: bool = False
    # Whether a mark liquidates the position in any of them.
    liquidada: bool = False
    miradas: tuple[Mirada, ...] = ()  # the first, when its supervision begins
    # The lines and the branches that its result rests on and it does not follow: the other line
    # of a precautionary exit, and each branch that goes on by itself (§7.2.12).
    otras: tuple[Vida, ...] = ()

    @property
    def vidas(self) -> tuple[Vida, ...]:
        """All that was simulated, what is followed first."""
        return Vida(self.asentados[1:], self.disparo, self.salida), *self.otras


# The branch followed in some components, by the key of each (``Resolucion.clave``).
Eleccion = tuple[tuple[str, int], ...]

# Priorities at the same instant: the liquidation first (§7.2.5), then the rest, and the
# decisions of the system (memories, the trigger) after the market events; a change of an
# order itself (a new level of the stop, a new exit order) before the memories of its state.
_LIQ, _OTRO, _ORDEN, _MEM = 0, 1, 2, 3
# Beyond two minutes the order is known by the minutes (with delta below a minute).
_VENTANA = timedelta(minutes=2)
_MINUTO = timedelta(minutes=1)
_MEDIO_MINUTO = timedelta(seconds=30)  # stands for a candle minute in the order (delta < 30 s)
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


def id_cobro(t_k: datetime) -> str:
    """The name of the settlement of a T_k."""
    return f"funding:{_stamp(t_k)}"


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


def _crossings(
    posicion: Posicion,
    plan: Plan,
    ops: list[Operacion],
    velas: list[VelaLast],
    t_act: datetime,
    fijos: _Fijos,
) -> tuple[Operacion | None, VelaLast | None]:
    """The first crossings of the target, of an operation and of a candle. A limit order resting
    in the market: both stand in the economic order, and the first there executes it. A candle
    known later with an earlier crossing does not undo what is booked: it is late data, and it
    opens the revision (C1, F5E3A-03). On what is booked: the one that is in it or, if none is,
    the first that comes after it."""
    if plan.objetivo is None or plan.objetivo_id is None:
        return None, None
    op = next((o for o in ops if f"objetivo:op:{o.secuencia}" in fijos.ids), None)
    vela = next((v for v in velas if f"objetivo:vela:{_stamp(v.minuto)}" in fijos.ids), None)
    if op is not None or vela is not None:
        return op, vela
    if fijos.ultimo is not None:
        ops = [o for o in ops if o.tau >= fijos.ultimo]
        velas = [v for v in velas if v.minuto + _MEDIO_MINUTO >= fijos.ultimo]
    return (
        cruce_objetivo(ops, t_act, posicion.direccion, plan.objetivo),
        cruce_objetivo_velas(velas, t_act, posicion.direccion, plan.objetivo),
    )


def _marks(
    posicion: Posicion,
    r_mod: Decimal,
    cobros: Sequence[FundingTk],
    marks: Sequence[ValorMark],
    delta: timedelta,
    fijos: _Fijos,
) -> list[ValorMark]:
    """The marks whose order can matter, by their instants: those that can liquidate the position
    with the fundings to come, up to the first one that does it with any funding: it can take
    the place of any after it. Of those that touch the same minutes, only what a decision of the
    exit can tell apart (``_extremos``). On what is booked: those in it, and those after it."""
    reach = alcance(posicion, r_mod, cobros)
    if reach is None:
        return []
    tope, d = reach.tope(), posicion.direccion
    out: list[ValorMark] = []
    minutos: dict[tuple[datetime, datetime], list[ValorMark]] = {}
    segura = False
    for m in marks:
        if f"mark:{_stamp(m.tau)}" in fijos.ids:
            out.append(m)
            continue
        if fijos.ultimo is not None and m.tau < fijos.ultimo:
            continue
        if segura:
            continue
        if tope is not None and (m.valor > tope if d == 1 else m.valor < tope):
            continue
        if not reach.puede(m.valor):
            continue
        key = _floor_minute(m.tau - delta), _floor_minute(m.tau + delta)
        minutos.setdefault(key, []).append(m)
        segura = reach.seguro(m.valor)
    for group in minutos.values():
        out += _extremos(group, d)
    return sorted(out, key=lambda m: m.tau)


def _extremos(marks: Sequence[ValorMark], d: int) -> list[ValorMark]:
    """Of the marks of the same minutes, in their order, those more adverse than every one before
    them, or than every one after. What a decision of the exit knew to have happened is a first
    part of them, and it comes before what the decision does; the rest can go on either side. The
    most adverse of each part does all that the others of its part can do, wherever they go."""
    keep: set[datetime] = set()
    for line in (marks, marks[::-1]):
        worst: Decimal | None = None
        for m in line:
            if worst is None or (m.valor < worst if d == 1 else m.valor > worst):
                worst = m.valor
                keep.add(m.tau)
    return [m for m in marks if m.tau in keep]


def _primera(observaciones: Iterable[tuple[datetime, datetime]]) -> datetime | None:
    """The first release of a run of observations of a channel, each with its instant and its
    release, in the order of the channel. Nothing is released before it happens, so the run ends
    at the first one that is not before the release found."""
    first: datetime | None = None
    for tau, t_lib in observaciones:
        if first is not None and tau >= first:
            break
        if first is None or t_lib < first:
            first = t_lib
    return first


def _orden_op(o: Operacion) -> tuple[datetime, int]:
    return o.tau, o.secuencia


def visto_last(cruce: Operacion | VelaLast, mercado: Mercado, hasta: datetime) -> datetime:
    """When the system knew that a crossing of the last had happened (§7.2.6): the first release,
    by ``hasta``, of an observation of the last that is not before it: itself, the operations
    after it, and the candles and the credits (02 §7.6.4) whose minute ends after it. After a
    crossing of a candle, that may be at any instant of its minute, the operations from the end of
    the minute."""
    if isinstance(cruce, VelaLast):
        fin = cruce.minuto + _MINUTO
        known = [o for o in mercado.operaciones if o.tau >= fin]
        known += [o for o in mercado.sin_confirmar if o.tau >= fin]
        minuto = cruce.minuto
    else:
        own = _orden_op(cruce)
        known = [o for o in mercado.operaciones if _orden_op(o) >= own]
        known += [o for o in mercado.sin_confirmar if _orden_op(o) >= own]
        minuto = _floor_minute(cruce.tau)
    releases = [o.t_lib for o in known if o.t_lib <= hasta]
    releases += [v.t_lib for v in mercado.velas if v.minuto >= minuto and v.t_lib <= hasta]
    releases += [at for m, at in acreditados(mercado) if m >= minuto and at <= hasta]
    return min(releases, default=cruce.t_lib)


def acreditados(mercado: Mercado) -> list[tuple[datetime, datetime]]:
    """The credited minutes of the gaps (02 §7.6.4), each with its release, as that of a candle: not
    before the gap is known. Also those denied later: the list that credited one had a trade of
    after it, so the last had reached its end."""
    canales = (c for c in mercado.canales if isinstance(c, CanalSucesos))
    return [(x.minuto, max(x.desde, h.d)) for c in canales for h in c.huecos for x in h.acreditados]


def _visto_mark(marks: Sequence[ValorMark], tau: datetime) -> datetime | None:
    """When the system knew that the mark had reached ``tau``: the first release of a mark that
    is not before it (``marks``, in their order)."""
    first = bisect_left(marks, tau, key=lambda m: m.tau)
    return _primera((marks[k].tau, marks[k].t_lib) for k in range(first, len(marks)))


def _market_items(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    t_x0: datetime,
    t_act: datetime,
    hasta: datetime,
    tiempos: Tiempos,
    fijos: _Fijos,
) -> tuple[list[_Item], tuple[Visto, ...]]:
    """The events of the market, and when the system knew that each had happened."""
    items: list[_Item] = []
    ops, velas = fuentes(mercado, hasta, tiempos.L)
    crossing, vela = _crossings(posicion, plan, ops, velas, t_act, fijos)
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
    vistos = [
        Visto(i.suceso.id, i.suceso.instante, visto_last(x, mercado, hasta))
        for i, x in zip(items, [x for x in (vela, crossing) if x is not None], strict=True)
    ]
    if posicion.spot:
        return items, tuple(vistos)
    if plan.r_mod is None:
        raise MotorError("a Futures plan needs r_mod for its liquidation")
    marks = sorted(
        (m for m in mercado.marks if m.t_lib <= hasta and m.tau >= t_x0), key=lambda m: m.tau
    )
    previous: frozenset[str] = frozenset()
    cobros: list[FundingTk] = []
    for cobro, released in _cobros(posicion.direccion, mercado, marks, t_x0, hasta, fijos):
        sid, t_k = cobro.id, cobro.instante
        cobros.append(cobro)
        vistos.append(Visto(sid, t_k, _visto_mark(marks, t_k)))
        # each T_k after the one before (C25)
        items.append(_Item(cobro, released, Suceso(sid, t_k, antes=previous), _OTRO))
        previous = frozenset({sid})
    for m in _marks(posicion, plan.r_mod, cobros, marks, tiempos.delta, fijos):
        sid = f"mark:{_stamp(m.tau)}"
        items.append(
            _Item(
                MarkLiquidacion(sid, m.tau, m.valor, plan.r_mod),
                m.t_lib,
                Suceso(sid, m.tau, "mark"),
                _LIQ,
            )
        )
        vistos.append(Visto(sid, m.tau, _visto_mark(marks, m.tau)))
    return items, tuple(vistos)


def _cobros(
    direccion: int,
    mercado: Mercado,
    marks: Sequence[ValorMark],
    t_x0: datetime,
    hasta: datetime,
    fijos: _Fijos,
) -> list[tuple[FundingTk, datetime]]:
    """The settlements due after the first execution, each with the release of the last of what it
    needs. One due without its rate or its mark is kept, and leaves the position in suspense at T_k
    until they are released (F5E2A-11, §7.2.8).

    A mark that never came is supposed (02 §7.6.5) once the channel is known to have gone past T_k
    without it and the index around it is recorded: with the end that leaves the least margin, which
    only its rate says. A rate that never came is the one that the owner declared (§7.6.6). If the
    true one comes later, it is what the evidence says from then on, but what is booked keeps the
    value it was booked with."""
    by_tau = {m.tau: m for m in marks}
    came = {f.t_k: f for f in mercado.funding if _lib(f) <= hasta}
    said = {f.t_k: f for f in mercado.declaradas if _lib(f) <= hasta}
    index = {s.t_k: s for s in mercado.sin_mark if s.registrada <= hasta}
    out = []
    for t_k in sorted({*mercado.tks, *(f.t_k for f in mercado.funding)}):
        if t_k <= t_x0 or t_k > hasta:
            continue  # before the first execution, or not due yet
        sid, mark = id_cobro(t_k), by_tau.get(t_k)
        declared = t_k in said and (t_k not in came or sid in fijos.declaradas)
        rate = said[t_k] if declared else came.get(t_k)
        tasa = rate.tasa if rate is not None else None
        around, passed = index.get(t_k), _visto_mark(marks, t_k)
        if mark is None or sid in fijos.supuestos:
            if rate is None or around is None or passed is None:
                out.append((FundingTk(sid, t_k, tasa, None, declarada=declared), t_k))
                continue
            # by its sign, without any arithmetic of the caller's context (F5E2D-03)
            paga = rate.tasa > 0 if direccion == 1 else rate.tasa < 0
            value = fijos.supuestos.get(sid, around.valor(paga, mercado.mejor_index))
            released = max(_lib(rate), around.registrada, passed)
            cobro = FundingTk(sid, t_k, tasa, value, supuesto=True, declarada=declared)
            out.append((cobro, released))
            continue
        released = max(_lib(rate), mark.t_lib) if rate is not None else t_k
        out.append((FundingTk(sid, t_k, tasa, mark.valor, declarada=declared), released))
    return out


def cobros(
    direccion: int, mercado: Mercado, t_x0: datetime, hasta: datetime
) -> tuple[FundingTk, ...]:
    """The settlements that can be worked out with what is released by ``hasta``."""
    marks = sorted(
        (m for m in mercado.marks if m.t_lib <= hasta and m.tau >= t_x0), key=lambda m: m.tau
    )
    found = _cobros(direccion, mercado, marks, t_x0, hasta, _Fijos())
    return tuple(c for c, _ in found if c.tasa is not None and c.mark is not None)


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
    fijado: tuple[Fijado, ...] | None = None,
    trabajo: Trabajo | None = None,
) -> Simulacion:
    """Replay one position with everything released up to ``hasta``: the last as operations,
    or as 1-minute candles where there are no operations (§7.2.5), never both.

    ``eleccion`` picks, by the key of a component (``Resolucion.clave``), the branch the line
    follows there (by default the one booked when the component is resolved). The live mode
    uses it once a bound shows that the worst branch is another one (F5E2A-14). A key that no
    component of the line has is ignored.

    ``fijado`` is what is booked already, in its order (the settled line of the live mode; empty
    if nothing is, after the entry): it is applied as it was, never reopened, and the replay goes
    on from there with what comes after its last instant. What came late, before that instant, is
    left out: the free replay, without ``fijado``, has it. The settled line always goes out by the
    exit it decided: of the two alternatives of a precautionary one (§7.2.5), only the free
    replay follows the other, if it is worse.

    ``trabajo`` counts the events played, in every line and branch, and what is booked already;
    without it, no limit."""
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
    fijos = _Fijos.de(fijado or ())
    base, vistos = _market_items(posicion, plan, mercado, t_x0, t_act, hasta, tiempos, fijos)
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
    ops, velas = fuentes(mercado, hasta, tiempos.L)
    niveles = tuple((n.desde, n.nivel) for n in plan.stops if n.desde <= hasta)
    por_op = disparo_stop(ops, t_con0, posicion.direccion, plan.stop, niveles, plan.frescura)
    por_entrada = (
        DisparoEntrada(t_x0, t_con0, plan.stop)
        if media is not None and _pasado(media, posicion.direccion, plan.stop)
        else None
    )

    def disparar(dudosas: Sequence[VelaLast]) -> Disparo | DisparoVela | DisparoEntrada | None:
        """The first trigger, without the candles of ``dudosas``. One source per minute: the
        stop triggers at the release of the first crossing (F5-E3)."""
        rest = [v for v in velas if v not in dudosas]
        por_vela = disparo_stop_velas(rest, t_con0, posicion.direccion, plan.stop, niveles)
        found = [
            d for d in (por_entrada, por_op, por_vela) if d is not None and d.instante <= hasta
        ]
        return min(found, key=lambda d: (d.instante, d.cruce)) if found else None

    ctx = _Ctx(
        plan, mercado, tiempos, q, hasta, b_ramas, eleccion, None, vistos=vistos, fijos=fijos
    )
    ctx = replace(ctx, trabajo=trabajo)
    # The exit that booked something already went on.
    salidas = ("stop", "cancelacion", *(s.id for s in plan.salidas))
    salio = any(i.partition(":")[0] in salidas for i in fijos.ids)
    # An exit only goes on if the system does not know the position closed by then: that is
    # decided on the line without any exit, whose events all come before it. What the exit
    # sets off is scheduled anyway: a branch that goes on by itself decides it with what it
    # knows (F5E2A-13, F5E2A-14).
    sin_salida = None if salio else _linea(posicion, base, ctx, False)

    def con(d: Disparo | DisparoVela | DisparoEntrada | None, s: SalidaPlan | None) -> _Run:
        if d is None and s is None and sin_salida is not None:
            return sin_salida
        momento = d.instante if d is not None else s.t_d if s is not None else hasta
        cerrada = sin_salida.cierre_t_con if sin_salida is not None else None
        ok = cerrada is None or cerrada > momento
        return _linea(posicion, base, replace(ctx, disparo=d, salida=s), ok)

    # A position has one market exit at a time (§7.2.2): the first known runs, the trigger of
    # the stop (known at its instant, when the line books it) or the first consumed cierre (at
    # its tau_c), the stop on a tie; the later ones find it on its way and add nothing (02
    # §7.4.6). Only a cierre consumed by hasta exists in the prefix, so nothing consumed later
    # changes a trigger already known (F5E4A-02).
    primera = next((s for s in plan.salidas if s.t_d <= hasta), None)
    # The candle of a minute in which a supervision started, that of the entry or that of a
    # level, may have crossed before it (no trigger) or after (a precautionary exit): either
    # line, and without that exit the stop goes on supervised, up to its next crossing. Also if
    # only a branch that goes on by itself takes that exit, with the followed one closed before.
    lineas: list[_Run] = []
    dudosas: list[VelaLast] = []
    while True:
        d = disparar(dudosas)
        if d is not None and (primera is None or d.instante <= primera.t_d):
            lineas.append(con(d, None))
        else:
            lineas.append(con(None, primera))
        if fijado is not None or not isinstance(d, DisparoVela) or not d.precautoria:
            break
        if not _toma(lineas[-1], d):
            break
        dudosas.append(d.vela)
    recibidas = [o for o in ops if o not in mercado.supuestas]
    suya = (
        por_op.instante
        if por_op is not None
        and por_op.al_mirar
        and por_op.operacion not in mercado.supuestas
        and any(_toma(linea, por_op) for linea in lineas)
        else None
    )
    miradas = tuple(
        Mirada(at, ultimo_liberado(recibidas, at), at == suya)
        for at in (t_con0, *(desde for desde, _ in niveles))
    )
    soporte = {b for linea in lineas for b in (*linea.libros, *linea.soporte)}
    run, precautoria = _peor_linea(lineas, libros_vigentes(mercado.libros, hasta))
    otras = [linea.vida() for linea in lineas if linea is not run]
    otras += [vida for linea in lineas for vida in linea.otras]
    disparo = run.disparo
    recorrido = _recorrido(disparo, run, q, lam, c) if disparo is not None else None
    if w is not None and run.pendiente is not None:
        w = min(w, run.pendiente - _US)
    with accounting():
        distancia = run.mejor - run.posicion.res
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
        vistos,
        distancia,
        frozenset(soporte if entry_book is None else {entry_book, *soporte}),
        any(linea.parcial for linea in lineas),
        any(linea.liquidada for linea in lineas),
        miradas,
        tuple(otras),
    )


def _toma(linea: _Run, d: Disparo | DisparoVela | DisparoEntrada) -> bool:
    """Whether the line, or a branch of it that goes on by itself, went out by that trigger."""
    return any(v.disparo is d for v in (linea.vida(), *linea.otras))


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
class _Fijos:
    """What is booked already: its groups, the names of its events, and the last economic
    instant of those that had an effect: nothing else of the position is booked before it."""

    grupos: tuple[Fijado, ...] = ()
    ids: frozenset[str] = frozenset()
    ultimo: datetime | None = None
    supuestos: Mapping[str, Decimal] = field(default_factory=dict)  # (02 §7.6.5)
    declaradas: Mapping[str, Decimal] = field(default_factory=dict)  # (02 §7.6.6)

    @staticmethod
    def de(grupos: tuple[Fijado, ...]) -> _Fijos:
        events = [s for g in grupos for s in g.sucesos]
        moments = [t for _, t, effect in events if effect]
        supuestos = dict(s for g in grupos for s in g.supuestos)
        ids = frozenset(i for i, _, _ in events)
        declaradas = dict(d for g in grupos for d in g.declaradas)
        return _Fijos(grupos, ids, max(moments, default=None), supuestos, declaradas)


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
    vistos: tuple[Visto, ...] = ()
    fijos: _Fijos = field(default_factory=lambda: _Fijos())
    trabajo: Trabajo | None = None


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
    # The best and the worst end of the line and of the branches of its components.
    mejor: Decimal = ZERO
    peor: Decimal = ZERO
    # The books of the line and of the branches it does not follow, and whether an attempt of any
    # leaves something open.
    soporte: set[str] = field(default_factory=set)
    parcial: bool = False
    liquidada: bool = False  # whether a mark liquidates in any of them
    otras: list[Vida] = field(default_factory=list)  # each branch that went on by itself

    def vida(self) -> Vida:
        return Vida(tuple(self.asentados), self.disparo, self.salida)


@dataclass
class _Estado:
    """A line being replayed: what a branch copies to go on by itself (F5E2A-14)."""

    run: _Run
    heap: list[tuple[datetime, int, int, str, _Item]]
    attempts: int = 0
    usados: frozenset[str] = frozenset()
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
            soporte=set(),
            otras=[],
        )
        return _Estado(
            run,
            list(self.heap),
            self.attempts,
            self.usados,
            None,
        )


def _vendible(posicion: Posicion) -> Decimal:
    """What a whole cierre must authorize: in Spot, what is open rounded down to the step."""
    abierto = posicion.abierto
    if isinstance(posicion.instrumento, Spot):
        with accounting():  # exact, never the caller's context (F5E4B-06)
            return abierto - abierto % posicion.instrumento.step
    return abierto


def _clave(item: _Item) -> tuple[datetime, int, int, str]:
    return item.suceso.instante, item.prioridad, item.emision, item.suceso.id


def _push(st: _Estado, item: _Item) -> None:
    heapq.heappush(st.heap, (*_clave(item), item))


def _quitar(st: _Estado, ids: set[str]) -> None:
    st.heap = [h for h in st.heap if h[-1].suceso.id not in ids]
    heapq.heapify(st.heap)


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


def _linea(posicion: Posicion, base: Sequence[_Item], ctx: _Ctx, disparo_ok: bool) -> _Run:
    st = _Estado(_Run(posicion, [], []), [])
    st.disparo_ok = disparo_ok
    for item in base:
        _push(st, item)
    if ctx.disparo is not None or ctx.salida is not None:
        _disparar(st, ctx)
    _fijar(st, ctx)
    run = _seguir(st, ctx)
    _salio(st, ctx, disparo_ok)
    _horizonte(run, ctx)
    return run


def _salio(st: _Estado, ctx: _Ctx, ok: bool) -> None:
    """What the line went out by: the trigger of its stop or a consumed cierre, if it went on."""
    st.run.disparo = ctx.disparo if ok else None
    st.run.salida = ctx.salida.id if ok and ctx.salida is not None else None


def _fijar(st: _Estado, ctx: _Ctx) -> None:
    """What is booked, as it was: each group in its order, after the memories that the line had
    then. It has to give the same entries, or something of its data has changed."""
    aparte: list[_Item] = []
    for fijo in ctx.fijos.grupos:
        names = [name for name, _, _ in fijo.sucesos]
        group = _booked_items(st, ctx, names)
        first = min(_clave(i) for i in group.values())
        while st.heap and st.heap[0][:4] < first:
            *_, item = heapq.heappop(st.heap)
            if not _activo(st, ctx, item):
                _pagar(ctx, 1)
                continue
            if isinstance(item.suceso, Memoria):
                st.run.posicion = _recordar(ctx, st.run.posicion, item.suceso)
            elif isinstance(item.suceso, Cancelacion) and item.suceso.id not in ctx.fijos.ids:
                _suelto(st, ctx, item)
            else:
                aparte.append(item)
        before, puestas = _colocada(st, ctx, list(group.values()))
        _quitar(st, {*names, *puestas})
        rama = _jugar(ctx, before, [group[name].suceso for name in names])
        if rama.posicion is None:
            raise MotorError(f"{'+'.join(names)}: booked, and it lacks {rama.falta}")
        settled = _rama(st, ctx, list(group.values()), rama, before, fijo.t_con)
        if settled.fijado() != fijo:
            raise MotorError(f"{'+'.join(names)}: what is booked does not come back")
    for item in aparte:
        _push(st, item)


def _pagar(ctx: _Ctx, sucesos: int) -> None:
    if ctx.trabajo is not None:
        ctx.trabajo.gastar(sucesos)


def _jugar(ctx: _Ctx, posicion: Posicion, sucesos: Sequence[SucesoEconomico]) -> Rama:
    """Play these events in this order, paid before."""
    _pagar(ctx, len(sucesos))
    return simular_rama(posicion, sucesos)


def _recordar(ctx: _Ctx, posicion: Posicion, suceso: Memoria) -> Posicion:
    """Apply a memory, paid before."""
    _pagar(ctx, 1)
    return aplicar_suceso(posicion, suceso).posicion


def _booked_items(st: _Estado, ctx: _Ctx, names: Sequence[str]) -> dict[str, _Item]:
    """The events of a booked group; its retries, that the attempts before them leave."""
    found = {h[-1].suceso.id: h[-1] for h in st.heap if h[-1].suceso.id in names}
    while missing := [name for name in names if name not in found]:
        nxt = _proximo(st, ctx, list(found.values()))
        if nxt is None or nxt.suceso.id not in missing:
            raise MotorError(f"{missing[0]}: booked, and it is not in the data")
        found[nxt.suceso.id] = nxt
    return found


def _seguir(st: _Estado, ctx: _Ctx) -> _Run:
    """Replay the line from its state until its position closes, nothing is left or it waits.
    What is left after the closing has no effect on it."""
    run, ultimo = st.run, ctx.fijos.ultimo
    while st.heap and not run.posicion.cerrada:
        first = st.heap[0][-1]
        if not _activo(st, ctx, first):
            _pagar(ctx, 1)
            heapq.heappop(st.heap)  # this line knew the position closed before the trigger
            continue
        if isinstance(first.suceso, Memoria):
            heapq.heappop(st.heap)
            run.posicion = _recordar(ctx, run.posicion, first.suceso)
            continue
        if first.orden is None:
            raise MotorError(f"{first.suceso.id}: a market event without its order data")
        if not _alcanza(st, first):
            _pagar(ctx, 1)
            heapq.heappop(st.heap)  # it does nothing in any order
            continue
        if ultimo is not None and first.suceso.instante < ultimo and _cobro(first):
            # Behind what is booked, which nothing reopens: the owner has to see it.
            run.suspenso = f"{first.suceso.id}: before what is booked, and not in it"
            run.pendiente = first.suceso.instante
            return run
        group, res, alone = _resolver(st, ctx, first)
        ramas = (alone,) if res is None else res.ramas or ()
        run.soporte |= _tomados(ramas)
        run.parcial = run.parcial or any(_deja_abierto(r) for r in ramas)
        run.liquidada = run.liquidada or any(_liquidada(r) for r in ramas)
        before, puestas = _colocada(st, ctx, group)
        _quitar(st, {i.suceso.id for i in group})
        _dejar_atras(st, ctx, group)
        if res is None:
            if alone.posicion is None:
                run.suspenso = alone.falta
                run.pendiente = group[0].suceso.instante
                run.incidente = _incidente(group, ctx)
                return run
            _quitar(st, puestas)
            _rama(st, ctx, group, alone, before)
            continue
        k = len(run.resoluciones)
        res = replace(res, clave="+".join(sorted(i.suceso.id for i in group)))
        choice = _eleccion(res, ctx.eleccion)
        if choice is None or res.ramas is None:
            run.resoluciones.append(res)
            run.sin_cota = True
            run.suspenso = "una componente sin ninguna rama con resultado"
            run.pendiente = min(i.suceso.instante for i in group)
            run.incidente = _incidente(group, ctx)
            return run
        _quitar(st, puestas)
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
                _salio(child, ctx, _disparada(child, ctx))
                run.otras += (child.run.vida(), *child.run.otras)
                run.soporte |= child.run.soporte
                run.parcial = run.parcial or child.run.parcial
                run.liquidada = run.liquidada or child.run.liquidada
            run.abiertas.append((k, choice, otras))
        run.resoluciones.append(replace(res, eleccion=choice))
        run.sin_cota = run.sin_cota or not res.acotada
        _rama(st, ctx, group, res.ramas[choice], before)
    return run


def _colocada(st: _Estado, ctx: _Ctx, group: Sequence[_Item]) -> tuple[Posicion, set[str]]:
    """The position that a group finds, and the memories that this takes from the queue: those of
    the exit, up to its last attempt in the group. An order is placed before it executes, also
    when the group begins before that; taken after it, the order would forget what it did."""
    attempts = [i for i in group if isinstance(i.suceso, SalidaMercado)]
    posicion = st.run.posicion
    if not attempts:
        return posicion, set()
    last = max(attempts, key=_clave)
    orders = {ctx.plan.stop_id} | ({ctx.salida.id} if ctx.salida is not None else set())
    taken: set[str] = set()
    for h in sorted(st.heap, key=lambda h: h[:4]):
        item = h[-1]
        if h[:4] >= _clave(last):
            break
        if not isinstance(item.suceso, Memoria) or item.suceso.orden not in orders:
            continue
        taken.add(item.suceso.id)
        if _activo(st, ctx, item):
            posicion = _recordar(ctx, posicion, item.suceso)
        else:
            _pagar(ctx, 1)
    return posicion, taken


def _dejar_atras(st: _Estado, ctx: _Ctx, group: Sequence[_Item]) -> None:
    """The marks that a group leaves behind: known to come before some of its events, and not in
    it because they do nothing wherever they may go. What comes after the group must not judge
    them again, with a state that they came before."""
    last = max(i.suceso.instante for i in group)
    marks = [h[-1] for h in st.heap if isinstance(h[-1].suceso, MarkLiquidacion) and h[0] <= last]
    if not marks:
        return
    orders = [i.orden for i in (*group, *marks) if i.orden is not None]
    after, ids = cierre(orders, ctx.tiempos.delta), {i.suceso.id for i in group}
    _quitar(st, {m.suceso.id for m in marks if not ids.isdisjoint(after[m.suceso.id])})


def _cobro(item: _Item) -> bool:
    return isinstance(item.suceso, FundingTk)


def _incidente(group: Sequence[_Item], ctx: _Ctx) -> bool:
    """Whether a T_k of what waits is still without its mark or its rate 24 h later (§7.2.8)."""
    return any(
        isinstance(i.suceso, FundingTk)
        and (i.suceso.tasa is None or i.suceso.mark is None)
        and ctx.hasta - i.suceso.instante >= _INCIDENTE
        for i in group
    )


def _alcanza(st: _Estado, item: _Item) -> bool:
    """Whether an event can do something in some order. A mark, if it liquidates the position as
    it is or with the fundings near it, whose order with it may not be known. A crossing of the
    target, unless its cancellation took effect already."""
    suceso = item.suceso
    if isinstance(suceso, Limitada):
        return any(o.id == suceso.orden for o in st.run.posicion.ordenes)
    if not isinstance(suceso, MarkLiquidacion):
        return True
    near = [
        h[-1].suceso
        for h in st.heap
        if isinstance(h[-1].suceso, FundingTk) and h[0] <= suceso.instante + _VENTANA
    ]
    reach = alcance(st.run.posicion, suceso.r_mod, near)
    return reach is not None and reach.puede(suceso.mark)


def _compiten(a: SucesoEconomico, b: SucesoEconomico) -> bool:
    """Whether two events whose order is not known can give something else in the other order,
    by what they are: everything that sells or closes, with everything that sells, closes or
    pays; and the cancellation of a target, with its crossing. Two marks close the same, and
    so do two crossings of a target."""
    for x, y in ((a, b), (b, a)):
        if isinstance(x, Cancelacion):
            return isinstance(y, Limitada) and y.orden == x.orden
    return not (
        (isinstance(a, MarkLiquidacion) and isinstance(b, MarkLiquidacion))
        or (isinstance(a, Limitada) and isinstance(b, Limitada))
    )


def _grupo(st: _Estado, ctx: _Ctx, first: _Item, nuevos: Sequence[_Item]) -> list[_Item]:
    """The events that go next, together: they compete with each other, directly or through
    others, and nothing else pending comes before any of them. Around ``first``, the earliest
    pending, are all that compete with it or are known to come before; of those, the ones that
    wait for no other. Every pair further apart than ``_VENTANA`` has a known order."""
    limit = first.suceso.instante + _VENTANA
    while True:
        items = [
            i
            for i in (*(h[-1] for h in st.heap), *nuevos)
            if i.orden is not None
            and i.suceso.instante <= limit
            and _activo(st, ctx, i)
            and _alcanza(st, i)
        ]
        items.sort(key=_clave)
        by_id = {i.suceso.id: i for i in items}
        after = cierre([i.orden for i in items if i.orden is not None], ctx.tiempos.delta)
        before: dict[str, set[str]] = {i: set() for i in by_id}
        for x, a in by_id.items():
            for y, b in by_id.items():
                if y in after[x] or (
                    x != y and x not in after[y] and _compiten(a.suceso, b.suceso)
                ):
                    before[y].add(x)

        def previos(start: str, before: dict[str, set[str]] = before) -> frozenset[str]:
            seen, pending = {start}, [start]
            while pending:
                for x in before[pending.pop()] - seen:
                    seen.add(x)
                    pending.append(x)
            return frozenset(seen)

        around = previos(first.suceso.id)
        far = max(by_id[i].suceso.instante for i in around) + _VENTANA
        if far <= limit:
            break
        limit = far
    sets = {i: previos(i) for i in around}
    first_ones = [ids for ids in sets.values() if all(sets[i] == ids for i in ids)]
    chosen = min(first_ones, key=lambda ids: min(_clave(by_id[i]) for i in ids))
    return [i for i in items if i.suceso.id in chosen]


def _resolver(st: _Estado, ctx: _Ctx, first: _Item) -> tuple[list[_Item], Resolucion | None, Rama]:
    """The next group and its branches, with the retries of its attempts that compete with any
    of it: each is another event (§7.2.6). A group of one has a single branch. The books whose
    liquidity still tells two branches apart are those in force at the end of the replay."""
    nuevos: list[_Item] = []
    group = _grupo(st, ctx, first, nuevos)
    while True:
        before, _ = _colocada(st, ctx, group)
        res: Resolucion | None = None
        if len(group) == 1:
            ramas: tuple[Rama, ...] = (_jugar(ctx, before, [group[0].suceso]),)
        else:
            res = resolver(
                before,
                [i.suceso for i in group],
                [i.orden for i in group if i.orden is not None],
                ctx.tiempos.delta,
                ctx.b_ramas,
                libros_vigentes(ctx.mercado.libros, ctx.hasta),
                _compiten,
                ctx.trabajo,
            )
            ramas = res.ramas or ()
        nxt = _proximo(st, ctx, group) if any(_deja_abierto(r) for r in ramas) else None
        if nxt is None:
            break
        mayor = _grupo(st, ctx, first, [*nuevos, nxt])
        if {i.suceso.id for i in mayor} == {i.suceso.id for i in group}:
            break
        if nxt in mayor:
            nuevos.append(nxt)
        else:
            # The retry competes with the group, and something still pending goes before it: that
            # goes first, by itself, and the group is formed again.
            first, nuevos = min(mayor, key=_clave), []
        group = mayor
    return group, res, ramas[0] if ramas else Rama((), None, ())


def _deja_abierto(rama: Rama) -> bool:
    """Whether its last attempt leaves something open: then another is decided."""
    last = [p for p in rama.pasos if isinstance(p.suceso, SalidaMercado)]
    return bool(last) and last[-1].posicion.abierto != 0


def _liquidada(rama: Rama) -> bool:
    return any(isinstance(e, Liquidacion) for p in rama.pasos for e in p.eventos)


def _proximo(st: _Estado, ctx: _Ctx, group: Sequence[_Item]) -> _Item | None:
    """The attempt after the last one of the group, in the branches where that one leaves
    something open: the same in all, because it depends only on its instant and on the books
    used."""
    last = max((i for i in group if isinstance(i.suceso, SalidaMercado)), key=_clave, default=None)
    if last is None or not isinstance(last.suceso, SalidaMercado):
        return None
    m, V, lam = ctx.mercado, ctx.tiempos.V, ctx.tiempos.lam
    used = st.usados | _libros(group)
    desde = last.suceso.instante
    nxt = siguiente_intento(m.libros, m.desconexiones, m.pruebas_libro, desde, used, V, lam)
    if nxt is None or nxt.t_x > ctx.hasta:
        return None
    return _attempt(ctx, (last.suceso.intento or 0) + 1, nxt.t_x, nxt.libro, last.suceso.id)


def _tomados(ramas: Sequence[Rama]) -> set[str]:
    """The books that some attempt of these branches executes on."""
    return {
        p.suceso.libro.book_id
        for rama in ramas
        for p in rama.pasos
        if isinstance(p.suceso, SalidaMercado) and p.suceso.libro is not None and p.eventos
    }


def _libros(group: Sequence[_Item]) -> frozenset[str]:
    return frozenset(
        i.suceso.libro.book_id
        for i in group
        if isinstance(i.suceso, SalidaMercado) and i.suceso.libro is not None
    )


def _eleccion(res: Resolucion, eleccion: tuple[tuple[str, int], ...]) -> int | None:
    """The branch the line follows: the one asked for, if it has a result, or the booked one."""
    if res.ramas is None or res.asentada is None:
        return None
    default = next(j for j, rama in enumerate(res.ramas) if rama is res.asentada)
    asked = dict(eleccion).get(res.clave or "")
    if res.acotada or asked is None or not 0 <= asked < len(res.ramas):
        return default
    return asked if res.ramas[asked].posicion is not None else default


def _suelto(st: _Estado, ctx: _Ctx, item: _Item) -> None:
    before = st.run.posicion
    _rama(st, ctx, [item], _jugar(ctx, before, [item.suceso]), before)


def _rama(
    st: _Estado,
    ctx: _Ctx,
    group: Sequence[_Item],
    rama: Rama,
    before: Posicion,
    booked: datetime | None = None,
) -> Asentado:
    """Follow a branch of the group: what it books, with the accounting date of when the last of
    its events is known (F5E2A-10; ``booked``, if it is booked already), and what comes after
    it."""
    if rama.posicion is None:
        raise MotorError("a branch without a result cannot be followed")
    c = ctx.tiempos.c
    items = {i.suceso.id: i for i in group}
    own = [items[p.suceso.id] for p in rama.pasos]
    t_eco, t_lib = max(i.suceso.instante for i in own), max(i.t_lib for i in own)
    t_con = booked or max(_t_con(i.suceso.instante, i.t_lib, c) for i in own)
    done = _jugar(ctx, before, [_con(i.suceso, t_con) for i in own])
    if done.posicion is None:
        raise MotorError("a branch that had a result has none")
    partes, last = [], before
    for paso, item in zip(done.pasos, own, strict=True):
        moved = paso.posicion is not last and _cobro(item)
        effect, left = bool(paso.eventos) or moved, paso.posicion.abierto
        partes.append(Parte(item.suceso, item.t_lib, paso.eventos, effect, left))
        last = paso.posicion
    settled = Asentado(
        "+".join(i.suceso.id for i in sorted(own, key=_clave)),
        t_eco,
        t_lib,
        t_con,
        done.eventos,
        done.posicion,
        done.redondeos,
        tuple(partes),
    )
    st.run.posicion = done.posicion
    if len(group) > 1 or settled.efecto or done.posicion.ordenes != before.ordenes:
        st.run.asentados.append(settled)
    _tras(st, ctx, own, done, settled, before)
    return settled


def _tras(
    st: _Estado,
    ctx: _Ctx,
    own: Sequence[_Item],
    rama: Rama,
    settled: Asentado,
    before: Posicion,
) -> None:
    """What follows a booked event or component: the books, the closing, and the next attempt of
    an exit that left something open."""
    run = st.run
    run.libros.extend(
        p.suceso.libro.book_id
        for p in rama.pasos
        if isinstance(p.suceso, SalidaMercado) and p.suceso.libro is not None and p.eventos
    )
    if before.abierto != 0 and run.posicion.cerrada and run.cierre_t_con is None:
        run.cierre_t_con = settled.t_con
        closes = next(p for p in rama.pasos if p.posicion.cerrada)
        if isinstance(closes.suceso, SalidaMercado):
            run.salida_t_x = closes.suceso.instante
    if run.posicion.cerrada:
        return
    attempts = [i.suceso for i in own if isinstance(i.suceso, SalidaMercado)]
    if attempts:
        last = max(attempts, key=lambda s: s.instante)
        st.usados = st.usados | _libros(own)
        st.attempts = last.intento or 0
        _next_attempt(st, ctx, last.instante)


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
            order = Suceso(sid, t_d + lam, antes=_observados(ctx, t_d))
            _push(st, _Item(cancel, t_d + lam, order, _OTRO, True))


def _observados(ctx: _Ctx, at: datetime) -> frozenset[str]:
    """The events of the market that a decision knew to have happened: they came before what it
    does. What is released at its instant counts: a decision takes all that is released by then."""
    return frozenset(v.id for v in ctx.vistos if v.visto is not None and v.visto <= at)


def _decidida(ctx: _Ctx) -> datetime | None:
    """When the exit of this line is decided."""
    if ctx.disparo is not None:
        return ctx.disparo.instante + ctx.q
    return ctx.salida.t_d if ctx.salida is not None else None


def _attempt(
    ctx: _Ctx,
    n: int,
    t_x: datetime,
    libro: Libro,
    anterior: str | None,
    condicional: bool = False,
) -> _Item:
    """An attempt of the exit (the stop, or a consumed cierre), acting at ``t_x``. It comes after
    the one before it, after what its decision knew to have happened in the market, and after a
    cancellation of the target that took effect before it: the system knows the order of what it
    does."""
    plan, lam = ctx.plan, ctx.tiempos.lam
    orden = ctx.salida.id if ctx.salida is not None else plan.stop_id
    sid = f"stop:{n}" if ctx.salida is None else f"{orden}:{n}"
    antes = _observados(ctx, t_x - lam)
    if anterior is not None:
        antes |= {anterior}
    t_d = _decidida(ctx)
    if plan.objetivo_id is not None and t_d is not None and t_d + lam < t_x:
        antes |= {f"cancelacion:{plan.objetivo_id}"}
    salida = SalidaMercado(sid, t_x, orden, libro, plan.comision, intento=n)
    return _Item(salida, t_x, Suceso(sid, t_x, antes=antes), _OTRO, condicional)


def _intento(
    st: _Estado, ctx: _Ctx, t_x: datetime, libro: Libro, condicional: bool = False
) -> None:
    """The next attempt, decided at ``t_x - lambda``."""
    st.attempts += 1
    n = st.attempts
    orden = ctx.salida.id if ctx.salida is not None else ctx.plan.stop_id
    anterior = None
    if n > 1:
        anterior = f"stop:{n - 1}" if ctx.salida is None else f"{orden}:{n - 1}"
    item = _attempt(ctx, n, t_x, libro, anterior, condicional)
    placed = Memoria(f"colocado:{item.suceso.id}", t_x - ctx.tiempos.lam, orden, "colocado", n)
    _push(st, _memoria(placed, condicional))
    _push(st, item)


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
    ``peor_rama`` the worst of them, the followed one if it is.

    From the last component back (§7.2.12): what the line meets after one that was left open
    belongs to the branch it follows there, so the range of that component holds the later
    ones instead of adding to them, and it has no bound while one of them has none. The
    branches of one bounded at once go on alike: its distance adds to whatever comes after."""
    if ctx.rama:
        return
    vigentes = libros_vigentes(ctx.mercado.libros, ctx.hasta)
    abiertas = {k: (choice, otras) for k, choice, otras in run.abiertas}
    run.mejor = run.peor = run.posicion.res
    acotado = run.suspenso is None  # what the line met after this component has a bound
    for k in reversed(range(len(run.resoluciones))):
        res = run.resoluciones[k]
        if k not in abiertas:
            if res.mejor is not None and res.peor is not None:
                with accounting():
                    run.mejor += res.mejor - res.peor
            continue
        choice, otras = abiertas[k]
        hojas = [(j, *hoja) for j, hoja in otras if hoja is not None]
        estados = {estado_residual(p, vigentes) for p in (run.posicion, *(h[1] for h in hojas))}
        acotado = acotado and len(hojas) == len(otras) and len(estados) == 1
        if not acotado:
            continue
        with accounting():
            run.mejor = max(run.mejor, *(p.res + gap for _, p, gap in hojas))
        peor = min(run.peor, *(p.res for _, p, _ in hojas))
        peor_rama = choice if peor == run.peor else next(j for j, p, _ in hojas if p.res == peor)
        run.peor = peor
        run.resoluciones[k] = replace(
            res, acotada=True, mejor=run.mejor, peor=run.peor, peor_rama=peor_rama
        )
    run.sin_cota = any(not r.acotada for r in run.resoluciones)


def _peor_linea(
    lineas: Sequence[_Run], vigentes: frozenset[str]
) -> tuple[_Run, tuple[Decimal, Decimal] | None]:
    """The line with each precautionary exit and the last one, without any: the branches of one
    uncertainty (§7.2.5, §7.2.6). It is bounded once they all are, in the same residual state:
    the one with the worst end is booked, and the range is that of them all. Without a bound
    the first exit stays booked."""
    salida = lineas[0]
    if len(lineas) == 1:
        return salida, None
    estados = {estado_residual(r.posicion, vigentes) for r in lineas}
    if any(r.sin_cota for r in lineas) or len(estados) != 1:
        salida.sin_cota = True
        return salida, None
    mejor, peor = max(r.mejor for r in lineas), min(r.peor for r in lineas)
    linea = next(r for r in lineas if r.peor == peor)
    linea.mejor, linea.peor = mejor, peor
    return linea, (mejor, peor)


def _con(suceso: SucesoEconomico, at: datetime) -> SucesoEconomico:
    """The event with its accounting date, if it books anything (F5E2A-10)."""
    if isinstance(suceso, (Cancelacion, Memoria)):
        return suceso
    return replace(suceso, contable=at)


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
    "Eleccion",
    "Fijado",
    "Mercado",
    "MotorError",
    "NivelStop",
    "Parte",
    "Plan",
    "SalidaPlan",
    "Simulacion",
    "SinMark",
    "TasaFunding",
    "ValorMark",
    "Variante",
    "Visto",
    "cobros",
    "contradichas",
    "simular",
    "visto_last",
]
