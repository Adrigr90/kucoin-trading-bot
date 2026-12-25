"""The joint worlds of the doubtful minutes (02 §7.2.12, point 12) against realities taken at random
(S44): at every doubtful minute, without looking at any window, one version of its extremes, with
what was received beyond it not confirmed and up to three operations that were not received, at any
microsecond and at any price up to the farthest extreme, each a proof of life. While there is a
bound, the line of each reality ends inside the range, in the same residual state, on books that
hold it (S45); and so does every order of its events (``todas_las_ordenes``)."""

import random
from collections import Counter
from dataclasses import replace
from decimal import Decimal as D

import pytest

from kbot.sim import alternativas as alt
from kbot.sim.libros import libros_vigentes
from kbot.sim.marca import CanalSucesos, t_lib
from kbot.sim.motor import simular
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import estado_residual
from kbot.sim.resultado import Series, rango
from tests.unit.sim import todas_las_ordenes as todas
from tests.unit.sim.azar import (
    CRUZADA,
    MIN,
    T0,
    TRABAJO,
    US,
    Q,
    S,
    casos,
    con_cierres,
    con_salida,
    con_todo,
    estados_de,
    floor,
    mundo,
    sin_los_vacios,
)

LIMITE = 24


def _precios(rng, plan, suyas, estado):
    """(what is not confirmed, the prices of those not received) of one version of a minute."""
    niveles = [plan.stop, *(n.nivel for n in plan.stops), plan.objetivo]
    quita, obliga, lejos = [], [], (D(1), D(300))
    if estado.estado == "discrepante":
        lows, highs = [D(x) for x in estado.minimos], [D(x) for x in estado.maximos]
        lo, hi = rng.choice(lows), rng.choice(highs)
        if lo > hi:
            lo, hi = min(lows), max(highs)
        quita = [o for o in suyas if not lo <= o.precio <= hi]
        left = [o.precio for o in suyas if o not in quita]
        obliga = [x for x in (lo, hi) if x not in left]
        # Up to the farthest extreme, unless this version is the one that leaves something out.
        lejos = (
            lo if any(o.precio < lo for o in quita) else min(lows),
            hi if any(o.precio > hi for o in quita) else max(highs),
        )
    near = [n + D(x) for n in niveles for x in ("0", "0.5", "-0.5", "0.01", "-0.01")]
    near = [x for x in (*near, D(100), D(99), D(101), *lejos) if lejos[0] <= x <= lejos[1]]
    return quita, [*obliga, *(rng.choice(near) for _ in range(rng.choice((0, 1, 1, 2, 3))))]


def _realidad(rng, plan, m, tiempos, hasta, estados):
    """The market of one joint reality."""
    de_vela = alt.minutos_vela(m, hasta, tiempos.L)
    fuera, nuevas = [], []
    looks = [n.desde for n in plan.stops] + [plan.t_d + tiempos.lam + tiempos.c]
    looks += [o.tau for o in m.operaciones]
    looks = [x + off for x in looks for off in (0 * S, -tiempos.L, -tiempos.L / 2)]
    for minute, estado in sorted(estados.items()):
        if de_vela is None or minute in de_vela or minute > hasta or rng.random() < 0.2:
            continue  # one source per minute; or what was observed
        suyas = [o for o in m.operaciones if floor(o.tau) == minute]
        quita, precios = _precios(rng, plan, suyas, estado)
        fuera += quita
        for precio in precios:
            tau = minute + rng.randrange(60_000_000) * US
            near = [x + rng.choice((-1, 0, 1)) * US for x in looks]
            near = [x for x in near if minute <= x < minute + MIN]
            if near and rng.random() < 0.6:
                tau = rng.choice(near)
            got = tau + rng.choice((0.0, 1.0, rng.random())) * tiempos.L
            nuevas.append((tau, precio, -5000 - len(nuevas), got))
    proofs = [n[3] for n in nuevas]
    canales = tuple(
        replace(c, pruebas=tuple(sorted({*c.pruebas, *proofs})))
        if isinstance(c, CanalSucesos)
        else c
        for c in m.canales
    )
    ops = [o for o in m.operaciones if o not in fuera]
    for tau, precio, seq, got in nuevas:
        r = t_lib(tau, got, canales, tiempos.L, tiempos.V) if canales else got
        if r is not None and r <= hasta:
            ops.append(Operacion(tau, precio, seq, got, r))
    return replace(
        m,
        operaciones=tuple(sorted(ops, key=lambda o: (o.tau, o.secuencia))),
        sin_confirmar=(*m.sin_confirmar, *fuera),
        canales=canales,
        pruebas_libro=tuple(sorted({*m.pruebas_libro, *(x for x in proofs if x <= hasta)})),
    )


def _ordenes(p, plan, m, tiempos, hasta):
    """Where every order of the events of this market ends, and the books that they sell on."""
    witnesses = [o for o in m.sin_confirmar if o.t_lib <= hasta]
    evs = todas.hechos(p, plan, m, tiempos, hasta, testigos=witnesses)
    if evs is None:
        return None, set()
    entry = todas.entrada(p, plan, m, tiempos)
    every = frozenset(b.libro.book_id for b in m.libros)
    ends, _, sold = todas.finales(entry, evs, tiempos.delta, every, 1500)
    return ends, sold


def _compara(rng, ordenes, seen, where):
    if ordenes:
        p, plan, m, tiempos = mundo(rng, rng.random() < 0.15)
        if not p.spot:
            p, plan, m, tiempos = con_cierres(rng, (p, plan, m, tiempos))
    else:
        p, plan, m, tiempos = con_todo(rng, rng.random() < 0.2)
    hasta = T0 + round(rng.uniform(150, 335), 1) * S
    m = m.conocido(hasta)
    estados, _ = estados_de(rng, plan, m, p.direccion)
    m = sin_los_vacios(m, estados)
    plan = con_salida(plan, hasta - rng.choice((3, 20, 60)) * S)
    series = Series({**{T0 + k * MIN: CRUZADA for k in range(-1, 7)}, **estados}, {})
    found = alt.mundos(p, plan, m, tiempos, Q, hasta, LIMITE, series, b_trabajo=TRABAJO)
    raiz = found.mundos[0].linea
    if raiz.entrada is None or raiz.entrada.cancelled or not found.acotados:
        seen["sin cota"] += 1
        return
    now = libros_vigentes(m.libros, hasta)
    residual = estado_residual(raiz.posicion, now)
    best, worst = found.rango
    seen["con cota"] += 1
    seen["con rango"] += best != worst
    for _ in range(4 if ordenes else 8):
        real = _realidad(rng, plan, m, tiempos, hasta, estados)
        sim = alt.peor_rama(
            lambda e, real=real: simular(p, plan, real, tiempos, Q, hasta, LIMITE, e)
        )
        if not (sim.suspenso or sim.sin_cota):
            top, low = rango(sim)
            assert worst <= low and top <= best, (
                f"S44 | {where}: {low} to {top}, out of {worst} to {best}"
            )
            state = estado_residual(sim.posicion, now)
            assert state == residual, f"S44 | {where}: another residual state"
            assert set(sim.soporte) <= found.soporte, f"S45 | {where}: a book without its evidence"
            seen["realidades"] += 1
        if not ordenes:
            continue
        ends, sold = _ordenes(p, plan, real, tiempos, hasta)
        if ends is None:
            continue
        values = [x.res for x in ends]
        assert worst <= min(values) and max(values) <= best, (
            f"S44 | {where}: an order out of the range, {min(values)} to {max(values)}"
        )
        left = {todas.resto(x, now) for x in ends}
        assert left == {todas.resto(raiz.posicion, now)}, f"S44 | {where}: an order, another state"
        assert sold <= found.soporte, f"S45 | {where}: an order sells on a book without evidence"
        seen["ordenes"] += 1


@pytest.mark.parametrize("parte", range(4))
def test_no_joint_reality_ends_out_of_the_range(parte):
    seen = Counter()
    for n in range(casos(16)):
        _compara(random.Random(1000 * parte + n), False, seen, 1000 * parte + n)
    assert seen["realidades"] > 8 and seen["con rango"], f"S44 | {seen}"


@pytest.mark.parametrize("parte", range(2))
def test_no_order_of_a_joint_reality_ends_out_of_the_range(parte):
    seen = Counter()
    for n in range(casos(16)):
        _compara(random.Random(1000 * parte + n), True, seen, 1000 * parte + n)
    assert seen["ordenes"] and seen["con rango"], f"S44 | {seen}"
