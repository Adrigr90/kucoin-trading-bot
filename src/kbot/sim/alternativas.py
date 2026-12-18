"""The alternatives of the minutes of the windows (02 §7.2.6, §7.2.7; F5E2A-17).

A minute of a window of the last can leave what the order did open: a ``discrepante`` minute
whose two versions differ in the extreme the window uses, or a ``sin_operaciones_probable``
one, where the order could have acted with an operation that was never received. Each is
simulated, not assumed:

* **a version that crosses the level of the order** in a discard window: an operation at that
  extreme (at the level itself, for a minute without operations), at any instant of the
  minute, received at it or up to ``L`` later and released as the channels release it: the
  first instant from its reception with ``W >= τ``, with the channels as recorded and with its
  own reception as a proof of life of the last (``_liberaciones``). One operation stands for
  all those with the same signature (``_firma``), and there is one for each signature that a
  valid operation reaches (``_representantes``, F5E2A-17);
* **a version that does not cross it** in a crossing window: the operations of that minute
  that cross it are not confirmed, and the replay goes without them;
* **with candles,** the candle of the minute with the extreme of the other version (a candle
  at the level, for a minute without operations).

An alternative whose versions change nothing is bounded with a degenerate range. Otherwise it
is bounded if the line and every version have a result and the same complete residual state
(§7.2.6), and no version whose operation acts itself leaves the position open (F5E2A-20):
its best and its worst are those of its versions, and the range of the result takes the best
of the line and of each alternative (``kbot.sim.resultado.rango``). Without a bound:
``falla`` and the account blocked (``kbot.sim.vivo``). If a version is worse than the line,
it is the one booked: the live mode moves the line to it with one correction.
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal

from kbot.sim.lote import Futuros
from kbot.sim.marca import Canal, CanalSucesos, admitida
from kbot.sim.marca import t_lib as _t_lib
from kbot.sim.motor import _VENTANA, Mercado, Plan, Simulacion, minutos_vela, simular
from kbot.sim.orden import Suceso, orden_directo
from kbot.sim.ordenes import (
    Disparo,
    Operacion,
    VelaLast,
    cruce_objetivo,
    disparo_stop,
    objetivo_atravesado,
    primer_intento,
    siguiente_intento,
    stop_atravesado,
)
from kbot.sim.posicion import Posicion, estado_residual
from kbot.sim.resultado import Series, rango, ventanas
from kbot.sim.tiempos import Tiempos
from kbot.sim.ventanas import Dimension, Minuto, MinutoLast, Serie, Uso, Ventana, minuto_last

MINUTE = timedelta(minutes=1)
_MEDIO_MINUTO = timedelta(seconds=30)
_US = timedelta(microseconds=1)
ZERO_TIME = timedelta(0)
# Beyond this many versions the alternative of a minute is not simulated: it is not bounded.
_MAX_VERSIONES = 64
# A price that crosses the target strictly, for a minute without operations: the fill of a
# target is at its own price, so any crossing price gives the same execution.
_PASO = Decimal("1E-18")
_SECUENCIA = -1  # an operation that was not received has no sequence of the channel

Supuesto = Operacion | VelaLast


@dataclass(frozen=True, slots=True)
class Alternativa:
    """The alternative of one minute of a window, judged against the line."""

    minuto: datetime
    motivo: str  # the order of the window: stop or objetivo
    acotada: bool
    mejor: Decimal | None = None  # with a bound: the best and the worst of its versions
    peor: Decimal | None = None
    # The worst version, if it is worse than the line: what the live mode books instead,
    # with what it adds to the market and what it takes away.
    linea: Simulacion | None = None
    supuestos: frozenset[Supuesto] = frozenset()
    descartados: frozenset[Supuesto] = frozenset()


def _floor(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _precio(value: str | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(value)


def con_supuestos(
    mercado: Mercado, supuestos: frozenset[Supuesto], descartados: frozenset[Supuesto]
) -> Mercado:
    """The market of a version: without what it does not confirm, with what it supposes."""
    if not supuestos and not descartados:
        return mercado
    ops = [o for o in mercado.operaciones if o not in descartados]
    ops += [s for s in supuestos if isinstance(s, Operacion)]
    velas = [v for v in mercado.velas if v not in descartados]
    velas += [s for s in supuestos if isinstance(s, VelaLast)]
    return replace(
        mercado,
        operaciones=tuple(sorted(ops, key=lambda o: (o.tau, o.secuencia))),
        velas=tuple(sorted(velas, key=lambda v: v.minuto)),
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
    decision ``+ q``, the attempt ``+ q + lambda`` and, for the target, the confirmation
    ``+ c``) with each instant it knows: exactly (its queue, which stop and which crossing,
    whether the line knew the position closed before the trigger), by the minutes of each one
    widened by ``delta`` (``orden_directo``) and within its window; and the book of an attempt
    changes only when a book arrives, a proof of life comes or expires, or the channel
    disconnects. The release is the reception itself, ``τ + L``, or an instant fixed in the
    class of ``τ`` (``_cortes_marca``); ``τ + L`` meets the cuts of the reception, as the
    operation of a pair takes its least ``τ``, received ``L`` later (``_representantes``).
    Between two consecutive instants of a set nothing of that changes."""
    lam, c, V, delta = tiempos.lam, tiempos.c, tiempos.V, tiempos.delta
    direccion = linea.posicion.direccion
    t_x0 = plan.t_d + lam
    t_con0 = t_x0 + c
    known: list[datetime] = [plan.t_d, t_x0, t_con0, t_con0 + lam, hasta]
    for o in mercado.operaciones:
        if _cruza(plan, direccion, o.precio):
            known += [o.tau, o.t_lib]
    previas = [o for o in mercado.operaciones if o.t_lib <= t_con0]
    if previas:
        known.append(max(previas, key=lambda o: (o.tau, o.secuencia)).tau)
    for v in mercado.velas:
        known += [v.minuto, v.minuto + _MEDIO_MINUTO, v.disponible_en, v.t_lib]
    for m in mercado.marks:
        known += [m.tau, m.t_lib]
    for f in mercado.funding:
        known += [f.t_k, f.t_lib if f.t_lib is not None else f.t_k]
    known += list(mercado.tks)
    known += [r.disponible_en for r in mercado.libros]
    for prueba in mercado.pruebas_libro:
        known += [prueba, prueba + V]
    for d in mercado.desconexiones:
        known += [d.instante, d.disponible_en]
    for a in linea.asentados:
        known += [a.t_eco, a.t_lib, a.t_con]
    known += [minute + k * MINUTE for k in range(-3, 5)]  # the minutes of orden_directo
    known += _consumos(plan, mercado, tiempos, hasta)
    lo, hi = _alcance(minute, tiempos, q)
    near = (ZERO_TIME, delta, -delta, _VENTANA, -_VENTANA)
    cerca = [e for e in known if lo <= e <= hi]
    desde_lib = (ZERO_TIME, q, q + lam, c)
    tau = {e + n for e in cerca for n in near}
    rec = {e - s + n for e in cerca for s in desde_lib for n in near}
    marca_tau, marca_rec = _cortes_marca(minute, mercado, tiempos)
    return tau | marca_tau, rec | marca_rec


def _tope(tau: datetime, canales: Sequence[Canal], tiempos: Tiempos, propia: bool):
    """The first instant with ``W >= τ`` (``kbot.sim.marca``), or None: each channel reaches
    τ at its own instant and W at the last of them. The last, an event channel, from
    ``τ + L`` once a proof of life ``p >= τ + L - V`` has come (with ``propia``, the reception
    of the version is one); a periodic channel, with the first value whose ``τ`` reaches it."""
    L, V = tiempos.L, tiempos.V
    out: list[datetime] = []
    for canal in canales:
        if isinstance(canal, CanalSucesos):
            if propia:
                out.append(tau + L)
                continue
            i = bisect.bisect_left(canal.pruebas, tau + L - V)
            if i == len(canal.pruebas):
                return None
            out.append(max(tau + L, canal.pruebas[i]))
        else:
            reach = [d for t, d in canal.valores if t >= tau]
            if not reach:
                return None
            out.append(min(reach))
    return max(out)


def _forma(tau: datetime, canales: Sequence[Canal], tiempos: Tiempos) -> tuple:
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
    for canal in canales:
        llegadas = canal.llegadas()
        candidatos |= {a - L for a in llegadas}
        if isinstance(canal, CanalSucesos):
            candidatos |= {a - L + V for a in llegadas}
        else:
            candidatos |= {t for t, _ in canal.valores}
            if not sucesos:
                rec |= set(llegadas)
    tau: set[datetime] = set()
    for x in sorted(x for x in candidatos if minute <= x < minute + MINUTE):
        here = _forma(x, canales, tiempos)
        if here != _forma(x - _US, canales, tiempos) or here != _forma(x + _US, canales, tiempos):
            tau.add(x)
    return tau, rec


def _con_prueba(canales: Sequence[Canal], recibida: datetime) -> tuple[Canal, ...]:
    """The channels with the reception of the version as a proof of life of the last."""
    return tuple(
        replace(canal, pruebas=tuple(sorted({*canal.pruebas, recibida})))
        if isinstance(canal, CanalSucesos)
        else canal
        for canal in canales
    )


def _liberaciones(
    tau: datetime, recibida: datetime, mercado: Mercado, tiempos: Tiempos
) -> tuple[datetime, ...]:
    """The releases of a version received at ``recibida`` (F5E2A-17): without channels (a
    market of the tests), the reception itself; with them, the first instant from it with
    ``W >= τ`` (``kbot.sim.marca.t_lib``), with the channels as recorded and with its own
    reception as a proof of life of the last, both. One the channels never reach is not
    released."""
    canales = mercado.canales
    if not canales:
        return (recibida,)
    L, V = tiempos.L, tiempos.V
    out = {
        _t_lib(tau, recibida, canales, L, V),
        _t_lib(tau, recibida, _con_prueba(canales, recibida), L, V),
    }
    return tuple(sorted(r for r in out if r is not None))


def _alcance(minute: datetime, tiempos: Tiempos, q: timedelta) -> tuple[datetime, datetime]:
    """Beyond these instants nothing compares differently with the operation of the minute:
    what it schedules is within ``L + q + lambda + c`` of the minute, and the engine compares
    within its window, ``delta`` and a minute (``orden_directo``)."""
    margen = _VENTANA + tiempos.delta + MINUTE + tiempos.L + q + tiempos.lam + tiempos.c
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
    for desde, _ in _niveles(plan, hasta):
        out.append(desde)
        if plan.frescura is not None:
            out.append(desde - plan.frescura)
        previas = [o for o in mercado.operaciones if o.t_lib <= desde]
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
    # Where a next attempt can start (a book arrives or a proof of life comes), and the next
    # attempt from each place among them: it depends only on that (``siguiente_intento``).
    inicios: tuple[datetime, ...] = ()
    proximos: dict[tuple[int, frozenset[str]], object] = field(default_factory=dict)


def _contexto(
    minute: datetime,
    linea: Simulacion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
) -> _Contexto:
    """The events of the line and of the market near the minute: the crossing operations,
    the candles, the marks, the funding and what the line booked; and in the queue also the
    memories of the position, the releases of the crossing operations and ``hasta``."""
    lam, c = tiempos.lam, tiempos.c
    direccion = linea.posicion.direccion
    t_x0 = plan.t_d + lam
    sucesos = {a.t_eco for a in linea.asentados}
    cola = {plan.t_d, t_x0, t_x0 + c, t_x0 + c + lam, hasta}
    for o in mercado.operaciones:
        if _cruza(plan, direccion, o.precio):
            sucesos.add(o.tau)
            cola.add(o.t_lib)
    sucesos |= {v.minuto + _MEDIO_MINUTO for v in mercado.velas}
    sucesos |= {m.tau for m in mercado.marks}
    sucesos |= {f.t_k for f in mercado.funding} | set(mercado.tks)
    lo, hi = _alcance(minute, tiempos, q)
    if mercado.canales:
        # The channels can release the version at any instant up to ``hasta``.
        hi = max(hi, hasta + (hi - minute - MINUTE))
    cola |= set(_consumos(plan, mercado, tiempos, hasta))
    sucesos = {e for e in sucesos if lo <= e <= hi}
    cola = {e for e in cola if lo <= e <= hi} | sucesos | {hasta}
    inicios = {r.disponible_en for r in mercado.libros} | set(mercado.pruebas_libro)
    return _Contexto(
        linea,
        plan,
        mercado,
        tiempos,
        q,
        hasta,
        tuple(sorted(cola)),
        tuple(sorted(sucesos)),
        tuple(sorted(inicios)),
    )


def _siguiente(ctx: _Contexto, desde: datetime, used: frozenset[str]):
    """``siguiente_intento`` from ``desde``: the same for every ``desde`` with the same starts
    after it."""
    key = (bisect.bisect_right(ctx.inicios, desde), used)
    if key not in ctx.proximos:
        m, tiempos = ctx.mercado, ctx.tiempos
        ctx.proximos[key] = siguiente_intento(
            m.libros, m.desconexiones, m.pruebas_libro, desde, used, tiempos.V, tiempos.lam
        )
    return ctx.proximos[key]


def _signo(d: timedelta) -> int:
    return (d > ZERO_TIME) - (d < ZERO_TIME)


def _en_cola(ctx: _Contexto, x: datetime) -> tuple[int, ...]:
    return tuple(_signo(x - e) for e in ctx.cola)


def _como_suceso(ctx: _Contexto, x: datetime) -> tuple[object, ...]:
    """How the engine orders an event at ``x`` with each event: in its queue, by
    ``orden_directo`` and within its window."""
    delta = ctx.tiempos.delta
    return (
        _en_cola(ctx, x),
        tuple(
            (orden_directo(Suceso("x", x), Suceso("e", e), delta), _signo(abs(x - e) - _VENTANA))
            for e in ctx.sucesos
        ),
    )


def _firma(ctx: _Contexto, op: Operacion) -> tuple:
    """Everything the line does with ``op`` depends on (F5E2A-17): which stop it triggers
    and when (``disparo_stop``), which crossing of the target it is (``cruce_objetivo``),
    the books of the first attempt and of the next one, how the engine orders the events it
    schedules from it with the rest, and, for the target, its release and its confirmation
    against them (the stop triggers only if the line did not know the position closed by
    then). Two operations with the same signature give the same result, the same range and
    the same bound, and the same residual state while the position closes or the operation
    does not act itself. The instants of an operation that triggers the stop or executes the
    target (the memory of the trigger, the orders since its attempt) are not in its
    signature: while the position stays open they stay in its residual state, and they
    differ from one operation to another (F5E2A-20). Such a version has no bound
    (``_juzgar``), so one operation stands for all."""
    plan, m, tiempos, q, hasta = ctx.plan, ctx.mercado, ctx.tiempos, ctx.q, ctx.hasta
    lam, c, V = tiempos.lam, tiempos.c, tiempos.V
    direccion = ctx.linea.posicion.direccion
    ops = [o for o in (*m.operaciones, op) if o.t_lib <= hasta]
    t_con0 = plan.t_d + lam + c
    firma: list[object] = []
    d = (
        disparo_stop(ops, t_con0, direccion, plan.stop, _niveles(plan, hasta), plan.frescura)
        if plan.stop is not None
        else None
    )
    if d is not None and d.operacion is op:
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
    else:
        firma.append((d.operacion, d.instante) if d is not None else None)
    t_act = t_con0 + lam
    cruce = (
        cruce_objetivo(ops, t_act, direccion, plan.objetivo) if plan.objetivo is not None else None
    )
    if cruce is op:
        firma += [
            "ejecuta",
            _como_suceso(ctx, op.tau),
            _en_cola(ctx, op.t_lib),  # the release of the target
            _en_cola(ctx, op.t_lib + c),  # its confirmation: the closing known (_disparada)
        ]
    else:
        firma.append(cruce)
    return tuple(firma)


def _representantes(
    minute: datetime,
    price: Decimal,
    linea: Simulacion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
) -> list[Operacion] | None:
    """The operations that stand for every operation of the alternative: at an instant of
    the minute, received at it or up to ``L`` later, released as the channels release it
    (``_liberaciones``) and known by ``hasta`` (F5E2A-17). The instant and the reception are
    cut at every instant of ``_umbrales``: in each pair of classes that a valid operation
    reaches, the signature (``_firma``) of each of its releases is the same. The operation of
    a pair is received as late as the pair allows, so that its own proof of life covers
    ``τ + L`` whenever one of the pair does (``τ + L - V`` or later; that release depends
    then only on ``τ``). One operation stands for each signature. None if there are more than
    ``_MAX_VERSIONES``: the alternative is then not bounded."""
    cortes_tau, cortes_rec = _umbrales(minute, linea, plan, mercado, tiempos, q, hasta)
    last = min(minute + MINUTE - _US, hasta)
    if last < minute:
        return []
    L = tiempos.L
    taus = _clases(minute, last, cortes_tau)
    recs = _clases(minute, min(last + L, hasta), cortes_rec)
    ctx = _contexto(minute, linea, plan, mercado, tiempos, q, hasta)
    seen: dict[tuple, Operacion] = {}
    for t_lo, t_hi in taus:
        for d_lo, d_hi in recs:
            # The least tau in [t_lo, t_hi] received in [d_lo, d_hi] at most L later, and its
            # latest reception there.
            tau = max(t_lo, d_lo - L)
            if tau > min(t_hi, d_hi):
                continue
            recibida = min(d_hi, tau + L)
            for r in _liberaciones(tau, recibida, mercado, tiempos):
                if r > hasta:
                    continue  # not known yet: the line itself
                op = Operacion(tau, price, _SECUENCIA, recibida, r)
                seen.setdefault(_firma(ctx, op), op)
                if len(seen) > _MAX_VERSIONES:
                    return None
    return list(seen.values())


def _versiones(
    ventana: Ventana,
    minute: datetime,
    estado: MinutoLast,
    niveles: tuple[Decimal, ...],
    direccion: int,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    linea: Simulacion,
    plan: Plan,
    hasta: datetime,
) -> list[tuple[frozenset[Supuesto], frozenset[Supuesto]]] | None:
    """What each version of the minute adds to the market and takes away; None if there are
    too many to simulate (``_representantes``). ``niveles``: the level of the order, or for a
    stop with levels (02 §7.4.6), every level in force from the minute on (F5E4A-03)."""
    atraviesa: Callable[[int, Decimal, Decimal], bool] = (
        stop_atravesado if ventana.motivo == "stop" else objetivo_atravesado
    )

    def cruza(d: int, _: object, v: Decimal) -> bool:
        return any(atraviesa(d, n, v) for n in niveles)

    nivel = niveles[0]
    maximo = ventana.dimension is Dimension.MAXIMO
    pair = estado.maximos if maximo else estado.minimos
    if estado.estado == "discrepante" and pair is not None:
        values = [_precio(v) for v in pair]
    elif ventana.motivo == "stop":
        values = list(niveles)  # it acted at a level, with an operation not received
    else:
        values = [nivel + _PASO if direccion == 1 else nivel - _PASO]
    end = minute + MINUTE
    de_vela = minutos_vela(mercado, hasta, tiempos.L)
    if de_vela is None or minute in de_vela:  # one source per minute (02 §7.3.6)
        vela = next(
            (
                v
                for v in mercado.velas
                if v.minuto == minute and (de_vela is None or admitida(v.minuto, v.disponible_en))
            ),
            None,
        )
        out = []
        for value in values:
            alto = vela.alto if vela is not None else value
            bajo = vela.bajo if vela is not None else value
            alto, bajo = (value, bajo) if maximo else (alto, value)
            # Without its candle, the version is released at the end of the minute, and in a
            # gap not before the gap is known (02 §7.3.6).
            late = end if de_vela is None else max(end, de_vela[minute])
            released = (vela.disponible_en, vela.t_lib) if vela is not None else (end, late)
            nueva = VelaLast(minute, alto, bajo, *released)
            if nueva != vela:
                out.append((frozenset({nueva}), frozenset({vela}) if vela else frozenset()))
        return out
    if ventana.uso is Uso.CRUCE:
        if all(cruza(direccion, nivel, v) for v in values):
            return []  # every version crosses it: nothing changes
        quitar = frozenset(
            o
            for o in mercado.operaciones
            if _floor(o.tau) == minute and cruza(direccion, nivel, o.precio)
        )
        return [(frozenset(), quitar)] if quitar else []
    crossing = [v for v in values if cruza(direccion, nivel, v)]
    if not crossing:
        return []  # no version crosses it: nothing changes
    # One price for a discrepant minute, its other version; without operations, each level.
    out: list[tuple[frozenset[Supuesto], frozenset[Supuesto]]] = []
    for price in crossing if estado.estado != "discrepante" else crossing[:1]:
        ops = _representantes(minute, price, linea, plan, mercado, tiempos, q, hasta)
        if ops is None:
            return None
        out += [(frozenset({op}), frozenset()) for op in ops]
    return out


def _vigentes(mercado: Mercado, at: datetime) -> frozenset[str]:
    known = [r for r in mercado.libros if r.disponible_en <= at]
    return frozenset({known[-1].libro.book_id}) if known else frozenset()


def alternativas(
    linea: Simulacion,
    posicion: Posicion,
    plan: Plan,
    mercado: Mercado,
    tiempos: Tiempos,
    q: timedelta,
    hasta: datetime,
    b_ramas: int,
    series: Series,
    eleccion: tuple[tuple[str, int], ...] = (),
) -> tuple[Alternativa, ...]:
    """The alternative of each minute of the windows of the line that has one (a minute
    still without its state has none yet). ``posicion`` is the position before its entry,
    and ``mercado`` the one of the line."""
    if linea.entrada is None or linea.entrada.cancelled:
        return ()
    futuros = isinstance(posicion.instrumento, Futuros)
    tabla = ventanas(linea, plan, tiempos.lam, futuros, hasta, mercado)
    vigentes = _vigentes(mercado, hasta)
    out: list[Alternativa] = []
    seen: set[tuple[datetime, str, Uso]] = set()
    for ventana in tabla:
        nivel = plan.stop if ventana.motivo == "stop" else plan.objetivo
        if ventana.serie is not Serie.LAST or ventana.dimension is None or nivel is None:
            continue
        for minute in ventana.minutos():
            # The levels of the stop in force from the minute on; for the crossing of the stop,
            # the level it crossed (F5E4A-03).
            if ventana.motivo != "stop":
                niveles: tuple[Decimal, ...] = (nivel,)
            elif ventana.uso is Uso.CRUCE and linea.disparo is not None:
                # The level that triggered it, not the one in force then (F5E4A-03).
                crossed = linea.disparo.nivel
                niveles = (crossed,) if crossed is not None else (nivel,)
            else:
                niveles = _niveles_desde(plan, minute, hasta)
            estado = series.last.get(minute)
            if estado is None or minuto_last(estado, ventana.dimension) is not Minuto.ALTERNATIVA:
                continue
            if (minute, ventana.motivo, ventana.uso) in seen:
                continue
            seen.add((minute, ventana.motivo, ventana.uso))
            versiones = _versiones(
                ventana,
                minute,
                estado,
                niveles,
                linea.posicion.direccion,
                mercado,
                tiempos,
                q,
                linea,
                plan,
                hasta,
            )
            out.append(
                _juzgar(
                    minute,
                    ventana.motivo,
                    linea,
                    versiones,
                    vigentes,
                    lambda m: simular(posicion, plan, m, tiempos, q, hasta, b_ramas, eleccion),
                    mercado,
                )
            )
    return tuple(out)


def _actua(sim: Simulacion, supuestos: frozenset[Supuesto]) -> bool:
    """Whether an operation of the version acts itself in its line: it triggers the stop, or
    it is the crossing of the target that executes."""
    ops = {s for s in supuestos if isinstance(s, Operacion)}
    if not ops:
        return False
    if isinstance(sim.disparo, Disparo) and sim.disparo.operacion in ops:
        return True
    ids = {f"objetivo:op:{o.secuencia}" for o in ops}
    return any(ids & set(a.suceso.split("+")) for a in sim.asentados)


def _juzgar(
    minute: datetime,
    motivo: str,
    linea: Simulacion,
    versiones: Sequence[tuple[frozenset[Supuesto], frozenset[Supuesto]]] | None,
    vigentes: frozenset[str],
    replay: Callable[[Mercado], Simulacion],
    mercado: Mercado,
) -> Alternativa:
    if versiones is None:
        return Alternativa(minute, motivo, False)  # too many versions to simulate
    if not versiones:
        return Alternativa(minute, motivo, True)  # a degenerate range: nothing changes
    if linea.suspenso is not None or linea.sin_cota:
        return Alternativa(minute, motivo, False)
    base = estado_residual(linea.posicion, vigentes)
    lines = []
    for supuestos, descartados in versiones:
        alt = replay(con_supuestos(mercado, supuestos, descartados))
        if alt.suspenso is not None or alt.sin_cota:
            return Alternativa(minute, motivo, False)  # a version without a result
        if not alt.posicion.cerrada and _actua(alt, supuestos):
            # Its residual state keeps the instants of its own operation, which the other
            # operations of its signature do not share (F5E2A-20).
            return Alternativa(minute, motivo, False)
        if estado_residual(alt.posicion, vigentes) != base:
            return Alternativa(minute, motivo, False)
        lines.append((alt, supuestos, descartados))
    # Its best counts the components and the precautionary exit of each version (``rango``);
    # its worst, the result booked by each.
    mejor = max(rango(alt)[0] for alt, _, _ in lines)
    peor = min(alt.posicion.res for alt, _, _ in lines)
    worst, supuestos, descartados = min(lines, key=lambda x: x[0].posicion.res)
    if worst.posicion.res < linea.posicion.res:
        return Alternativa(minute, motivo, True, mejor, peor, worst, supuestos, descartados)
    return Alternativa(minute, motivo, True, mejor, peor)


__all__ = ["Alternativa", "Supuesto", "alternativas", "con_supuestos"]
