"""The engine against every order of all the events of the horizon (02 §7.2.12, points 1 to 4;
S36 and S43), which ``todas_las_ordenes`` walks without its components."""

import random
from collections import Counter
from dataclasses import replace
from decimal import Decimal as D

import pytest

from kbot.sim.alternativas import peor_rama
from kbot.sim.motor import ValorMark, simular
from kbot.sim.resultado import rango
from tests.unit.sim import todas_las_ordenes as todas
from tests.unit.sim.azar import BORDES, T0, Q, S, casos, con_cierres, hueco, mundo

LIMITE, TOPE = 4000, 2500


def _densa(rng, p, plan, m, reached):
    """More marks, most of them at the prices at which the states reached start to be liquidated,
    or a hair to either side."""
    some = [x for x in rng.sample(reached, k=min(4, len(reached))) if not x.cerrada]
    edges = [e for e in (todas.borde(x, plan.r_mod) for x in some) if e is not None]
    marks = {x.tau: x for x in m.marks}
    base = rng.choice(BORDES)
    for _ in range(rng.randrange(1, 14)):
        tau = T0 + round(max(3.0, base + rng.uniform(-45, 45)), 1) * S
        value = D(100) + rng.randrange(-5, 6)
        if edges and rng.random() < 0.6:
            hair = D(rng.choice(("1E-15", "1E-12", "1E-9", "1E-6", "1E-3")))
            value = max(D("0.000001"), rng.choice(edges) + rng.choice((-1, 0, 1)) * hair)
        lag = rng.choice((1, 2, 3, 8, 20, 50))
        marks.setdefault(tau, ValorMark(tau, value, tau + lag * S))
    return replace(m, marks=tuple(sorted(marks.values(), key=lambda x: x.tau)))


def _compara(rng, con_hueco, seen, where, rule):
    p, plan, m, tiempos = mundo(rng, rng.random() < 0.15)
    if not p.spot:
        p, plan, m, tiempos = con_cierres(rng, (p, plan, m, tiempos))
    vela = None
    if con_hueco:
        m = hueco(rng, plan, m, p.direccion)
        low = m.velas[0].bajo if p.direccion == 1 else m.velas[0].alto
        vela = m.velas[0].t_lib if p.direccion * (low - plan.stop) <= 0 else None
    hasta = T0 + round(rng.uniform(40, 330), 1) * S
    entry = todas.entrada(p, plan, m, tiempos)
    evs = todas.hechos(p, plan, m, tiempos, hasta)
    if entry.abierto == 0 or evs is None:
        return
    every = frozenset(b.libro.book_id for b in m.libros)
    if not p.spot:
        _, reached, _ = todas.finales(entry, evs, tiempos.delta, every, 600)
        m = _densa(rng, p, plan, m, reached)
        evs = todas.hechos(p, plan, m, tiempos, hasta)
        if evs is None:
            return
    ends, _, _ = todas.finales(entry, evs, tiempos.delta, every, TOPE)
    if ends is not None and vela is not None and vela <= hasta:
        # Either the stop was not supervised yet, or it exits with the candle.
        other = todas.hechos(p, plan, m, tiempos, hasta, vela)
        also, _, _ = todas.finales(entry, other, tiempos.delta, every, TOPE)
        ends = None if also is None else [*ends, *also]
    line = peor_rama(lambda e: simular(p, plan, m, tiempos, Q, hasta, LIMITE, e))
    if ends is None or line.suspenso or any(r.ramas is None for r in line.resoluciones):
        seen["sin comparar"] += 1
        return
    last = [b.libro.book_id for b in m.libros if b.disponible_en <= hasta][-1:]
    now = frozenset(last)
    left = {todas.resto(x, now) for x in ends}
    seen["mundos"] += 1
    assert todas.resto(line.posicion, now) in left, f"{rule} | {where}: a state of no order"
    if line.sin_cota:
        # With a single state it may still be prudent: a branch waits, or the limit of them.
        seen["sin cota" if len(left) > 1 else "prudente"] += 1
        return
    assert len(left) == 1, f"{rule} | {where}: bounded, with several residual states"
    values = [x.res for x in ends]
    assert line.posicion.res == min(values), f"{rule} | {where}: not the worst"
    assert rango(line) == (max(values), min(values)), f"{rule} | {where}: {rango(line)}"
    seen["con rango"] += min(values) != max(values)
    seen["precautoria"] += line.precautoria is not None


@pytest.mark.parametrize("parte", range(4))
def test_the_components_give_what_every_order_of_every_event_gives(parte):
    seen = Counter()
    for n in range(casos(16)):
        seed = 1000 * parte + n
        _compara(random.Random(seed), False, seen, seed, "S36")
    assert seen["mundos"] >= casos(16) // 2, f"S36 | too few compared: {seen}"
    assert seen["con rango"], f"S36 | {seen}"


@pytest.mark.parametrize("parte", range(2))
def test_with_a_precautionary_exit_both_lines_are_in_every_order(parte):
    seen = Counter()
    for n in range(casos(16)):
        seed = 1000 * parte + n
        _compara(random.Random(seed), True, seen, seed, "S43")
    assert seen["precautoria"], f"S43 | too few with that exit: {seen}"
