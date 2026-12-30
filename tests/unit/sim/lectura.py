"""The reduced reading of the market (02 §7.2.12, point 13): what an engine that reads the base has
to bring for a position. What is left out changes nothing (S42)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime

from kbot.sim.motor import Mercado, Plan, fuentes, simular
from kbot.sim.ordenes import (
    Operacion,
    disparo_stop,
    disparo_stop_velas,
    objetivo_atravesado,
    stop_atravesado,
)
from kbot.sim.posicion import FundingTk, Posicion, alcance
from kbot.sim.tiempos import Tiempos
from tests.unit.sim.azar import MIN, Q

PIEZAS = ("testigos", "ultima", "marks", "invalidos", "pruebas", "libro_anterior")
DUDOSOS = "dudosos"  # one more piece: only the joint worlds notice it


def _orden(o: Operacion) -> tuple[datetime, int]:
    return o.tau, o.secuencia


def reducir(
    m: Mercado,
    p: Posicion,
    plan: Plan,
    tiempos: Tiempos,
    hasta: datetime,
    dudas: Iterable[datetime] = (),
    sin: str = "",
) -> Mercado:
    """The reading at ``hasta``, with the doubtful minutes ``dudas``. ``sin``: the piece of
    ``PIEZAS`` left out on purpose: each has to be noticed."""
    m, dudas = m.conocido(hasta), tuple(dudas)
    t_x0 = plan.t_d + tiempos.lam
    t_con0 = t_x0 + tiempos.c
    entrada = simular(p, plan, m, tiempos, Q, max(t_con0, t_x0), 24)
    ops = _operaciones(m, plan, p.direccion, t_con0, tiempos, hasta, dudas, sin)
    niveles = tuple((n.desde, n.nivel) for n in plan.stops if n.desde <= hasta)
    primero = disparo_stop(ops, t_con0, p.direccion, plan.stop, niveles, plan.frescura)
    vela = disparo_stop_velas(m.velas, t_con0, p.direccion, plan.stop, niveles)
    desde = [x.instante for x in (primero, vela) if x is not None]
    desde += [s.t_d for s in plan.salidas] + list(dudas)
    desde += [t_con0] if entrada.disparo is not None else []
    libros, pruebas = _libros(m, t_x0, min(desde, default=hasta), sin)
    return replace(
        m,
        operaciones=tuple(ops),
        marks=_marks(m, plan, entrada.posicion, t_x0, hasta, sin),
        libros=libros,
        pruebas_libro=pruebas,
    )


def _operaciones(m, plan, d, t_con0: datetime, tiempos, hasta, dudas, sin: str) -> list[Operacion]:
    """Those that cross a level of an order; for each, and for each candle that crosses the
    target, its witness: the first released of those not before it, up to one with a single
    version (F5E5B-10); those of each doubtful minute
    and the first released after it, the witness of what a world supposes there; and the last one
    received at each look of the stop."""
    levels = [plan.stop, *(n.nivel for n in plan.stops if n.desde <= hasta)]

    def objetivo(price) -> bool:
        return objetivo_atravesado(d, plan.objetivo, price)

    ops = m.operaciones
    keep = {
        o for o in ops if objetivo(o.precio) or any(stop_atravesado(d, s, o.precio) for s in levels)
    }

    two = {v.secuencia for v in m.variantes}

    def testigo(after: list[Operacion], own: Operacion | None = None) -> set[Operacion]:
        """The first released and, while they came with two versions, the next ones, up to the
        crossing itself, ``own``: if it came with two, there is no bound."""
        out = set()
        for o in sorted(after, key=lambda x: (x.t_lib, *_orden(x))):
            out.add(o)
            if o.secuencia not in two or o == own:
                break
        return out

    if sin != "testigos":
        for o in list(keep):
            keep |= testigo([x for x in ops if _orden(x) >= _orden(o)], o)
        for v in m.velas:
            extreme = v.alto if d == 1 else v.bajo
            if objetivo(extreme) and (v.apertura is None or v.apertura != extreme):
                keep |= testigo([x for x in ops if x.tau >= v.minuto + MIN])
    if sin != DUDOSOS:
        for t in dudas:
            keep |= {x for x in ops if t <= x.tau < t + MIN}
            keep |= testigo([x for x in ops if x.tau >= t + MIN])
    if sin != "ultima":
        propias = fuentes(m, hasta, tiempos.L)[0]
        for t in (t_con0, *(n.desde for n in plan.stops if n.desde <= hasta)):
            for some in (ops, propias):  # one of a minute left to a candle is not looked at
                known = [o for o in some if o.t_lib <= t]
                keep |= {max(known, key=_orden)} if known else set()
    return sorted(keep, key=_orden)


def _marks(m, plan, entrada: Posicion, t_x0: datetime, hasta: datetime, sin: str) -> tuple:
    """Those that can liquidate with any of the fundings, those of each T_k, and the witness of
    each of them."""
    if entrada.spot:
        return ()
    marks = [x for x in m.marks if x.tau >= t_x0]
    tks = sorted(t for t in {*m.tks, *(f.t_k for f in m.funding)} if t_x0 < t <= hasta)
    tasas = {f.t_k: f.tasa for f in m.funding}
    values = {x.tau: x.valor for x in marks}
    cobros = [FundingTk("", t, tasas.get(t), values.get(t)) for t in tks]
    reach = alcance(entrada, plan.r_mod, cobros)
    if reach is None:
        return ()
    top, d = reach.tope(), entrada.direccion
    kept = {
        x.tau: x
        for x in marks
        if x.tau in tks or top is None or (x.valor <= top if d == 1 else x.valor >= top)
    }
    if sin != "marks":
        for t in {*kept, *tks}:
            after = [x for x in marks if x.tau >= t]
            if after:
                first = min(after, key=lambda x: (x.t_lib, x.tau))
                kept[first.tau] = first
    return tuple(kept[t] for t in sorted(kept))


def _libros(m, t_x0: datetime, desde: datetime, sin: str) -> tuple[tuple, tuple]:
    """The book of the entry, the last one before anything can go out, all of them from then on,
    valid or not, and the proofs of life in the same way."""
    books = [b for b in m.libros if sin != "invalidos" or b.comprobado]

    def ultimo(xs, when, t: datetime):
        return [x for x in xs if when(x) <= t][-1:]

    def recibido(b) -> datetime:
        return b.disponible_en

    keep = [*ultimo(books, recibido, t_x0), *books[-1:]]
    keep += [b for b in books if b.disponible_en > desde]
    if sin != "libro_anterior":
        keep += ultimo(books, recibido, desde)
    ids = {b.libro.book_id for b in keep}

    def suya(t: datetime) -> datetime:
        return t

    proofs = m.pruebas_libro
    held = {*ultimo(proofs, suya, t_x0)}
    if sin != "pruebas":
        held |= {*ultimo(proofs, suya, desde), *(t for t in proofs if t > desde)}
    return tuple(b for b in books if b.libro.book_id in ids), tuple(sorted(held))


__all__ = ["DUDOSOS", "PIEZAS", "reducir"]
