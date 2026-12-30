"""The reading that a step asks the base for (``kbot.capa.reducida``) gives, to the byte, what the
whole market does: the replay, the joint worlds, each live step and what is resumed. The market is
in memory here, and answers no more than what it is asked; over the base, see
``tests/db/test_reducida_db.py`` (rule R17)."""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest

from kbot.capa.reducida import Cruces, Tramos, apoyos, reducir
from kbot.sim import vivo as live
from kbot.sim.alternativas import mundos
from kbot.sim.libros import LibroRecibido, ultimo_libro
from kbot.sim.motor import (
    Fijado,
    Mercado,
    MotorError,
    Plan,
    SalidaPlan,
    ValorMark,
    Variante,
    contradichas,
    simular,
)
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import Posicion
from kbot.sim.resultado import Series
from kbot.sim.tiempos import Tiempos
from tests.unit.sim import lectura
from tests.unit.sim.azar import (
    MIN,
    T0,
    TRABAJO,
    Mundo,
    Q,
    S,
    casos,
    con_hueco,
    con_salida,
    con_todo,
    estados_de,
    heredan,
    libro,
)
from tests.unit.sim.test_declarados import con_tasa, con_tasas
from tests.unit.sim.test_index_5 import CORTO, con_tardios, corto
from tests.unit.sim.test_motor import TIEMPOS, at, op, position

pytestmark = pytest.mark.regla("R17")


class Memoria:
    """A market in memory that answers what it is asked, and nothing else."""

    def __init__(self, m: Mercado) -> None:
        self.m = m
        self.halladas: set[int] = set()

    def importan(
        self, cruces: Cruces, minutos: Collection[datetime], tramos: Tramos
    ) -> Iterable[Operacion]:
        def crosses(o: Operacion | Variante) -> bool:
            up = cruces.arriba is not None and o.precio >= cruces.arriba
            return up or (cruces.abajo is not None and o.precio <= cruces.abajo)

        def asked(o: Operacion | Variante) -> bool:
            spans = any(a <= o.tau <= b for a, b in tramos)
            return spans or any(t <= o.tau < t + MIN for t in minutos)

        self.halladas |= {v.secuencia for v in self.m.variantes if crosses(v) or asked(v)}
        return [o for o in self.m.operaciones if crosses(o) or asked(o)]

    def variantes(self) -> Iterable[Variante]:
        return [v for v in self.m.variantes if v.secuencia in self.halladas]

    def tramo(self, tau: datetime, recibida: datetime) -> Iterable[Operacion]:
        def within(o: Operacion | Variante) -> bool:
            return o.tau >= tau and o.disponible_en <= recibida

        self.halladas |= {v.secuencia for v in self.m.variantes if within(v)}
        return [o for o in self.m.operaciones if within(o)]

    def primera(self, tau: datetime) -> datetime | None:
        two = {v.secuencia for v in self.m.variantes}
        after = [o for o in self.m.operaciones if o.tau >= tau and o.secuencia not in two]
        return min(after, key=lambda o: o.disponible_en).t_lib if after else None

    def ultima(self, at: datetime, fuera: Collection[datetime]) -> datetime | None:
        known = [
            o
            for o in self.m.operaciones
            if o.t_lib <= at and not any(t <= o.tau < t + MIN for t in fuera)
        ]
        return max(known, key=lambda o: o.disponible_en).tau if known else None

    def libro(self, at: datetime) -> LibroRecibido | None:
        return ultimo_libro(self.m.libros, at)

    def libros(self, entrada: datetime, desde: datetime) -> Iterable[LibroRecibido]:
        books = self.m.libros
        last = [[b for b in books if b.disponible_en <= t][-1:] for t in (entrada, desde)]
        ids = {b.libro.book_id for found in last for b in found}
        return [b for b in books if b.libro.book_id in ids or b.disponible_en > desde]


def leida(
    m: Mercado,
    p: Posicion,
    plan: Plan,
    tiempos: Tiempos,
    hasta: datetime,
    dudas: Iterable[datetime] = (),
) -> Mercado:
    m = m.conocido(hasta)
    given = (m, m.marks, p, plan, tiempos, Q, 24, hasta, tuple(sorted(dudas)))
    return reducir(Memoria(m), *given)


def completa(
    m: Mercado,
    red: Mercado,
    p: Posicion,
    plan: Plan,
    tiempos: Tiempos,
    hasta: datetime,
    dudas: Collection[datetime] = (),
) -> None:
    """It brings at least what the reading of reference does (``tests.unit.sim.lectura``, the table
    of §7.2.12, point 13): that a result does not change without a piece says nothing of others.
    And nothing that the whole market does not have, nor twice, nor in another order."""
    least = lectura.reducir(m, p, plan, tiempos, hasta, dudas)
    for what in ("operaciones", "marks"):
        lost = set(getattr(least, what)) - set(getattr(red, what))
        assert not lost, f"{len(lost)} {what} of the table are missing: {next(iter(lost))}"
    books, got = ({(b.disponible_en, b.libro.book_id) for b in x.libros} for x in (least, red))
    assert not books - got, f"books of the table are missing: {sorted(books - got)}"
    for what in ("operaciones", "marks", "libros", "variantes"):
        all_, read = ([_clave(x) for x in getattr(y, what)] for y in (m, red))
        chosen = set(read)
        assert read == [x for x in all_ if x in chosen], f"{what} that the whole market has not"


def _clave(x: Any) -> Any:
    return (x.disponible_en, x.libro.book_id, x.comprobado) if isinstance(x, LibroRecibido) else x


def igual(a: Any, b: Any, what: str) -> None:
    assert repr(a) == repr(b), f"{what}: the reduced reading gives something else"


def apretado(rng: random.Random, world: Mundo) -> Mundo:
    """With more of what is rare in the worlds of the engine: operations that cross a moved level
    and not the first one, a T_k without its mark, an entry beyond its stop, and a gap with its
    candles."""
    p, plan, m, tiempos = world
    d = p.direccion
    ops = [
        replace(o, precio=plan.stop + d / Decimal(2))
        if plan.stops and o.precio in (99, 101) and rng.random() < 0.5
        else o
        for o in m.operaciones
    ]
    marks = [x for x in m.marks if x.tau not in m.tks or rng.random() < 0.7]
    books = list(m.libros)
    if rng.random() < 0.1:
        books[0] = libro("C0", plan.stop - 2 * d - (d == 1), Decimal(50), 0)
    m = replace(m, operaciones=tuple(ops), marks=tuple(marks), libros=tuple(books))
    if not m.velas and rng.random() < 0.2:
        m = con_hueco(rng, plan, m, d)
    own = random.Random(repr(m.velas))  # apart, so that the rest of the world is the same
    return p, plan, heredan(own, m) if own.random() < 0.5 else m, tiempos


def con_variantes(rng: random.Random, plan: Plan, m: Mercado, d: int) -> Mercado:
    """With other versions of some operations: of another time, perhaps that of a look, or of
    another price, received then or much later (F5E5B-09)."""
    levels = [plan.stop, *(n.nivel for n in plan.stops)] + [plan.objetivo] * (
        plan.objetivo is not None
    )
    looks = [n.desde for n in plan.stops] + [plan.t_d + 2 * S]
    out: list[Variante] = []
    for o in rng.sample(m.operaciones, min(len(m.operaciones), rng.choice((1, 1, 2)))):
        near = rng.choice((o.tau, rng.choice(looks), T0 + rng.uniform(0, 300) * S))
        tau = near + rng.choice((0, 0.000001, -0.000001, 1, -1, -5)) * S
        price = rng.choice((o.precio, *levels)) + rng.choice((0, 0, d, -d))
        known = o.disponible_en + rng.choice((0, 0.001, 3, 100)) * S
        out += [Variante(o.tau, o.precio, o.secuencia, o.disponible_en)]
        out += [Variante(tau, price, o.secuencia, known)]
    return replace(m, variantes=contradichas(out))


def con_testigos(rng: random.Random, plan: Plan, m: Mercado, d: int) -> tuple[Plan, Mercado]:
    """The target is crossed, by an operation that comes late or by a candle, and an exit is
    decided near; what says that it had been crossed are operations with two versions, and perhaps
    one without them (F5E5B-10)."""
    fin = [v.minuto + MIN for v in m.velas]
    x = rng.choice(fin) if fin and rng.random() < 0.6 else T0 + rng.uniform(5, 280) * S
    ops = [replace(o, precio=Decimal(100)) if o.tau < x + 60 * S else o for o in m.operaciones]
    if x not in fin:
        came = x + rng.choice((3, 30, 60, 60)) * S
        ops.append(Operacion(x, plan.objetivo + d, 0, came, came))
    if rng.random() < 0.7:  # few others say it
        ops = [o for o in ops if not x < o.tau <= x + 20 * S]
    other: dict[datetime, tuple[datetime, datetime]] = {}
    for k in range(rng.choice((1, 1, 2, 3))):
        tau = x + (rng.choice((0, 0, 0.5, 2, -1)) + (k + 1) * 0.000001) * S
        came = tau + rng.choice((0.5, 2, 2, 4)) * S
        ops.append(Operacion(tau, Decimal(100), 0, came, came))
        if rng.random() < 0.8:
            again = x + (rng.choice((0, 0.7, 2, -1, -1, -5)) + (k + 1) * 0.00001) * S
            other[tau] = again, max(again, came) + rng.choice((0, 0.5, 3, 60)) * S
    ops = [replace(o, secuencia=k) for k, o in enumerate(sorted(ops, key=lambda o: o.tau), 1)]
    out: list[Variante] = []
    for o in ops:
        if o.tau in other and o.precio == 100:
            tau, known = other[o.tau]
            out += [Variante(o.tau, o.precio, o.secuencia, o.disponible_en)]
            out += [Variante(tau, o.precio, o.secuencia, known)]
    at = x + rng.choice((1, 2.2, 3, 5, 10, 20)) * S
    plan = replace(plan, salidas=(SalidaPlan("fin", at, "tiempo", Decimal(1000)),))
    return plan, replace(m, operaciones=tuple(ops), variantes=contradichas(out))


def _mundo(rng: random.Random, dudas: float = 0.6) -> tuple[Any, ...]:
    p, plan, m, tiempos = apretado(rng, con_todo(rng, rng.random() < 0.2))
    if m.operaciones and rng.random() < 0.3:
        m = con_variantes(rng, plan, m, p.direccion)
    doubts = estados_de(rng, plan, m, p.direccion)[0] if rng.random() < dudas else {}
    return p, plan, m, tiempos, doubts


def test_it_brings_all_that_the_table_asks() -> None:
    for n in range(casos(300)):
        rng = random.Random(60_000 + n)
        p, plan, m, tiempos, doubts = _mundo(rng)
        hasta = T0 + round(rng.uniform(3, 340), 2) * S
        known = {t: s for t, s in doubts.items() if t + 2 * MIN <= hasta}
        completa(m, leida(m, p, plan, tiempos, hasta, known), p, plan, tiempos, hasta, known)


@pytest.mark.parametrize("parte", range(4))
def test_the_replay_and_its_worlds_are_the_same(parte: int) -> None:
    seen: Counter[str] = Counter()
    for n in range(casos(12)):
        seed = 70_000 + 1000 * parte + n
        rng = random.Random(seed)
        p, plan, m, tiempos, doubts = _mundo(rng, min(parte, 1))
        hasta = T0 + round(rng.uniform(150 if parte else 3, 340), 2) * S
        if doubts:
            plan = con_salida(plan, hasta - 30 * S)
        known = {t: s for t, s in doubts.items() if t + 2 * MIN <= hasta}
        red = leida(m, p, plan, tiempos, hasta, known)
        seen["fuera"] += len(m.conocido(hasta).operaciones) - len(red.operaciones)
        completa(m, red, p, plan, tiempos, hasta, known)
        args = tiempos, Q, hasta, 24
        igual(simular(p, plan, m, *args), simular(p, plan, red, *args), f"{seed}, the replay")
        if known:
            series = Series(known, {})
            whole = mundos(p, plan, m, *args, series, b_trabajo=TRABAJO)
            less = mundos(p, plan, red, *args, series, b_trabajo=TRABAJO)
            igual(whole, less, f"{seed}, the worlds")
            seen["mundos"] += len(whole.mundos) > 1
    assert seen["fuera"] > 20 and (seen["mundos"] or not parte), f"{seen}"


def test_the_other_versions_take_the_same_bounds_away() -> None:
    """F5E5B-09: those that cross an order, or that a look of the stop may have had for its last
    one, whenever they came; without any doubtful minute to bring them."""
    seen: Counter[str] = Counter()
    for n in range(casos(150)):
        rng = random.Random(75_000 + n)
        p, plan, m, tiempos = apretado(rng, con_todo(rng, rng.random() < 0.5))
        if not m.operaciones:
            continue
        m = con_variantes(rng, plan, m, p.direccion)
        hasta = T0 + round(rng.uniform(30, 340), 2) * S
        red = leida(m, p, plan, tiempos, hasta)
        completa(m, red, p, plan, tiempos, hasta)
        whole, less = (
            mundos(p, plan, x, tiempos, Q, hasta, 24, b_trabajo=TRABAJO) for x in (m, red)
        )
        igual(whole, less, f"{75_000 + n}, the worlds")
        why = whole.falta or ""
        seen[
            "cruza" if "two versions of" in why else "mira" if "a look has two" in why else ""
        ] += 1
        seen["fuera"] += len(m.conocido(hasta).variantes) - len(red.variantes)
    assert seen["cruza"] > 5 and seen["mira"] > 5 and seen["fuera"] > 5, f"{seen}"


def test_the_witnesses_with_two_versions_take_the_same_bounds_away() -> None:
    """F5E5B-10: all that says that the target had been crossed when an exit was decided, up to
    one that says it whatever the others say."""
    seen: Counter[str] = Counter()
    for n in range(casos(300)):
        rng = random.Random(77_000 + n)
        p, plan, m, tiempos = apretado(rng, con_todo(rng, rng.random() < 0.5))
        plan, m = con_testigos(rng, plan, m, p.direccion)
        hasta = min(plan.salidas[0].t_d + rng.choice((1, 20, 90)) * S, T0 + 340 * S)
        red = leida(m, p, plan, tiempos, hasta)
        completa(m, red, p, plan, tiempos, hasta)
        whole, less = (
            mundos(p, plan, x, tiempos, Q, hasta, 24, b_trabajo=TRABAJO) for x in (m, red)
        )
        igual(whole, less, f"{77_000 + n}, the worlds")
        why = whole.falta or ("cota" if whole.acotados and m.variantes else "")
        seen["sabe" if "what a decision knew" in why else why] += 1
        seen["fuera"] += len(m.conocido(hasta).operaciones) - len(red.operaciones)
    assert seen["sabe"] > 5 and seen["cota"] > 5 and seen["fuera"] > 5, f"{seen}"


@pytest.mark.parametrize("parte", range(4))
def test_the_live_steps_are_the_same(parte: int) -> None:
    steps = 0
    for n in range(casos(5)):
        seed = 80_000 + 1000 * parte + n
        rng = random.Random(seed)
        p, plan, m, tiempos, doubts = _mundo(rng)
        caso = live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
        state, at = None, 1.3
        while at < 340:
            at += rng.uniform(10, 90)
            hasta = T0 + round(at, 3) * S
            known = {t: s for t, s in doubts.items() if t + 2 * MIN <= hasta}
            series = Series(known, {}) if known else None
            try:
                a, b = (
                    live.iniciar(caso, x, hasta, series)
                    if state is None
                    else live.avanzar(state, caso, x, hasta, series)
                    for x in (m.conocido(hasta), leida(m, p, plan, tiempos, hasta, known))
                )
            except MotorError as error:
                raise AssertionError(f"{seed} at {at:.3f}, the step: {error}") from error
            igual(a, b, f"{seed} at {at:.3f}, the step")
            state = a.vivo
            steps += 1
    assert steps > casos(5), "there are steps"


@pytest.mark.parametrize("parte", range(3))
def test_the_steps_of_a_life_without_a_mark_are_the_same(parte: int) -> None:
    """With T_k without their mark (02 §7.6.5), and some of them with the true one later."""
    seen = _pasos(f"{parte}", casos(12), con_tardios)
    assert min(seen[k] for k in ("fuera", "supuestos", "liquidadas")) > 0, seen


def _con_tasas(rng: random.Random) -> tuple[Any, Any, Mercado, Any]:
    p, plan, m, tiempos = con_tardios(rng)
    return p, plan, con_tasas(rng, m), tiempos


@pytest.mark.parametrize("parte", range(3))
def test_the_steps_of_a_life_with_declared_rates_are_the_same(parte: int) -> None:
    """And with rates that the owner declared (§7.6.6), some with the true one later."""
    seen = _pasos(f"tasas-{parte}", casos(30), _con_tasas)
    assert min(seen[k] for k in ("fuera", "declaradas", "liquidadas")) > 0, seen


def _pasos(
    parte: str, n_max: int, mundo_: Callable[[random.Random], tuple[Any, Any, Mercado, Any]]
) -> Counter[str]:
    seen: Counter[str] = Counter()
    for n in range(n_max):
        rng = random.Random(f"{parte}-{n}")
        p, plan, m, tiempos = mundo_(rng)
        caso = live.Caso(p, plan, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
        state, at = None, 1.3
        while at < 340:
            at += rng.uniform(10, 90)
            hasta = T0 + round(at, 3) * S
            now, red = m.conocido(hasta), leida(m, p, plan, tiempos, hasta)
            try:
                a, b = (
                    live.iniciar(caso, x, hasta)
                    if state is None
                    else live.avanzar(state, caso, x, hasta)
                    for x in (now, red)
                )
            except MotorError as error:
                raise AssertionError(f"{parte}-{n} at {at:.3f}, the step: {error}") from error
            igual(a, b, f"{parte}-{n} at {at:.3f}, the step")
            seen["fuera"] += len(now.marks) - len(red.marks)
            seen["supuestos"] += any(x.supuestos for x in a.linea.asentados)
            seen["declaradas"] += any(x.declaradas for x in a.linea.asentados)
            seen["liquidadas"] += a.linea.liquidada
            state = a.vivo
    return seen


def test_a_true_mark_out_of_its_interval_widens_what_is_read() -> None:
    """The short pays a 5 % of 105 at most, and a mark of 193 liquidates it with neither end. The
    true one comes later and says 150: with what it paid then, 193 does."""
    m = corto(tasa="-0.05", marks=((200, "193"),), ops=(op(1, 250, "105"),))
    true = ValorMark(at(60), Decimal(150), at(150))
    m = replace(m, marks=tuple(sorted((*m.marks, true), key=lambda x: x.tau)))
    p = position(direction=-1)
    caso = live.Caso(p, CORTO, TIEMPOS, Q, 24, "r-p", b_trabajo=TRABAJO)
    now, red = m.conocido(at(130)), leida(m, p, CORTO, TIEMPOS, at(130))
    a, b = (live.iniciar(caso, x, at(130)) for x in (now, red))
    igual(a, b, "with the supposed one")
    now, red = m.conocido(at(300)), leida(m, p, CORTO, TIEMPOS, at(300))
    c, d = (live.avanzar(a.vivo, caso, x, at(300)) for x in (now, red))
    assert c.retenido == -100, f"the true mark does not liquidate it: {c.retenido}"
    igual(c, d, "with the true one")


def test_a_true_rate_does_not_narrow_what_is_read() -> None:
    """The short was settled with a declared rate of 10 %, and a mark of 193 liquidates it. With
    the true one, of 0, that comes before that mark, it would not."""
    m = corto(marks=((200, "193"),), ops=(op(1, 250, "105"),))
    m = con_tasa(m, "-0.10", 130, ("0", 150))
    p = position(direction=-1)
    caso = live.Caso(p, CORTO, TIEMPOS, Q, 24, "r-p", b_trabajo=TRABAJO)
    now, red = m.conocido(at(140)), leida(m, p, CORTO, TIEMPOS, at(140))
    a, b = (live.iniciar(caso, x, at(140)) for x in (now, red))
    igual(a, b, "with the declared one")
    now, red = m.conocido(at(300)), leida(m, p, CORTO, TIEMPOS, at(300))
    c, d = (live.avanzar(a.vivo, caso, x, at(300)) for x in (now, red))
    said = c.linea.liquidada, c.libre is not None and c.libre.liquidada
    assert said == (True, False), f"it is liquidated with {said}"
    igual(c, d, "with the true one")


def test_the_books_of_what_is_booked_are_read_with_the_next_ones() -> None:
    """Those of its exits and those of its corrections, however the event is named; and from the
    first of them on, all the books, whatever the free line does now."""
    done = [
        Fijado((("stop:1:libro:4000", T0, True), ("funding:8", T0, True)), T0, ()),
        Fijado((("libro:4010:0", T0, True), ("objetivo:op:3740", T0, True)), T0, ()),
    ]
    named = apoyos(done, {"3030"})
    assert named == {"3030", "4000", "4010"}, f"the books of what is booked: {named}"
    later = 0
    for n in range(casos(60)):
        rng = random.Random(64_000 + n)
        p, plan, m, tiempos, _ = _mundo(rng)
        hasta = T0 + round(rng.uniform(100, 340), 2) * S
        known = m.conocido(hasta)
        if not known.libros:
            continue
        first = rng.choice(known.libros).disponible_en
        args = known, known.marks, p, plan, tiempos, Q, 24, hasta, ()
        read = {_clave(b) for b in reducir(Memoria(known), *args, first).libros}
        # of two received at once, this market in memory gives the last; the base, both
        last = ultimo_libro(known.libros, first)
        due = [_clave(b) for b in known.libros if b.disponible_en > first or b is last]
        lost = [b for b in due if b not in read]
        assert not lost, f"{n}: {len(lost)} books were not read since {first}"
        without = {_clave(b) for b in reducir(Memoria(known), *args).libros}
        later += any(b not in without for b in due)
    assert later, "no world needed them"
