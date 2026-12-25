"""What the engine books against a model of what the base refuses (``modelo_base``; S41), in replay
and by random steps; and, at each of these, the two lines, the corrections and what is resumed
(02 §7.2.12, points 5 to 10; S38, S39 and S40)."""

import random
from collections import Counter
from dataclasses import replace
from decimal import Decimal as D

import pytest

from kbot.sim import vivo as live
from kbot.sim.motor import simular
from kbot.sim.posicion import SalidaMercado
from kbot.sim.resultado import Series
from tests.unit.sim.azar import (
    CRUZADA,
    MIN,
    T0,
    TRABAJO,
    Q,
    S,
    casos,
    estados_de,
    libro,
    mundo,
    sin_los_vacios,
)
from tests.unit.sim.modelo_base import Base, actua
from tests.unit.sim.test_motor import book_


def _base(p, plan, m, tiempos, where):
    def mal(kind, *what):
        raise AssertionError(f"S41 | {where}: the base refuses it, {kind}: {what}")

    return Base(m, plan, tiempos, p.spot, mal)


@pytest.mark.parametrize("parte", range(2))
def test_the_base_takes_what_a_replay_books(parte):
    seen = Counter()
    for n in range(casos(60)):
        rng = random.Random(1000 * parte + n)
        p, plan, m, tiempos = mundo(rng, rng.random() < 0.25)
        hasta = T0 + rng.choice((62, 65, 70, 130, 200, 320)) * S
        s = simular(p, plan, m, tiempos, Q, hasta, 24)
        base = _base(p, plan, m, tiempos, 1000 * parte + n)
        open_, acts = s.asentados[0].posicion.abierto, actua(s, plan, tiempos.lam)
        for a in s.asentados[1:]:
            seen[base.asienta(a, open_, acts)] += 1
            open_ = a.posicion.abierto
    assert seen["componente"] and seen["suelto"] and seen["nada"], f"S41 | {seen}"


def _ordenes(step, label):
    """The order of an exit that left something open waits for the rest since then, or it was
    placed again later."""
    for line in (step.linea, step.libre):
        sold = {
            p.suceso.orden: p
            for a in line.asentados
            for p in a.partes
            if isinstance(p.suceso, SalidaMercado) and p.efecto
        }
        for order in line.posicion.ordenes:
            if order.id not in sold or line.posicion.cerrada:
                continue
            last = sold[order.id].suceso.instante
            waits = order.estado == "pendiente" and order.pendiente is not None
            assert order.desde >= last and (waits or order.desde > last), (
                f"S38 | {label}: {order}, which executed at {last}"
            )


def _pasos(rng, dudas, seen, where):
    p, plan, m, tiempos = mundo(rng, rng.random() < 0.25)
    m = replace(m, libros=(*m.libros, libro("CF", D(99), D(50), 330)))
    doubts = estados_de(rng, plan, m, p.direccion)[0] if dudas else {}
    m = sin_los_vacios(m, doubts)
    solved = {t: T0 + rng.choice((200, 260, 300, 400)) * S for t in doubts}
    caso = live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
    base, book = _base(p, plan, m, tiempos, where), p.book
    books = {b.libro.book_id for b in m.libros}
    state, open_, at, stride = None, 0, 1.3, rng.choice((20, 40, 60))
    while at < 340:
        at += rng.uniform(0.2, 2 * stride)
        hasta = T0 + round(at, 3) * S
        now = m.conocido(hasta)
        series = None
        if dudas:
            last = {T0 + k * MIN: CRUZADA for k in range(-1, 8)}
            last |= {t: e for t, e in doubts.items() if t + 2 * MIN <= hasta and hasta < solved[t]}
            series = Series(last, {})
        step = (
            live.iniciar(caso, now, hasta, series)
            if state is None
            else live.avanzar(state, caso, now, hasta, series)
        )
        state, found = step.vivo, step.mundos
        seen["pasos"] += 1
        seen["mundos conjuntos"] += len(found.mundos) > 1
        acts = actua(step.linea, plan, tiempos.lam)
        for a in step.asentados:
            if a.suceso != "entrada":
                seen[base.asienta(a, open_, acts)] += 1
            open_ = a.posicion.abierto
        for event in step.eventos:
            book = book_(book, event)
        label = f"{where} at {round(at, 3)}"
        if state.entrada and all(a.t_con <= hasta for a in step.linea.asentados):
            assert book.res.get(p.id, 0) == step.retenido, f"S39 | {label}: the ledger holds it"
        if not state.bloqueada and state.entrada:
            assert step.retenido <= found.rango[1], f"S39 | {label}: better than the worst end"
            if state.distinta:
                res = step.libre.posicion.res
                assert res == found.rango[1], f"S38 | {label}: the free line is not the worst"
        need = {*step.linea.libros, *(b for w in found.mundos for b in w.linea.libros)}
        assert need | state.corregidos <= step.libros <= books, f"S45 | {label}: the books"
        if step.revision is not None:
            seen[step.revision.desenlace] += 1
            if step.revision.desenlace == "corregida":
                assert set(step.libre.libros) <= state.corregidos, f"S45 | {label}: corrected"
        _ordenes(step, label)
        if rng.random() < 0.25:
            again = live.retomar(
                caso,
                now,
                hasta,
                state.entrada,
                state.fijado,
                state.correcciones,
                state.revision,
                state.base,
                state.corregidos,
                distinta=state.distinta,
                bloqueada=state.bloqueada,
            )
            assert again == state, f"S40 | {label}: resumed, it is not the same"
            seen["retomados"] += 1


@pytest.mark.parametrize("parte", range(4))
def test_the_base_takes_what_the_live_steps_book(parte):
    seen = Counter()
    for n in range(casos(20)):
        seed = 1000 * parte + n
        _pasos(random.Random(seed), parte % 2 == 1, seen, seed)
    assert seen["componente"] and seen["suelto"] and seen["retomados"], f"S41 | {seen}"
    assert seen["corregida"] + seen["confirmada"] + seen["conservada"], f"S39 | {seen}"
    assert (parte % 2 == 0) == (seen["mundos conjuntos"] == 0), f"S38 | {seen}"
