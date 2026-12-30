"""The doubtful minutes of the windows and their joint worlds (02 §7.2.6, §7.2.7, §7.2.12;
F5E2A-17, F5E2C-05, F5E2C-07).

In a minute of the last that is ``discrepante`` or ``sin_operaciones_probable``, one more
operation may have happened that was never received: at any instant of it, and at any price up to
the farthest of its two extremes (at any price, in one without operations). What was received
beyond the extreme of one of its versions may not be confirmed either. The versions of a minute,
other than the observed one:

* **an operation that was not received** and crosses a level of the order: one price for each
  level that it can reach (any other price crosses the same levels as one of them), at any
  instant of the minute, received at it or up to ``L`` later and released as the channels release
  it: the first instant from its reception with ``W >= τ`` (``_liberacion``). One operation
  stands for all those with the same signature (``_firma``), and there is one for each signature
  that a valid operation reaches (``_representantes``, F5E2A-17). One that changes nothing in the
  line is the line itself;
* **the version whose extreme does not reach what was received**, in a crossing window: the
  operations of the minute beyond it that cross a level are not confirmed, and the replay goes
  without them. If something received explains that extreme, that is a version; and with one more
  that was not received, at any price up to it, there are the others;
* **with candles,** the candle of the minute with the extreme of the other version (a candle at
  the level, for a minute without operations): its extremes are all that it tells.

**What an operation that was not received can change** (F5E2C-07). The engine uses what the
connection receives for five things, and there is nothing else that one more can touch:

1. what the stop judges, once released or as the last one of a look: it crosses a level, and it
   has its versions, whether its minute is that of the look or an earlier one, up to that of the
   last received (``Simulacion.mirado``);
2. the first crossing of the target: its versions;
3. the last released when a level begins, a **look**: one that crosses nothing hides the one
   received. No version of it is simulated. If the stop of a line was set off by the last
   received at a look, and a doubtful minute touches the time between them, there is no bound
   (``_entera``). If what set it off was supposed, the hidden one gives a world already visited;
4. that a crossing had happened before a decision (``visto_last``): that only adds precedences,
   and the ends that are left are among those of the range;
5. that the connection was alive: its reception is a proof of life, for the releases of the last
   and for the books. If the connection was never silent for more than ``V`` while it could come,
   one more proof changes nothing; if it was, there is no bound (``_callada``).

**An operation that came with two versions** can change the first four with each of them, and the
first one received is no more certain than the others: there is no bound if one of them could
(``_sin_variantes``). The fifth not: its receptions are facts, whatever it said.

**A joint world** takes one version of each doubtful minute of the windows of its own line, and is
simulated whole: nothing is added to a line that did not happen in it. ``mundos`` visits them in
the order of the minutes, from the observed one: each version of a minute is another line, with
its own windows, and what is doubtful after that minute is what they say. The range is that of
all their ends, and what is booked is the worst of them (``Mundos``).

**More than one supposition.** What sets off the stop with several of them is what does it with
one, or with none: it is judged by its release, one by one, and in a look only the last counts.
The same with the first crossing of the target. So the other suppositions of a world do nothing,
but for one that acts on the stop and another on the target, and that pair gives no other end:
the position closes by one of the two, and each has its world (``_absorbida``). It is not so if
the first attempt of the exit leaves something open, which the target could sell: then there is
no bound.

**A minute credited as without trades** (02 §7.6.4) is not in doubt. If a trade of it is known later
and the minute is of a gap, what was processed after it stays, and there is no bound until its
candle comes (``_desmentida``).

There is a bound if every world has a result, with the same complete residual state (§7.2.6), and
none whose supposition acts leaves the position open (F5E2A-20). Without a bound: ``falla`` and
the account blocked (``kbot.sim.vivo``), and what is followed is what was observed.

**The T_k without their mark** (02 §7.6.5). All of the above is played with the worst end of the
interval that the index leaves to each. If there is one world, with one line and nothing that
competes, it is played again with the best ends (``_con_index``): with the same executions, and
nobody liquidated, the range goes from one to the other. If only one of them is liquidated, or they
do anything else apart, there is no bound. With another uncertainty there is no range, and the bound
of before stays only if nobody is liquidated with the worst ends.

**The work.** All the worlds of a result, with the branches inside them, share one limit of events
played (``kbot.sim.trabajo``). If it runs out, there is no bound, and none of the worlds already
played is used: no range and no worse line come from a part of them. If it does not even reach the
end of the observed one, there is no result: ``SinTrabajo``.
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from kbot.core.decimal import accounting
from kbot.sim.libros import libros_vigentes, recibidos
from kbot.sim.lote import Futuros
from kbot.sim.marca import Canales, CanalSucesos, admitida, sin_fuente
from kbot.sim.motor import (
    Eleccion,
    Mercado,
    Plan,
    Simulacion,
    Variante,
    acreditados,
    fuentes,
    minutos_vela,
    simular,
    visto_last,
)
from kbot.sim.orden import Suceso, orden_directo
from kbot.sim.ordenes import (
    Disparo,
    DisparoVela,
    Operacion,
    VelaLast,
    cruce_objetivo,
    cruce_objetivo_velas,
    disparo_stop,
    objetivo_atravesado,
    primer_intento,
    siguiente_intento,
    stop_atravesado,
    vela_atraviesa,
)
from kbot.sim.posicion import (
    FundingTk,
    Posicion,
    SalidaMercado,
    SucesoEconomico,
    contable,
    estado_residual,
)
from kbot.sim.resultado import Series, rango, sin_mark, ventanas
from kbot.sim.tiempos import Tiempos
from kbot.sim.trabajo import B_TRABAJO, SinTrabajo, Trabajo
from kbot.sim.ventanas import Dimension, Minuto, MinutoLast, Serie, Uso, Ventana, minuto_last

MINUTE = timedelta(minutes=1)
_US = timedelta(microseconds=1)
ZERO_TIME = timedelta(0)
# Beyond this many versions of a minute, or worlds of a result, they are not simulated: there is
# no bound. A minute can have one version for each book of its exit, one per second (02 §7.3.2).
_MAX_VERSIONES = 256
_MAX_MUNDOS = 4096
# A price that crosses the target strictly, for a minute without operations: the fill of a
# target is at its own price, so any crossing price gives the same execution.
_PASO = Decimal("1E-18")
_NUNCA = datetime.max.replace(tzinfo=UTC)
# An operation that was not received has no sequence of the channel: each one supposed in a world
# has its own, below those of the channel.
_SECUENCIA = -1

Supuesto = Operacion | VelaLast
# A minute and what it leaves open: the stop or the target of its window, or the connection.
Clave = tuple[datetime, str]


@dataclass(frozen=True, slots=True)
class Version:
    """One version of a doubtful minute, other than the one observed: what it adds to the market
    and what it does not confirm. ``cruza``: whether the order can act with it."""

    minuto: datetime
    motivo: str
    cruza: bool
    supuestos: frozenset[Supuesto] = frozenset()
    descartados: frozenset[Supuesto] = frozenset()


@dataclass(frozen=True, slots=True)
class Mundo:
    """A joint world: the versions that it does not take as observed, in order, its line, with
    the windows of its minutes, and its market."""

    versiones: tuple[Version, ...]
    linea: Simulacion
    tabla: tuple[Ventana, ...]
    mercado: Mercado = field(compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class Mundos:
    """The worlds of a result, the observed one first. Without a bound, only that one."""

    mundos: tuple[Mundo, ...]
    acotados: bool
    dudosos: frozenset[Clave] = frozenset()  # what is in doubt in some world
    falta: str | None = None  # why there is no bound
    # The one of the best end of every T_k without its mark, if it gives a range (§7.6.5).
    mejor: Mundo | None = None

    @property
    def peor(self) -> Mundo:
        """What is followed: the world with the worst result, the first one on a tie."""
        return min(self.mundos, key=lambda m: m.linea.posicion.res)

    @property
    def todos(self) -> tuple[Mundo, ...]:
        """All that its range and its bound rest on."""
        return self.mundos if self.mejor is None else (*self.mundos, self.mejor)

    @property
    def rango(self) -> tuple[Decimal, Decimal]:
        """[best, worst] of the ends of all of them: each is a complete line."""
        ends = [rango(m.linea) for m in self.todos]
        return max(best for best, _ in ends), min(worst for _, worst in ends)

    @property
    def soporte(self) -> frozenset[str]:
        """The books that the bound and the range rest on (F3)."""
        return frozenset(b for m in self.todos for b in m.linea.soporte)


class _SinCota(Exception):
    """What leaves the worlds without a bound, and the doubtful minute it is about, if any."""

    def __init__(self, falta: str, clave: Clave | None = None) -> None:
        super().__init__(falta)
        self.clave = clave


def _floor(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _precio(value: str | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(value)


def con_supuestos(
    mercado: Mercado, supuestos: frozenset[Supuesto], descartados: frozenset[Supuesto]
) -> Mercado:
    """The market of a version: without what it does not confirm, with what it supposes. An
    operation not confirmed was received all the same (``Mercado.sin_confirmar``)."""
    if not supuestos and not descartados:
        return mercado
    nuevas = frozenset(s for s in supuestos if isinstance(s, Operacion))
    ops = [o for o in mercado.operaciones if o not in descartados]
    ops += nuevas
    velas = [v for v in mercado.velas if v not in descartados]
    velas += [s for s in supuestos if isinstance(s, VelaLast)]
    return replace(
        mercado,
        operaciones=tuple(sorted(ops, key=lambda o: (o.tau, o.secuencia))),
        velas=tuple(sorted(velas, key=lambda v: v.minuto)),
        sin_confirmar=(
            *mercado.sin_confirmar,
            *(o for o in mercado.operaciones if o in descartados),
        ),
        supuestas=mercado.supuestas | nuevas,
    )


def _umbrales(
    minute: datetime,
    linea: Simulacion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
) -> tuple[set[datetime], set[datetime]]:
    """The instants at which what the engine does with the operation of an alternative can
    change (F5E2A-17), for its instant and for its reception. The engine compares what it
    schedules from that operation (at its instant; from its release, the trigger, the
    decision ``+ q`` and the attempt ``+ q + lambda``) with each instant it knows
    (``_instantes``): exactly in its queue, for which stop and which crossing it is and for what
    a decision knew to have happened; and by the minutes of an event widened by ``delta``
    (``orden_directo``). The confirmation of the target is not one of them: a crossing that the
    decision of an exit knew to have happened comes before what the exit does, booked or not
    (F5-E2c). A version is never released after an operation that comes after it: it is received
    by ``τ + L``, and nothing is released before its own ``τ + L``. The book of an attempt
    changes only when a book arrives, a proof of life comes or expires, or the channel
    disconnects. The release is the reception itself, ``τ + L``, or an instant fixed in the
    class of ``τ`` (``_cortes_marca``); ``τ + L`` meets the cuts of the reception, as the
    operation of a pair takes its least ``τ``, received ``L`` later (``_representantes``).
    Between two consecutive instants of a set nothing of that changes."""
    lam, V, delta = tiempos.lam, tiempos.V, tiempos.delta
    t_con0 = plan.t_d + lam + tiempos.c
    sucesos, cola = _instantes(linea, plan, mercado, tiempos, q, hasta)
    known = sucesos | cola
    previas = [o for o in fuentes(mercado, hasta, tiempos.L)[0] if o.t_lib <= t_con0]
    if previas:
        known.add(max(previas, key=lambda o: (o.tau, o.secuencia)).tau)
    # the minutes that a widened event touches, from the minute to the last attempt from it
    last = (MINUTE + tiempos.L + q + lam + delta) // MINUTE + 1
    limites = {minute + k * MINUTE + n for k in range(last + 1) for n in (delta, -delta)}
    # Of the books and their proofs, those that an attempt from an operation of the minute meets.
    lo = minute + q + lam - _US
    hi = lo + MINUTE + tiempos.L + _US
    libros, pruebas = mercado.libros, mercado.pruebas_libro
    libro = {r.disponible_en for r in libros[recibidos(libros, lo) : recibidos(libros, hi)]}
    for n in (ZERO_TIME, V):
        near = pruebas[bisect.bisect_right(pruebas, lo - n) : bisect.bisect_right(pruebas, hi - n)]
        libro |= {p + n for p in near}
    libro |= {t for d in mercado.desconexiones for t in (d.instante, d.disponible_en)}
    rec = {e - s for e in known for s in (ZERO_TIME, q, q + lam)}
    rec |= {e - q - lam for e in limites | libro}
    marca_tau, marca_rec = _cortes_marca(minute, mercado, tiempos)
    return known | limites | marca_tau, rec | marca_rec


def _decisiones(
    linea: Simulacion, plan: Plan, tiempos: Tiempos, q: timedelta, hasta: datetime
) -> tuple[datetime, ...]:
    """When the exit of any line decides something: itself, with the cancellation of the target,
    and each of its attempts."""
    out = {s.instante - tiempos.lam for s in _partes(linea) if isinstance(s, SalidaMercado)}
    out |= {s.t_d for s in plan.salidas if s.t_d <= hasta}
    out |= {t + q for t in _disparos(linea)}
    return tuple(sorted(out))


def _partes(linea: Simulacion) -> list[SucesoEconomico]:
    """The events of everything simulated: of the line followed, and of the others."""
    return [p.suceso for v in linea.vidas for a in v.asentados for p in a.partes]


def _disparos(linea: Simulacion) -> set[datetime]:
    return {v.disparo.instante for v in linea.vidas if v.disparo is not None}


def _instantes(
    linea: Simulacion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
) -> tuple[set[datetime], set[datetime]]:
    """What the engine compares an operation of an alternative with: the instants of the events
    that have an order (those of the market that the line takes, and what its exit did), and the
    rest: the memories of the position, the releases (of what crosses the stop or the target, and
    of every event), the consumptions of the bridge, and the decisions of its exit."""
    lam, c = tiempos.lam, tiempos.c
    t_x0 = plan.t_d + lam
    direccion = linea.posicion.direccion
    partes = _partes(linea)
    sucesos = {v.instante for v in linea.vistos} | {s.instante for s in partes}
    cola = {plan.t_d, t_x0, t_x0 + c, t_x0 + c + lam, hasta}
    for o in mercado.operaciones:
        if _cruza(plan, direccion, o.precio):
            cola |= {o.tau, o.t_lib}
    cola |= {t for v in mercado.velas for t in (v.minuto, v.disponible_en, v.t_lib)}
    cola |= {at for _, at in acreditados(mercado)}
    cola |= {v.visto for v in linea.vistos if v.visto is not None}
    cola |= {s.instante - lam for s in partes if isinstance(s, SalidaMercado)}
    cola |= {t + n for t in _disparos(linea) for n in (ZERO_TIME, q)}
    cola |= set(_consumos(plan, mercado, tiempos, hasta))
    return sucesos, cola


def _tope(tau: datetime, canales: Canales, tiempos: Tiempos, propia: bool):
    """The first instant with ``W >= τ`` (``kbot.sim.marca``), or None: each channel reaches
    τ at its own instant and W at the last of them. The last, an event channel, from
    ``τ + L`` once a proof of life ``p >= τ + L - V`` has come (with ``propia``, the reception
    of the version is one); a periodic channel, with the first value whose ``τ`` reaches it."""
    L, V = tiempos.L, tiempos.V
    out: list[datetime] = []
    for canal, alcance in zip(canales, canales.liberador(L, V).alcances, strict=True):
        if isinstance(canal, CanalSucesos):
            if propia:
                out.append(tau + L)
                continue
            i = bisect.bisect_left(canal.pruebas, tau + L - V)
            if i == len(canal.pruebas):
                return None
            out.append(max(tau + L, canal.pruebas[i]))
        else:
            reach = alcance(tau)
            if reach is None:
                return None
            out.append(reach)
    return max(out)


def _forma(tau: datetime, canales: Canales, tiempos: Tiempos) -> tuple:
    """How the release depends on τ: ``τ + L``, a fixed instant, or none."""

    def one(propia: bool) -> tuple:
        t = _tope(tau, canales, tiempos, propia)
        return ("nunca",) if t is None else ("L",) if t == tau + tiempos.L else ("fijo", t)

    return (one(False), one(True))


def _cortes_marca(
    minute: datetime, mercado: Mercado, tiempos: Tiempos
) -> tuple[set[datetime], set[datetime]]:
    """Where the release by the channels changes how it depends on the instant of the
    version and on its reception (F5E2A-17): for τ, an arrival against ``τ + L``, the first
    proof of life of the last within V, the first periodic value that reaches τ (only where
    the release changes, ``_forma``); for the reception, without the last, each arrival of a
    periodic channel."""
    canales = mercado.canales
    if not canales:
        return set(), set()
    L, V = tiempos.L, tiempos.V
    candidatos: set[datetime] = set()
    rec: set[datetime] = set()
    sucesos = any(isinstance(canal, CanalSucesos) for canal in canales)

    def del_minuto(instantes: Sequence[datetime], antes: timedelta) -> set[datetime]:
        """The instants of the minute that are ``antes`` before one of these."""
        lo = bisect.bisect_left(instantes, minute + antes)
        hi = bisect.bisect_left(instantes, minute + MINUTE + antes)
        return {t - antes for t in instantes[lo:hi]}

    for canal, (llegadas, valores) in zip(canales, canales.en_orden, strict=True):
        candidatos |= del_minuto(llegadas, L)
        if isinstance(canal, CanalSucesos):
            candidatos |= del_minuto(llegadas, L - V)
        else:
            candidatos |= del_minuto(valores, ZERO_TIME)
            if not sucesos:
                rec |= set(llegadas)
    tau: set[datetime] = set()
    for x in sorted(candidatos):
        here = _forma(x, canales, tiempos)
        if here != _forma(x - _US, canales, tiempos) or here != _forma(x + _US, canales, tiempos):
            tau.add(x)
    return tau, rec


def _liberacion(
    tau: datetime, recibida: datetime, mercado: Mercado, tiempos: Tiempos
) -> datetime | None:
    """The release of a version received at ``recibida`` (F5E2A-17): without channels (a market
    of the tests), the reception itself; with them, the first instant from it with ``W >= τ``
    (``kbot.sim.marca.t_lib``), with the channels as recorded. Its own reception, a proof of life
    of the last, changes no release unless the connection was silent, and then there is no bound
    (``_callada``). One the channels never reach is not released."""
    if not mercado.canales:
        return recibida
    return mercado.canales.liberador(tiempos.L, tiempos.V)(tau, recibida)


def _alcance(minute: datetime, tiempos: Tiempos, q: timedelta) -> tuple[datetime, datetime]:
    """Beyond these instants nothing compares differently with the operation of the minute:
    what it schedules is within ``L + q + lambda`` of the minute, and two events touch the
    same minute only within ``delta`` and a minute (``orden_directo``)."""
    margen = tiempos.delta + MINUTE + tiempos.L + q + tiempos.lam
    return minute - margen, minute + MINUTE + margen


def _cruza(plan: Plan, direccion: int, precio: Decimal) -> bool:
    """Whether ``precio`` crosses the stop, any of its levels (02 §7.4.6) or the target."""
    stops = [plan.stop, *(n.nivel for n in plan.stops)] if plan.stop is not None else []
    return any(stop_atravesado(direccion, s, precio) for s in stops) or (
        plan.objetivo is not None and objetivo_atravesado(direccion, plan.objetivo, precio)
    )


def _niveles(plan: Plan, hasta: datetime) -> tuple[tuple[datetime, Decimal], ...]:
    """The levels of the stop consumed by ``hasta`` (02 §7.4.6; F5E4A-02)."""
    return tuple((n.desde, n.nivel) for n in plan.stops if n.desde <= hasta)


def _consumos(plan: Plan, mercado: Mercado, tiempos: Tiempos, hasta: datetime) -> list[datetime]:
    """The instants of the bridge the engine compares an operation with (F5E4A-03): each level
    from its consumption, with the freshness of the last and the last released then; and each
    cierre at its tau_c (against the trigger) and its t_x (the cancellation of the target)."""
    out: list[datetime] = []
    ops, _ = fuentes(mercado, hasta, tiempos.L)
    for desde, _ in _niveles(plan, hasta):
        out.append(desde)
        if plan.frescura is not None:
            out.append(desde - plan.frescura)
        previas = [o for o in ops if o.t_lib <= desde]
        if previas:
            out.append(max(previas, key=lambda o: (o.tau, o.secuencia)).tau)
    for s in plan.salidas:
        if s.t_d <= hasta:
            out += [s.t_d, s.t_d + tiempos.lam]
    return out


def _nivel_en(plan: Plan, at: datetime, hasta: datetime) -> Decimal | None:
    """The level of the stop in force at ``at``."""
    nivel = plan.stop
    for desde, value in _niveles(plan, hasta):
        if desde <= at:
            nivel = value
    return nivel


def _niveles_desde(plan: Plan, minute: datetime, hasta: datetime) -> tuple[Decimal, ...]:
    """Every level of the stop in force at some instant from ``minute`` to ``hasta``."""
    first = _nivel_en(plan, minute, hasta)
    later = [value for desde, value in _niveles(plan, hasta) if desde > minute]
    return tuple(dict.fromkeys(v for v in (first, *later) if v is not None))


def _clases(lo: datetime, hi: datetime, cortes: set[datetime]) -> list[tuple[datetime, datetime]]:
    """[lo, hi] cut at each instant: each cut by itself and each gap between two."""
    out: list[tuple[datetime, datetime]] = []
    start = lo
    for t in sorted(x for x in cortes if lo <= x <= hi):
        if start <= t - _US:
            out.append((start, t - _US))
        out.append((t, t))
        start = t + _US
    if start <= hi:
        out.append((start, hi))
    return out


@dataclass(frozen=True, slots=True)
class _Contexto:
    """What the signature of an operation of an alternative compares it with."""

    linea: Simulacion
    plan: Plan
    mercado: Mercado
    tiempos: Tiempos
    q: timedelta
    hasta: datetime
    cola: tuple[datetime, ...]  # the instants of everything in the queue of the engine
    sucesos: tuple[datetime, ...]  # those of the events with an order (the components)
    decisiones: tuple[datetime, ...]  # those at which the exit of the line decides something
    # What the line takes of the last (``fuentes``): not what came late to a minute of a gap.
    operaciones: tuple[Operacion, ...]
    velas: tuple[VelaLast, ...]
    # The next attempt from each place among the books and the proofs: it depends only on what
    # comes after it (``siguiente_intento``).
    proximos: dict[tuple[int, int, frozenset[str]], object] = field(default_factory=dict)


def _contexto(
    minute: datetime,
    linea: Simulacion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
) -> _Contexto:
    """What the engine compares with, near the minute (``_instantes``)."""
    sucesos, cola = _instantes(linea, plan, mercado, tiempos, q, hasta)
    lo, hi = _alcance(minute, tiempos, q)
    if mercado.canales:
        # The channels can release the version at any instant up to ``hasta``.
        hi = max(hi, hasta + (hi - minute - MINUTE))
    sucesos = {e for e in sucesos if lo <= e <= hi}
    cola = {e for e in cola if lo <= e <= hi} | sucesos | {hasta}
    ops, velas = fuentes(mercado, hasta, tiempos.L)
    return _Contexto(
        linea,
        plan,
        mercado,
        tiempos,
        q,
        hasta,
        tuple(sorted(cola)),
        tuple(sorted(sucesos)),
        _decisiones(linea, plan, tiempos, q, hasta),
        tuple(ops),
        tuple(velas),
    )


def _lecturas(mercado: Mercado, tiempos: Tiempos) -> tuple[Mercado, ...]:
    """The market, for what a decision knew to have happened (``visto_last``), when operations
    came with two versions: as it is, with the least that all the versions say, and with all that
    any of them says (F5E5B-10). What the three say of a crossing, every choice of versions says."""
    versiones: dict[int, list[Operacion]] = {}
    for v in mercado.variantes:
        r = _liberacion(v.tau, v.disponible_en, mercado, tiempos)
        op = Operacion(v.tau, v.precio, v.secuencia, v.disponible_en, r or _NUNCA)
        versiones.setdefault(v.secuencia, []).append(op)
    minimo = [
        replace(min(ops, key=lambda o: o.tau), t_lib=max(o.t_lib for o in ops))
        for ops in versiones.values()
    ]
    todas = [o for ops in versiones.values() for o in ops]
    firmes = [o for o in mercado.operaciones if o.secuencia not in versiones]
    otras = tuple(o for o in mercado.sin_confirmar if o.secuencia not in versiones)
    return (
        mercado,
        *(
            replace(mercado, operaciones=(*firmes, *ops), sin_confirmar=otras)
            for ops in (minimo, todas)
        ),
    )


def _siguiente(ctx: _Contexto, desde: datetime, used: frozenset[str]):
    """``siguiente_intento`` from ``desde``: the same for every ``desde`` with the same books and
    proofs after it."""
    m, tiempos = ctx.mercado, ctx.tiempos
    key = (recibidos(m.libros, desde), bisect.bisect_right(m.pruebas_libro, desde), used)
    if key not in ctx.proximos:
        ctx.proximos[key] = siguiente_intento(
            m.libros, m.desconexiones, m.pruebas_libro, desde, used, tiempos.V, tiempos.lam
        )
    return ctx.proximos[key]


def _signo(d: timedelta) -> int:
    return (d > ZERO_TIME) - (d < ZERO_TIME)


def _en_cola(ctx: _Contexto, x: datetime) -> tuple[int, ...]:
    return tuple(_signo(x - e) for e in ctx.cola)


def _como_suceso(ctx: _Contexto, x: datetime) -> tuple[object, ...]:
    """How the engine orders an event at ``x`` with each event: in its queue and by
    ``orden_directo``. What a decision knew to have happened comes before what it does: that is
    in ``_vistas``."""
    delta = ctx.tiempos.delta
    own = Suceso("x", x)
    return _en_cola(ctx, x), tuple(orden_directo(own, Suceso("e", e), delta) for e in ctx.sucesos)


def _vistas(
    ctx: _Contexto,
    op: Operacion | None,
    cruce: Operacion | None,
    decisiones: Sequence[datetime],
) -> tuple[object, ...]:
    """Which of the decisions knew that each crossing of the target had happened (§7.2.6), with
    ``op`` among what was received: it may be the crossing, or come after it."""
    plan, m = ctx.plan, ctx.mercado
    if plan.objetivo is None:
        return ()
    t_act = plan.t_d + ctx.tiempos.lam + ctx.tiempos.c + ctx.tiempos.lam
    vela = cruce_objetivo_velas(ctx.velas, t_act, ctx.linea.posicion.direccion, plan.objetivo)
    con = m if op is None else replace(m, operaciones=(*m.operaciones, op))
    cruces = [x for x in (cruce, vela) if x is not None]
    return tuple(_sabido(x, con, ctx.hasta, decisiones) for x in cruces)


def _sabido(
    cruce: Operacion | VelaLast, mercado: Mercado, hasta: datetime, decisiones: Sequence[datetime]
) -> tuple[bool, ...]:
    """Which of the decisions knew that a crossing of the last had happened (``visto_last``)."""
    visto = visto_last(cruce, mercado, hasta)
    return tuple(visto <= t for t in decisiones)


def _firma(ctx: _Contexto, op: Operacion | None) -> tuple:
    """Everything the line does with ``op`` depends on (F5E2A-17; without it, None, that of the line
    itself: an operation with that signature changes nothing): which stop it triggers
    and when (``disparo_stop``), which crossing of the target it is (``cruce_objetivo``),
    the books of the first attempt and of the next one, how the engine orders the events it
    schedules from it with the rest, and which decisions knew that the target had been crossed
    (``_vistas``). The release of that crossing is not in it: it only dates what is booked, and
    tells whether an exit goes on with the position known closed; one that does, decided after
    that release, finds nothing in any order. Two operations with the
    same signature give the same result, the same range and the same bound, and the same
    residual state while the position closes or the operation does not act itself. The
    instants of an operation that triggers the stop or executes the target (the memory of the
    trigger, the orders since its attempt) are not in its signature: while the position stays
    open they stay in its residual state, and they differ from one operation to another
    (F5E2A-20). Such a version has no bound (``_juzgar``), so one operation stands for all."""
    plan, m, tiempos, q, hasta = ctx.plan, ctx.mercado, ctx.tiempos, ctx.q, ctx.hasta
    lam, V = tiempos.lam, tiempos.V
    direccion = ctx.linea.posicion.direccion
    ops = (*ctx.operaciones, op) if op is not None and op.t_lib <= hasta else ctx.operaciones
    t_con0 = plan.t_d + lam + tiempos.c
    firma: list[object] = []
    decisiones = ctx.decisiones
    d = (
        disparo_stop(ops, t_con0, direccion, plan.stop, _niveles(plan, hasta), plan.frescura)
        if plan.stop is not None
        else None
    )
    if d is not None and op is not None and d.operacion is op:
        t_d = d.instante + q
        t_x = t_d + lam
        first = primer_intento(m.libros, m.desconexiones, m.pruebas_libro, t_x, V)
        used = frozenset({first.libro.book_id}) if first is not None else frozenset()
        nxt = _siguiente(ctx, t_x, used)
        firma += [
            "dispara",
            first.libro.book_id if first is not None else None,
            (nxt.t_x, nxt.libro.book_id) if nxt is not None else None,
            _en_cola(ctx, d.instante),  # the memory of the trigger
            _en_cola(ctx, t_d),  # its decision and the cancellation of the target
            _como_suceso(ctx, t_x),  # its attempt and the cancellation
        ]
        # Its own decisions: those after the next attempt depend only on that one.
        decisiones = (t_d,) if nxt is None else (t_d, nxt.t_x - lam)
    else:
        firma.append((d.operacion, d.instante) if d is not None else None)
    t_act = t_con0 + lam
    cruce = (
        cruce_objetivo(ops, t_act, direccion, plan.objetivo) if plan.objetivo is not None else None
    )
    if cruce is not None and cruce is op:
        firma += ["ejecuta", _como_suceso(ctx, op.tau)]
    else:
        firma.append(cruce)
    return (*firma, _vistas(ctx, op, cruce, decisiones))


def _representantes(
    minute: datetime,
    price: Decimal,
    linea: Simulacion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    secuencia: int = _SECUENCIA,
) -> list[Operacion] | None:
    """The operations that stand for every operation of the alternative: at an instant of
    the minute, received at it or up to ``L`` later, released as the channels release it
    (``_liberacion``) and known by ``hasta`` (F5E2A-17). The instant and the reception are
    cut at every instant of ``_umbrales``: in each pair of classes that a valid operation
    reaches, the signature (``_firma``) of its release is the same. The operation of a pair is
    received as late as the pair allows. One operation stands for each signature: the earliest,
    and of those of its instant the last received, whatever the cuts that separate nothing. None
    if there are more than ``_MAX_VERSIONES``: the alternative is then not bounded."""
    cortes_tau, cortes_rec = _umbrales(minute, linea, plan, mercado, tiempos, q, hasta)
    last = min(minute + MINUTE - _US, hasta)
    if last < minute:
        return []
    L = tiempos.L
    taus = _clases(minute, last, cortes_tau)
    recs = _clases(minute, min(last + L, hasta), cortes_rec)
    ctx = _contexto(minute, linea, plan, mercado, tiempos, q, hasta)
    seen: dict[tuple, Operacion] = {}
    ends = [d_hi for _, d_hi in recs]
    for t_lo, t_hi in taus:
        for d_lo, d_hi in recs[bisect.bisect_left(ends, t_lo) :]:
            if d_lo > t_hi + L:
                break
            # The least tau in [t_lo, t_hi] received in [d_lo, d_hi] at most L later, and its
            # latest reception there.
            tau = max(t_lo, d_lo - L)
            if tau > min(t_hi, d_hi):
                continue
            recibida = min(d_hi, tau + L)
            r = _liberacion(tau, recibida, mercado, tiempos)
            if r is None or r > hasta:
                continue  # not known yet: the line itself
            op = Operacion(tau, price, secuencia, recibida, r)
            firma = _firma(ctx, op)
            otra = seen.get(firma)
            if otra is None or (otra.tau == tau and otra.disponible_en < recibida):
                seen[firma] = op
            if len(seen) > _MAX_VERSIONES:
                return None
    return list(seen.values())


def _doble(estado: MinutoLast, maximo: bool) -> tuple[Decimal, ...] | None:
    """The two extremes of a discrepant minute; None for one without operations."""
    pair = estado.maximos if maximo else estado.minimos
    if estado.estado != "discrepante" or pair is None:
        return None
    return tuple(_precio(v) for v in pair)


@dataclass(frozen=True, slots=True)
class _Caso:
    """What does not change from one world to another."""

    posicion: Posicion  # before its entry
    plan: Plan
    tiempos: Tiempos
    q: timedelta
    hasta: datetime
    b_ramas: int
    series: Series
    # The minutes that can be in doubt, in order, whatever windows have them; those of them whose
    # source is not a candle; and of these, those with the connection silent (``_callada``).
    dudas: tuple[datetime, ...]
    vivas: tuple[datetime, ...]
    mudas: tuple[datetime, ...]
    # Those of a gap that were credited, let the progress go on, and have a trade after all: they
    # have no source until their candle comes (02 §7.6.4).
    desmentidos: tuple[datetime, ...]
    variantes: tuple[Variante, ...]  # those whose minute has its operations for source
    trabajo: Trabajo  # shared by all the worlds

    def linea(self, mercado: Mercado) -> Simulacion:
        return peor_rama(
            lambda eleccion: simular(
                self.posicion,
                self.plan,
                mercado,
                self.tiempos,
                self.q,
                self.hasta,
                self.b_ramas,
                eleccion,
                trabajo=self.trabajo,
            )
        )

    def mundo(self, versiones: tuple[Version, ...], mercado: Mercado) -> Mundo:
        linea = self.linea(mercado)
        futuros = isinstance(self.posicion.instrumento, Futuros)
        tabla = ventanas(linea, self.plan, self.tiempos, futuros, self.hasta, mercado)
        return Mundo(versiones, linea, tabla, mercado)


def _cambio(linea: Simulacion, eleccion: Eleccion) -> Eleccion | None:
    """The choice that follows the worst branch of the first component bounded later by
    another one, or None if there is none."""
    for r in linea.resoluciones:
        if r.acotada and r.peor_rama is not None and r.peor_rama != r.eleccion and r.clave:
            return tuple(sorted({**dict(eleccion), r.clave: r.peor_rama}.items()))
    return None


def peor_rama(replay: Callable[[Eleccion], Simulacion]) -> Simulacion:
    """The line that follows the worst branch of every component bounded later (F5E2A-14)."""
    vistas: dict[Eleccion, Simulacion] = {}
    eleccion: Eleccion = ()
    while eleccion not in vistas:
        vistas[eleccion] = linea = replay(eleccion)
        cambio = _cambio(linea, eleccion)
        if cambio is None:
            return linea
        eleccion = cambio
    # Each points to another: all of them bounded, so the worst is the least.
    return vistas[min(vistas, key=lambda e: (vistas[e].posicion.res, e))]


def _niveles_de(caso: _Caso, motivo: str, minute: datetime) -> tuple[Decimal, ...]:
    """The levels of the order that an operation of the minute could cross: for the stop, every
    one in force from the minute on (also the one that a later consumption judged with an
    operation of the minute, F5E4A-03)."""
    plan = caso.plan
    if motivo != "stop":
        return (plan.objetivo,) if plan.objetivo is not None else ()
    return _niveles_desde(plan, minute, caso.hasta)


def _alcanzados(
    motivo: str, direccion: int, niveles: tuple[Decimal, ...], extremo: Decimal | None
) -> list[Decimal]:
    """One price for each set of levels of the order that an operation up to ``extremo`` can
    cross (at any price, if there is none): that of each level it reaches. The fill of a stop is
    that of a book and that of a target, its own price, so any other of the set does the same."""
    if motivo == "stop":
        return [n for n in niveles if extremo is None or stop_atravesado(direccion, n, extremo)]
    with accounting():  # exact, never the caller's context: it has to cross (F5E2C-08)
        paso = _PASO if direccion == 1 else -_PASO  # its sign too: a minus also rounds
        return [
            n + paso
            for n in niveles
            if extremo is None or objetivo_atravesado(direccion, n, extremo)
        ]


def _dudosos(caso: _Caso, mundo: Mundo) -> list[tuple[Clave, list[Ventana]]]:
    """The doubtful minutes of the windows of a world, in order, each with its windows: first
    those of the stop, then those of the target. Also a discrepant one with the same extreme in
    both versions: what is missing in it may not be the extreme. A minute without its state has
    no version yet, and the classification waits for it."""
    found: dict[Clave, list[Ventana]] = {}
    for ventana in mundo.tabla:
        if ventana.serie is not Serie.LAST or ventana.dimension is None:
            continue
        if ventana.uso is Uso.MIRADA:
            continue  # no version of it is simulated (``_entera``)
        first = bisect.bisect_left(caso.dudas, _floor(ventana.desde))
        for minute in caso.dudas[first : bisect.bisect_right(caso.dudas, ventana.hasta)]:
            found.setdefault((minute, ventana.motivo), []).append(ventana)
    return sorted(found.items(), key=lambda x: _orden(x[0]))


def _callada(
    pruebas: Sequence[datetime], minute: datetime, tiempos: Tiempos, hasta: datetime
) -> bool:
    """Whether the reception of an operation of the minute, at its instant or up to ``L`` later,
    could be the only proof of life of some instant up to ``hasta``: it would break a silence of
    more than ``V``. If not, the channel was alive all the time, and one more proof changes
    neither what is released nor which book is admissible."""
    end = minute + MINUTE + tiempos.L
    i = bisect.bisect_right(pruebas, minute)
    if i == 0:
        return True
    while pruebas[i - 1] < end:
        later = pruebas[i] if i < len(pruebas) else hasta
        if later - pruebas[i - 1] > tiempos.V:
            return True
        if i == len(pruebas):
            return False
        i += 1
    return False


def _entera(caso: _Caso, mundo: Mundo) -> None:
    """Whether an operation that crosses nothing can change what a world does (F5E2C-07).

    In the life of the position, one that was not received, by its reception, if the connection
    was silent. And in each look of the stop, while a line has it supervised: the last one
    received has to be confirmed by the two versions of its minute (without it, the stop would
    look at an earlier one); and if it sets off the stop, no other may be missing after it. A
    minute counts whole there: that is the prudent side. The entry had a price of reference (02
    §7.4.4), so there is a last one when the supervision begins; without it, no minute before
    would have a window."""
    linea, tiempos = mundo.linea, caso.tiempos
    if linea.entrada is None or linea.entrada.cancelled:
        return
    fin = max(v.fin(caso.hasta, tiempos.delta) for v in linea.vidas)
    inicio = caso.plan.t_d + tiempos.lam - tiempos.V - MINUTE - tiempos.L
    for minute in caso.mudas:
        if inicio < minute <= fin:
            raise _SinCota(
                f"{minute:%H:%M}: the connection was silent for more than V", (minute, "conexion")
            )
    vigilado = [v.hasta for v in mundo.tabla if v.motivo == "stop" and v.uso is Uso.DESCARTE]
    for k, mirada in enumerate(linea.miradas):
        if not vigilado or mirada.instante > max(vigilado):
            break
        last = mirada.recibida
        if last is None:
            if k == 0 and caso.vivas and caso.vivas[0] < _floor(mirada.instante):
                minute = caso.vivas[0]
                raise _SinCota(
                    f"stop, {minute:%H:%M}: nothing was received before the start", (minute, "stop")
                )
            continue
        minute = _floor(last.tau)
        if minute in caso.vivas and not _confirmada(caso.series.last[minute], last.precio):
            raise _SinCota(
                f"stop, {minute:%H:%M}: the last one at a look is not confirmed", (minute, "stop")
            )
        first = bisect.bisect_left(caso.dudas, minute)
        if mirada.dispara and first < len(caso.dudas) and caso.dudas[first] <= mirada.instante:
            minute = caso.dudas[first]
            raise _SinCota(
                f"stop, {minute:%H:%M}: the last one at a look may not be the last",
                (minute, "stop"),
            )


def _desmentida(caso: _Caso, mundo: Mundo) -> None:
    """Whether a minute of a window has no source any more: the list showed it without trades, what
    comes after it was processed, and then one of it was known. The minute of a gap says nothing
    without its candle, so there is no bound until it comes (02 §7.2.8)."""
    for ventana in mundo.tabla:
        if ventana.serie is Serie.LAST:
            for minute in caso.desmentidos:
                if _floor(ventana.desde) <= minute <= ventana.hasta:
                    raise _SinCota(
                        f"{ventana.motivo}, {minute:%H:%M}: a trade in a credited minute",
                        (minute, ventana.motivo),
                    )


def _sin_variantes(caso: _Caso, mundo: Mundo) -> None:
    """Whether another version of an operation can change what a world does (F5E5B-09). The first
    one received is only the one that was seen first: none of them is known to be true. So there
    is no bound if one of them, whichever, reaches a level of an order in one of its windows; nor
    if one is of the time between the last one received at a look of the stop and that look,
    itself included: the last one could be another; nor if a decision of the exit knew of the
    crossing of the target, or not, by which of them is true (``_sin_testigo``, F5E5B-10). The
    rest change nothing: there is nothing else that the engine takes from an operation."""
    linea, direccion = mundo.linea, mundo.linea.posicion.direccion
    vigilado = [v.hasta for v in mundo.tabla if v.motivo == "stop" and v.uso is Uso.DESCARTE]
    for v in caso.variantes:
        minute = _floor(v.tau)
        for ventana in mundo.tabla:
            if ventana.serie is not Serie.LAST or ventana.dimension is None:
                continue
            if ventana.uso is Uso.MIRADA or not _floor(ventana.desde) <= minute <= ventana.hasta:
                continue
            motivo = ventana.motivo
            if _alcanzados(motivo, direccion, _niveles_de(caso, motivo, minute), v.precio):
                raise _SinCota(
                    f"{motivo}, {minute:%H:%M}: two versions of an operation", (minute, motivo)
                )
        for mirada in linea.miradas:
            if not vigilado or mirada.instante > max(vigilado):
                break
            last = mirada.recibida
            if v.tau <= mirada.instante and (last is None or last.tau <= v.tau):
                raise _SinCota(
                    f"stop, {minute:%H:%M}: the last one at a look has two versions",
                    (minute, "stop"),
                )
    if caso.plan.objetivo is not None and mundo.mercado.variantes:
        _sin_testigo(caso, mundo)


def _sin_testigo(caso: _Caso, mundo: Mundo) -> None:
    """Whether what a decision of the exit knew of a crossing of the target, that puts one before
    the other (§7.2.6), depends on which version of an operation is true (F5E5B-10). An operation
    says that the last had reached its instant, whatever its price: it needs to cross nothing nor
    to be the last one of a look. Only for a crossing in a window of the target: out of them it
    competes with nothing.

    The world of an operation that was not received stands for all those of its signature, that
    knew the same with the market as it is. It is the earliest of them, so what it decides comes
    first: what it knew with the least that the versions say, the others knew too. If another one
    knew more by some version, the target goes first, and that order is among those of its own."""
    plan, m, tiempos, hasta = caso.plan, mundo.mercado, caso.tiempos, caso.hasta
    direccion = mundo.linea.posicion.direccion
    t_act = plan.t_d + tiempos.lam + tiempos.c + tiempos.lam
    ops, velas = fuentes(m, hasta, tiempos.L)
    cruces = [
        (x.tau if isinstance(x, Operacion) else x.minuto, x)
        for x in (
            cruce_objetivo(ops, t_act, direccion, plan.objetivo),
            cruce_objetivo_velas(velas, t_act, direccion, plan.objetivo),
        )
        if x is not None
    ]
    decisiones = _decisiones(mundo.linea, plan, tiempos, caso.q, hasta)
    lecturas = _lecturas(m, tiempos)
    for tau, cruce in cruces:
        minute = _floor(tau)
        if (
            any(
                v.serie is Serie.LAST
                and v.motivo == "objetivo"
                and _floor(v.desde) <= minute <= v.hasta
                for v in mundo.tabla
            )
            and len({_sabido(cruce, x, hasta, decisiones) for x in lecturas}) > 1
        ):
            raise _SinCota(
                f"objetivo, {minute:%H:%M}: what a decision knew of it has two versions",
                (minute, "objetivo"),
            )


def _confirmada(estado: MinutoLast, precio: Decimal) -> bool:
    """Whether an operation received in a doubtful minute is within its two versions."""
    bajos, altos = _doble(estado, False), _doble(estado, True)
    return bajos is not None and altos is not None and max(bajos) <= precio <= min(altos)


def _orden(clave: Clave) -> tuple[datetime, bool]:
    minute, motivo = clave
    return minute, motivo != "stop"


def _versiones(
    caso: _Caso, mundo: Mundo, clave: Clave, suyas: Sequence[Ventana], simuladas: bool
) -> list[Version]:
    """The versions of a doubtful minute in a world, other than the observed one, for each of the
    windows that have it. Without ``simuladas``, those of an operation that crosses the level
    come as a single one without it: that there is one is all that matters."""
    minute, motivo = clave
    niveles = _niveles_de(caso, motivo, minute)
    if not niveles:
        return []
    out: dict[Version, None] = {}
    for ventana in suyas:
        for version in _de_ventana(caso, mundo, minute, motivo, ventana, niveles, simuladas):
            out[version] = None
    return list(out)


def _de_ventana(
    caso: _Caso,
    mundo: Mundo,
    minute: datetime,
    motivo: str,
    ventana: Ventana,
    niveles: tuple[Decimal, ...],
    simuladas: bool,
) -> list[Version]:
    mercado, tiempos = mundo.mercado, caso.tiempos
    direccion = mundo.linea.posicion.direccion
    maximo = ventana.dimension is Dimension.MAXIMO
    pair = _doble(caso.series.last[minute], maximo)

    def alcanzados(extremo: Decimal | None) -> list[Decimal]:
        return _alcanzados(motivo, direccion, niveles, extremo)

    end = minute + MINUTE
    de_vela = minutos_vela(mercado, caso.hasta, tiempos.L)
    if de_vela is None or minute in de_vela:  # one source per minute (02 §7.3.6)
        if pair is not None and pair[0] == pair[1]:
            return []  # its extremes are all that a candle tells
        vela = next(
            (
                v
                for v in mercado.velas
                if v.minuto == minute and (de_vela is None or admitida(v.minuto, v.disponible_en))
            ),
            None,
        )
        out = []
        # Its extremes are all that a candle tells: that of each version, or one at each level.
        for value in dict.fromkeys(pair if pair is not None else alcanzados(None)):
            alto = vela.alto if vela is not None else value
            bajo = vela.bajo if vela is not None else value
            alto, bajo = (value, bajo) if maximo else (alto, value)
            # Without its candle, the version is released at the end of the minute, and in a
            # gap not before the gap is known (02 §7.3.6).
            late = end if de_vela is None else max(end, de_vela[minute])
            released = (vela.disponible_en, vela.t_lib) if vela is not None else (end, late)
            # One that is not there supposes the trade itself, so it opens nowhere (KS3).
            inherited = vela.apertura if vela is not None else None
            nueva = VelaLast(minute, alto, bajo, *released, inherited)
            if nueva != vela:
                quitada = frozenset({vela}) if vela else frozenset()
                cruza = (
                    bool(alcanzados(value))
                    if motivo == "stop"
                    else any(vela_atraviesa(direccion, n, nueva) for n in niveles)
                )
                out.append(Version(minute, motivo, cruza, frozenset({nueva}), quitada))
        return out
    lejos = None if pair is None else max(pair) if maximo else min(pair)
    precios = alcanzados(lejos)
    if precios and caso.series.last[minute].contraste == "contradictoria":
        raise _SinCota(f"{motivo}, {minute:%H:%M}: two versions of an operation", (minute, motivo))
    if ventana.uso is Uso.CRUCE:
        if pair is None:
            return []  # the operation that a version supposes in it
        out = []
        # Those of the minute that cross a level of the order: the rest change nothing.
        recibidas = [
            o for o in mercado.operaciones if _floor(o.tau) == minute and alcanzados(o.precio)
        ]
        for value in dict.fromkeys(pair):
            quitar = frozenset(
                o for o in recibidas if (o.precio > value if maximo else o.precio < value)
            )
            if not quitar:
                continue  # one further than what was received is for the discard window
            sola = Version(minute, motivo, False, frozenset(), quitar)
            precios = alcanzados(value)
            if not precios or not simuladas or any(o.precio == value for o in recibidas):
                out.append(sola)  # else nothing received explains it: there was one at it
            if precios and not simuladas:
                # After a supposition that acts, it gives no other end (``_absorbida``).
                out.append(Version(minute, motivo, True))
            elif precios:
                sin = _con_version(caso, mundo, sola)
                for price in precios:
                    out += _supuestas(caso, sin, minute, motivo, price, quitar)
        return out
    # One that was not received, up to the farthest extreme of the two versions.
    if not simuladas:
        return [Version(minute, motivo, True)] if precios else []
    return [
        version
        for price in precios
        for version in _supuestas(caso, mundo, minute, motivo, price, frozenset())
    ]


def _supuestas(
    caso: _Caso,
    mundo: Mundo,
    minute: datetime,
    motivo: str,
    price: Decimal,
    quitar: frozenset[Supuesto],
) -> list[Version]:
    """The versions with an operation at ``price`` that was not received, one for each signature
    in the line of ``mundo``: that of the world without ``quitar``, what they do not confirm."""
    linea, mercado = mundo.linea, mundo.mercado
    ctx = _contexto(minute, linea, caso.plan, mercado, caso.tiempos, caso.q, caso.hasta)
    nada = _firma(ctx, None)
    secuencia = min((_SECUENCIA, *(o.secuencia - 1 for o in mercado.operaciones)))
    ops = _representantes(
        minute, price, linea, caso.plan, mercado, caso.tiempos, caso.q, caso.hasta, secuencia
    )
    if ops is None:
        raise _SinCota(f"{motivo}, {minute:%H:%M}: too many versions", (minute, motivo))
    out: dict[Version, None] = {}
    for op in ops:
        if _firma(ctx, op) != nada:
            out[Version(minute, motivo, True, frozenset({op}), quitar)] = None
        elif quitar:  # it changes nothing in the line without them
            out[Version(minute, motivo, False, frozenset(), quitar)] = None
    return list(out)


def _actua(sim: Simulacion, supuestos: frozenset[Supuesto]) -> bool:
    """Whether what a version supposes acts itself in any line: it triggers the stop, or it is the
    crossing of the target that executes."""
    ops = {s for s in supuestos if isinstance(s, Operacion)}
    if not ops:
        return False
    if any(isinstance(v.disparo, Disparo) and v.disparo.operacion in ops for v in sim.vidas):
        return True
    ids = {f"objetivo:op:{o.secuencia}" for o in ops}
    return any(ids & set(a.suceso.split("+")) for v in sim.vidas for a in v.asentados)


def _interviene(linea: Simulacion, version: Version) -> bool:
    """Whether what a version supposes is what sets off the exit of its line, or the crossing of
    its target: then nothing else can do it."""
    if version.motivo == "stop":
        d = linea.disparo
        mine = (
            d.operacion
            if isinstance(d, Disparo)
            else d.vela
            if isinstance(d, DisparoVela)
            else None
        )
        return mine in version.supuestos
    ids = {
        f"objetivo:op:{s.secuencia}" if isinstance(s, Operacion) else f"objetivo:vela:{_sello(s)}"
        for s in version.supuestos
    }
    return any(v.id in ids for v in linea.vistos)


def _sello(vela: VelaLast) -> str:
    return vela.minuto.strftime("%Y%m%dT%H%M%S%fZ")


def _absorbida(mundo: Mundo, primera: Version, otra: Version) -> None:
    """Another supposition that could act, in what is left of the windows of a world where one
    already does (§7.2.12). It gives no other end, so it is not simulated:

    * a crossing of the target against the stop that ``primera`` set off: either the decision of
      the exit knew of it and the target sells all, as in the world with ``otra`` alone; or it
      comes after the cancellation and does nothing; or they compete, and the first of the two
      closes the position, which ends as in one of the two worlds. Not so if the first attempt
      leaves something open, which the target could then sell: a mixture that no other world has;
    * a crossing of the stop after that of the target: its own reception says that the target had
      been crossed, so the target sells all, as in this world;
    * a second crossing of the same order: only the first one counts.

    The world with ``otra`` alone is visited from the one before ``primera``, unless something
    was not confirmed in between."""
    if mundo.versiones[-1] is not primera:
        raise _SinCota("two suppositions, with something not confirmed in between")
    if primera.motivo == "stop" and otra.motivo != "stop" and mundo.linea.parcial:
        raise _SinCota("the exit leaves something open, that a target not received could sell")


def mundos(
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    b_ramas: int,
    series: Series | None = None,
    b_trabajo: int = B_TRABAJO,
) -> Mundos:
    """The joint worlds of a position at ``hasta``. ``posicion`` is the one before its entry.
    Without ``series``, the state of its minutes, there is only the observed one. Only what was
    known at ``hasta`` counts: a later replay, with more data, gives the worlds of then."""
    mercado = mercado.conocido(hasta)
    series = series or Series({}, {})
    trabajo = Trabajo(b_trabajo)
    dudas = tuple(
        sorted(
            minute
            for minute, estado in series.last.items()
            if minute <= hasta
            and (estado.estado == "discrepante" or estado.terminal == "sin_operaciones_probable")
        )
    )
    # One source per minute: where it is the candle, no operation is supposed.
    de_vela = minutos_vela(mercado, hasta, tiempos.L)
    vivas = () if de_vela is None else tuple(m for m in dudas if m not in de_vela)
    pruebas = [mercado.pruebas_libro]
    pruebas += [c.pruebas for c in mercado.canales if isinstance(c, CanalSucesos)]
    mudas = tuple(m for m in vivas if any(_callada(p, m, tiempos, hasta) for p in pruebas))
    variantes = tuple(
        v for v in mercado.variantes if de_vela is not None and _floor(v.tau) not in de_vela
    )
    desmentidos = tuple(
        sorted(
            {
                minute
                for canal in mercado.canales
                if isinstance(canal, CanalSucesos)
                for minute in sin_fuente(canal, hasta, tiempos.L, tiempos.V)
            }
        )
    )
    caso = _Caso(
        *(posicion, plan, tiempos, q, hasta, b_ramas, series),
        *(dudas, vivas, mudas, desmentidos, variantes, trabajo),
    )
    raiz = caso.mundo((), mercado)  # without work for this one there is no result at all
    if raiz.linea.sin_cota:
        return Mundos((raiz,), False, falta="a component or a precautionary exit")
    if raiz.linea.entrada is None or raiz.linea.entrada.cancelled:
        return Mundos((raiz,), True)
    vigentes = libros_vigentes(mercado.libros, hasta)
    residual = estado_residual(raiz.linea.posicion, vigentes)
    hechos = [raiz]
    dudosos: set[Clave] = set()

    def visitar(mundo: Mundo, desde: Clave | None, activa: Version | None) -> None:
        for clave, suyas in _dudosos(caso, mundo):
            # The windows of a version begin where those of the line do: what the start looks at is
            # confirmed (``_entera``). So what is behind was decided already.
            if desde is not None and _orden(clave) <= _orden(desde):
                continue
            versiones = _versiones(caso, mundo, clave, suyas, activa is None)
            # One with the same extreme in both versions counts only if one of its own does.
            if versiones or _difiere(caso, clave, suyas):
                dudosos.add(clave)
            for version in versiones:
                if version.cruza and activa is not None:
                    _absorbida(mundo, activa, version)
                    continue
                otro = _con_version(caso, mundo, version)
                if raiz.linea.suspenso is not None:
                    raise _SinCota(f"in suspense: {raiz.linea.suspenso}")
                _con_cota(otro, residual, vigentes)
                _desmentida(caso, otro)
                _entera(caso, otro)
                _sin_variantes(caso, otro)
                hechos.append(otro)
                if len(hechos) > _MAX_MUNDOS:
                    raise _SinCota("too many worlds")
                own = version.cruza and _interviene(otro.linea, version)
                visitar(otro, clave, version if own else activa)

    try:
        _desmentida(caso, raiz)
        _entera(caso, raiz)
        _sin_variantes(caso, raiz)
        visitar(raiz, None, None)
        mejor = _con_index(caso, hechos, vigentes)
    except _SinCota as error:
        if error.clave is not None:
            dudosos.add(error.clave)
        return Mundos((raiz,), False, frozenset(dudosos), str(error))
    except SinTrabajo as error:
        return Mundos((raiz,), False, frozenset(dudosos), str(error))
    return Mundos(tuple(hechos), True, frozenset(dudosos), mejor=mejor)


def _con_index(caso: _Caso, hechos: Sequence[Mundo], vigentes: frozenset[str]) -> Mundo | None:
    """The life with the best end of each T_k without its mark (02 §7.6.5), or None if they give
    no range: there is none, there is another uncertainty in the life, or both ends liquidate at
    the same mark. Without a bound, ``_SinCota``.

    A funding only touches the margin, and the margin only decides the liquidation. With the worst
    ends there is always the least margin: if nobody is liquidated then, nobody is with any mark
    within the intervals, and all of them execute the same."""
    if not any(sin_mark(m.linea) for m in hechos):
        return None
    if len(hechos) == 1 and _unica(hechos[0].linea):
        peor = hechos[0].linea
        mejor = caso.mundo((), replace(hechos[0].mercado, mejor_index=True))
        if _unica(mejor.linea):
            iguales = _ejecuta(peor, vigentes) == _ejecuta(mejor.linea, vigentes)
            if iguales and not peor.liquidada:
                return mejor
            if iguales:
                return None  # any mark within the interval liquidates there too
            raise _SinCota("the two ends of a T_k without its mark do not do the same")
    if any(m.linea.liquidada for m in hechos):
        raise _SinCota("a T_k without its mark, and something else, before a liquidation")
    return None


def _unica(linea: Simulacion) -> bool:
    """Whether it is all that can come of its life: nothing competes in it or in any order it does
    the same, and there is no other line (that of a precautionary exit)."""
    alone = not linea.otras and not linea.sin_cota
    return alone and all(r.igual for r in linea.resoluciones)


def _ejecuta(linea: Simulacion, vigentes: frozenset[str]) -> tuple[object, ...]:
    """All that a line does to the position but the amount of its fundings, what it waits for, and
    the state that it leaves but the margin."""
    done = tuple(
        (p.suceso.id, p.suceso.instante, *(contable(e, p.suceso.instante) for e in p.eventos))
        for a in linea.asentados
        for p in a.partes
        if p.efecto and not isinstance(p.suceso, FundingTk)
    )
    residual = estado_residual(linea.posicion, vigentes, salvo_margen=True)
    return done, linea.suspenso, linea.pendiente, residual


def _difiere(caso: _Caso, clave: Clave, suyas: Sequence[Ventana]) -> bool:
    """Whether the minute by itself leaves open what the order did (``minuto_last``)."""
    state = caso.series.last[clave[0]]
    return any(minuto_last(state, v.dimension) is Minuto.ALTERNATIVA for v in suyas if v.dimension)


def _con_version(caso: _Caso, mundo: Mundo, version: Version) -> Mundo:
    mercado = con_supuestos(mundo.mercado, version.supuestos, version.descartados)
    return caso.mundo((*mundo.versiones, version), mercado)


def _con_cota(mundo: Mundo, residual: tuple, vigentes: frozenset[str]) -> None:
    """Whether a world leaves the bound: it has a result, with the residual state of the observed
    one, and what it supposes does not leave the position open. Its residual state keeps then the
    instants of its own operation, which the others of its signature do not share (F5E2A-20)."""
    linea, last = mundo.linea, mundo.versiones[-1]
    where = f"{last.motivo}, {last.minuto:%H:%M}"
    if linea.suspenso is not None or linea.sin_cota:
        raise _SinCota(f"{where}: a version without a result")
    supuestos = frozenset(s for v in mundo.versiones for s in v.supuestos)
    if not linea.posicion.cerrada and _actua(linea, supuestos):
        raise _SinCota(f"{where}: a version acts and leaves the position open")
    if estado_residual(linea.posicion, vigentes) != residual:
        raise _SinCota(f"{where}: another residual state")


__all__ = [
    "Mundo",
    "Mundos",
    "Supuesto",
    "Version",
    "con_supuestos",
    "mundos",
    "peor_rama",
]
