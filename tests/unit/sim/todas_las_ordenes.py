"""Every order of ALL the events of a position, without the components of the engine: no reach of
the marks, no thinning, no classes and no groups. The order of two events is written again from
the text (02 §7.2.6 and §7.2.12, point 1), and every set of events closed for it is walked, with
every state it can leave. There are few, because most marks do nothing in most of them."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal as D

from kbot.sim.motor import Mercado, Plan, simular
from kbot.sim.ordenes import Operacion, disparo_stop, primer_intento, siguiente_intento
from kbot.sim.posicion import (
    Cancelacion,
    FundingTk,
    Limitada,
    MarkLiquidacion,
    Posicion,
    SalidaMercado,
    SucesoEconomico,
    aplicar_suceso,
    estado_residual,
    liquida,
)
from kbot.sim.tiempos import Tiempos
from tests.unit.sim.azar import Q, floor


@dataclass(frozen=True)
class Hecho:
    """An event: its channel, when the system knew it had happened, and when it was decided."""

    suceso: SucesoEconomico
    canal: str
    visto: datetime | None = None
    decidido: datetime | None = None


def resto(p: Posicion, vigentes: frozenset[str]) -> tuple:
    """The residual state without the memory of the orders."""
    return estado_residual(replace(p, ordenes=(), stop_disparado=None), vigentes)


def entrada(p: Posicion, plan: Plan, m: Mercado, tiempos: Tiempos) -> Posicion:
    return simular(p, plan, m, tiempos, Q, plan.t_d + tiempos.lam, 24).posicion


def hechos(
    p: Posicion,
    plan: Plan,
    m: Mercado,
    tiempos: Tiempos,
    hasta: datetime,
    vela: datetime | None = None,
    testigos: Sequence[Operacion] = (),
) -> list[Hecho] | None:
    """The events by ``hasta``; None if a T_k still waits for its rate or its mark. ``vela``: when
    a candle sets off the stop. ``testigos``: operations that only say that what is before them
    has happened."""
    t_x0 = plan.t_d + tiempos.lam
    t_con0, d = t_x0 + tiempos.c, p.direccion
    out: list[Hecho] = []
    marks = sorted((x for x in m.marks if x.t_lib <= hasta and x.tau >= t_x0), key=lambda x: x.tau)
    ops = [o for o in m.operaciones if o.t_lib <= hasta]
    if not p.spot:
        for k, x in enumerate(marks):
            liq = MarkLiquidacion(f"mark:{k}", x.tau, x.valor, plan.r_mod)
            out.append(Hecho(liq, "mark", min(y.t_lib for y in marks[k:])))
        valor = {x.tau: x.valor for x in marks}
        tasa = {f.t_k: f.tasa for f in m.funding if (f.t_lib or f.t_k) <= hasta}
        for t in sorted({*m.tks, *(f.t_k for f in m.funding)}):
            if not t_x0 < t <= hasta:
                continue
            if t not in valor or t not in tasa:
                return None
            visto = min(y.t_lib for y in marks if y.tau >= t)
            out.append(Hecho(FundingTk(f"funding:{t}", t, tasa[t], valor[t]), "funding", visto))
    t_act = t_con0 + tiempos.lam
    cruce = next((o for o in ops if o.tau >= t_act and d * (o.precio - plan.objetivo) > 0), None)
    if cruce is not None:
        own = cruce.tau, cruce.secuencia
        visto = min(x.t_lib for x in (*ops, *testigos) if (x.tau, x.secuencia) >= own)
        name = f"op:{cruce.secuencia}"
        vende = Limitada(
            "objetivo", cruce.tau, plan.objetivo_id, plan.objetivo, name, plan.comision
        )
        out.append(Hecho(vende, "last", visto))
    return out + _salida(plan, m, tiempos, hasta, disparo_stop(ops, t_con0, d, plan.stop, ()), vela)


def _salida(plan, m, tiempos, hasta, disparo, vela) -> list[Hecho]:
    """What the first exit does: the cancellation of the target and each of its attempts."""
    lam = tiempos.lam
    known = [x for x in (disparo.instante if disparo is not None else None, vela) if x is not None]
    known = [x for x in known if x <= hasta]
    first = min((s for s in plan.salidas if s.t_d <= hasta), key=lambda s: s.t_d, default=None)
    if known and (first is None or min(known) <= first.t_d):
        orden, t_d = plan.stop_id, min(known) + Q
    elif first is not None:
        orden, t_d = first.id, first.t_d
    else:
        return []
    t_x = t_d + lam
    if t_x > hasta:
        return []
    out = [Hecho(Cancelacion("cancelacion", t_x, plan.objetivo_id), "cancelacion", None, t_d)]
    libros = m.libros, m.desconexiones, m.pruebas_libro
    used: frozenset[str] = frozenset()
    found = primer_intento(*libros, t_x, tiempos.V)
    at: datetime | None = t_x
    if found is None:
        found = siguiente_intento(*libros, t_x, used, tiempos.V, lam)
        at = found.t_x if found is not None else None
    n = 0
    while found is not None and at is not None and at <= hasta:
        n += 1
        sale = SalidaMercado(f"salida:{n}", at, orden, found.libro, plan.comision, intento=n)
        out.append(Hecho(sale, "salida", None, at - lam))
        used |= {found.libro.book_id}
        found = siguiente_intento(*libros, at, used, tiempos.V, lam)
        at = found.t_x if found is not None else None
    return out


def _antes(evs: Sequence[Hecho], delta: timedelta) -> list[int]:
    """For each event, the set (a mask) of those known to come before it."""
    before = [0] * len(evs)
    for i, a in enumerate(evs):
        at = a.suceso.instante
        for j, b in enumerate(evs):
            prev = b.suceso.instante
            if i != j and (
                (a.canal == b.canal and (prev, j) < (at, i))
                or floor(prev + delta) < floor(at - delta)
                or (a.decidido is not None and b.visto is not None and b.visto <= a.decidido)
                or (a.canal == "salida" and b.canal == "cancelacion" and prev < at)
            ):
                before[i] |= 1 << j
    return before


def finales(
    p: Posicion, evs: Sequence[Hecho], delta: timedelta, todos: frozenset[str], tope: int
) -> tuple[list[Posicion] | None, list[Posicion], set[str]]:
    """Where every order ends (None past ``tope`` states), every state on the way, and the books
    that some order sells on."""
    before, vendidos = _antes(evs, delta), set()
    layer = {0: {(p.res, estado_residual(p, todos)): p}}
    reached, states = [p], 0
    for _ in evs:
        nxt: dict[int, dict] = {}
        for mask, found in layer.items():
            for i, e in enumerate(evs):
                if mask >> i & 1 or before[i] & ~mask:
                    continue
                target = nxt.setdefault(mask | 1 << i, {})
                for key, pos in found.items():
                    states += 1
                    if states > tope:
                        return None, reached, vendidos
                    moved = aplicar_suceso(pos, e.suceso).posicion
                    if moved is not pos:
                        if isinstance(e.suceso, SalidaMercado) and moved.abierto != pos.abierto:
                            vendidos.add(e.suceso.libro.book_id)
                        key = moved.res, estado_residual(moved, todos)
                        if key not in target:
                            reached.append(moved)
                    target.setdefault(key, moved)
        layer = nxt
    return list(layer.get((1 << len(evs)) - 1, {}).values()), reached, vendidos


def borde(pos: Posicion, r_mod: D) -> D | None:
    """The mark at which this state starts to be liquidated, to 1e-15."""
    inside, outside = D("0.000001"), D(1000)
    if pos.direccion == -1:
        inside, outside = outside, inside
    if not liquida(pos, inside, r_mod) or liquida(pos, outside, r_mod):
        return None
    for _ in range(62):
        mid = ((inside + outside) / 2).quantize(D("1E-15"))
        if liquida(pos, mid, r_mod):
            inside = mid
        else:
            outside = mid
    return inside
