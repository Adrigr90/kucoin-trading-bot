"""The reduced reading of 02 §7.2.12, point 13 (``lectura.reducir``) gives, to the byte, what the
whole market does: the replay, the joint worlds, each live step and what is resumed; with any more
data it is the same, and without any of its pieces it is noticed (S42)."""

import random
from collections import Counter
from dataclasses import replace

import pytest

from kbot.sim import vivo as live
from kbot.sim.alternativas import mundos
from kbot.sim.motor import simular
from kbot.sim.resultado import Series
from tests.unit.sim.azar import (
    MIN,
    T0,
    TRABAJO,
    Q,
    S,
    casos,
    con_salida,
    con_todo,
    estados_de,
    heredan,
)
from tests.unit.sim.lectura import DUDOSOS, PIEZAS, reducir


def _igual(a, b, what):
    assert repr(a) == repr(b), f"S42 | {what}: the reduced reading gives something else"


def _con_mas(rng, m, red):
    """The reduced reading with half of the rest."""

    def mas(todo, suyo, key):
        return tuple(sorted({*suyo, *(x for x in todo if rng.random() < 0.5)}, key=key))

    ids = {b.libro.book_id for b in red.libros}
    return replace(
        red,
        operaciones=mas(m.operaciones, red.operaciones, lambda o: (o.tau, o.secuencia)),
        marks=mas(m.marks, red.marks, lambda x: x.tau),
        libros=tuple(b for b in m.libros if b.libro.book_id in ids or rng.random() < 0.5),
        pruebas_libro=mas(m.pruebas_libro, red.pruebas_libro, None),
    )


def _mundo(rng, dudas=0.6):
    p, plan, m, tiempos = con_todo(rng, rng.random() < 0.2)
    doubts = estados_de(rng, plan, m, p.direccion)[0] if rng.random() < dudas else {}
    own = random.Random(repr(m.velas))  # apart, so that the rest of the world is the same
    return p, plan, heredan(own, m) if own.random() < 0.5 else m, tiempos, doubts


@pytest.mark.parametrize("parte", range(3))
def test_the_replay_and_its_worlds_are_the_same_with_the_reduced_reading(parte):
    seen = Counter()
    for n in range(casos(14)):
        seed = 1000 * parte + n
        rng = random.Random(seed)
        p, plan, m, tiempos, doubts = _mundo(rng, min(parte, 1))
        hasta = T0 + round(rng.uniform(150 if parte else 3, 340), 2) * S
        if doubts:
            plan = con_salida(plan, hasta - 30 * S)
        known = {t: s for t, s in doubts.items() if t + 2 * MIN <= hasta}
        now = m.conocido(hasta)
        red = reducir(m, p, plan, tiempos, hasta, known)
        seen["fuera"] += len(now.operaciones) - len(red.operaciones)
        if rng.random() < 0.3:
            red = _con_mas(rng, now, red)
        args = tiempos, Q, hasta, 24
        _igual(simular(p, plan, m, *args), simular(p, plan, red, *args), f"{seed}, the replay")
        if known:
            series = Series(known, {})
            whole = mundos(p, plan, m, *args, series, b_trabajo=TRABAJO)
            _igual(
                whole, mundos(p, plan, red, *args, series, b_trabajo=TRABAJO), f"{seed}, the worlds"
            )
            seen["mundos"] += len(whole.mundos) > 1
    assert seen["fuera"] > 20 and (seen["mundos"] or not parte), f"S42 | {seen}"


def test_what_a_world_supposes_in_a_doubtful_minute_has_its_witness():
    """The minute from 60 to 120 s is doubtful, and its candle came late. The world where it
    crossed knows it by the first operation after the minute, that crosses nothing itself."""
    rng = random.Random(53001)
    p, plan, m, tiempos, doubts = _mundo(rng, 1)
    hasta = T0 + round(rng.uniform(150, 340), 2) * S
    plan = con_salida(plan, hasta - 30 * S)
    known = {t: s for t, s in doubts.items() if t + 2 * MIN <= hasta}
    assert list(known) == [T0 + MIN], "S42 | the case is the one described"

    def worlds(m):
        return mundos(p, plan, m, tiempos, Q, hasta, 24, Series(known, {}), b_trabajo=TRABAJO)

    whole = worlds(m)
    _igual(whole, worlds(reducir(m, p, plan, tiempos, hasta, known)), "a doubtful minute")
    less = worlds(reducir(m, p, plan, tiempos, hasta, known, sin=DUDOSOS))
    assert repr(less) != repr(whole), f"S42 | nothing notices that it lacks: {DUDOSOS}"


@pytest.mark.parametrize("parte", range(3))
def test_the_live_steps_are_the_same_with_the_reduced_reading(parte):
    steps = 0
    for n in range(casos(6)):
        seed = 1000 * parte + n
        rng = random.Random(seed)
        p, plan, m, tiempos, doubts = _mundo(rng)
        caso = live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
        state, at = None, 1.3
        while at < 340:
            at += rng.uniform(10, 90)
            hasta = T0 + round(at, 3) * S
            known = {t: s for t, s in doubts.items() if t + 2 * MIN <= hasta}
            series = Series(known, {}) if known else None
            readings = m.conocido(hasta), reducir(m, p, plan, tiempos, hasta - tiempos.c, known)
            a, b = (
                live.iniciar(caso, x, hasta, series)
                if state is None
                else live.avanzar(state, caso, x, hasta, series)
                for x in readings
            )
            _igual(a, b, f"{seed} at {at:.3f}, the step")
            state = a.vivo
            held = (
                state.entrada,
                state.fijado,
                state.correcciones,
                state.revision,
                state.base,
                state.corregidos,
            )
            last = {"distinta": state.distinta, "bloqueada": state.bloqueada}
            a, b = (live.retomar(caso, x, hasta, *held, **last) for x in readings)
            _igual(a, b, f"{seed} at {at:.3f}, what is resumed")
            steps += 1
    assert steps > casos(6), "S42 | there are steps"


@pytest.mark.parametrize("pieza", PIEZAS)
def test_without_any_of_its_pieces_the_reading_is_noticed(pieza):
    for seed in range(400):
        rng = random.Random(seed)
        p, plan, m, tiempos, _ = _mundo(rng)
        hasta = T0 + round(rng.uniform(3, 340), 2) * S
        args = tiempos, Q, hasta, 24
        less = reducir(m, p, plan, tiempos, hasta, sin=pieza)
        if repr(simular(p, plan, m, *args)) != repr(simular(p, plan, less, *args)):
            return
    raise AssertionError(f"S42 | nothing notices that it lacks: {pieza}")
