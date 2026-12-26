"""What the owner declares of a life in the engine (02 §7.6.6, rule R19): a minute without trades
is worth the same as one that a list credits, and a rate the same as one published then; but what
nobody has shown leaves the result ``no_verificable``, and the true datum wins from the first cut
that knows it."""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from kbot.sim.alternativas import mundos
from kbot.sim.clasificador import Criterio
from kbot.sim.marca import Acreditado, Hueco
from kbot.sim.motor import Mercado, TasaFunding
from kbot.sim.resultado import Dependencia, Series, evaluar
from kbot.sim.ventanas import Dimension, Minuto, MinutoLast, minuto_entero, minuto_last
from kbot.sim.vivo import Caso, Paso, avanzar, iniciar
from tests.unit.sim.azar import TRABAJO, casos
from tests.unit.sim.test_acreditados import (
    END,
    Mundillo,
    desmentidos,
    dice,
    mundillos,
    paso_a_paso,
)
from tests.unit.sim.test_alternativas import _tagged
from tests.unit.sim.test_index_5 import CORTO, HASTA, corto, hace, vida
from tests.unit.sim.test_motor import T0, TIEMPOS, Q, S, at, op, position
from tests.unit.sim.test_resultado import VALID, series

L = TIEMPOS.L


class Declarado(Mundillo):
    """The same world, whose credits are what the owner declared."""

    __slots__ = ()

    def mercado(self, como_velas: bool = False) -> Mercado:
        m = super().mercado(como_velas)
        (canal,) = m.canales
        gaps = tuple(
            replace(g, acreditados=tuple(replace(x, declarado=True) for x in g.acreditados))
            for g in canal.huecos  # type: ignore[union-attr]
        )
        return replace(m, canales=(replace(canal, huecos=gaps),))  # type: ignore[arg-type]

    def series(self, como_velas: bool = False, hasta: float = END) -> Series:
        s = super().series(como_velas, hasta)
        said = {
            m: MinutoLast(None, None, declarado=x.acreditado)
            for m, x in s.last.items()
            if x.acreditado is not None
        }
        return replace(s, last={**s.last, **said})


def declarado(mundo: Mundillo) -> Declarado:
    return Declarado(**{name: getattr(mundo, name) for name in Mundillo.__dataclass_fields__})


# A minute -----------------------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(mundillos(), st.integers(60, END))
def test_a_declared_minute_is_worth_a_credited_one(mundo: Mundillo, hasta: int) -> None:
    """In all that a result says of the orders; and in what is judged, all but the minute."""
    assume(mundo.creditos)
    books = {f"C{k}": "valida" for k in range(0, END, 30)}
    for cut in (hasta, END):
        said, judged = [], []
        for world in (mundo, declarado(mundo)):
            m, s = world.mercado(), world.series(hasta=cut)
            args = position(), world.plan(), m, TIEMPOS, Q, at(cut), 24, s
            found = _tagged("R19", lambda args=args: mundos(*args))
            said.append(dice(found))
            line, pl = found.peor.linea, world.plan()
            try:
                out = evaluar(line, pl, TIEMPOS, True, at(cut), s, books, m, mundos=found)
            except ValueError as error:  # still provisional: a minute waits
                judged.append(type(error).__name__)
                continue
            judged.append(out)
        assert said[0] == said[1], f"R19 | at {cut}: credited {said[0]}, declared {said[1]}"
        one, other = judged
        if isinstance(one, str) or isinstance(other, str):
            assert one == other, f"R19 | at {cut}: {one}, {other}"
            continue
        rest = [replace(x.criterios, f2v=Criterio.FALLA) for x in judged]
        assert rest[0] == rest[1], f"R19 | at {cut}: {one.criterios}, {other.criterios}"
        want = [
            replace(d, supuesto="minuto_vacio") if d.supuesto == "lista_sin_saltos" else d
            for d in one.dependencias
        ]
        assert list(other.dependencias) == want, f"R19 | at {cut}: {other.dependencias}"
        if other.criterios.f2v is not one.criterios.f2v:
            failed = other.criterios.f2v is Criterio.FALLA
            assert failed and other.dependencias, f"R19 | at {cut}: {other.criterios}"


def test_a_window_with_a_declared_minute_is_never_verified() -> None:
    """A gap in minute 1, without its candle, and a target crossed after it."""
    world = Mundillo(((70, 80, 100),), ((130, 111),), (), ((1, 121),))
    books = {f"C{k}": "valida" for k in range(0, END, 30)}
    seen = []
    for one in (world, declarado(world)):
        m, s = one.mercado(), one.series()
        found = mundos(position(), one.plan(), m, TIEMPOS, Q, at(END), 24, s)
        given = one.plan(), TIEMPOS, True, at(END), s, books, m
        out = evaluar(found.peor.linea, *given, mundos=found)
        seen.append((out.criterios.f2v, out.dependencias))
    want = [
        (Criterio.CUMPLE, (Dependencia("lista_sin_saltos", at(60), at(121)),)),
        (Criterio.FALLA, (Dependencia("minuto_vacio", at(60), at(121)),)),
    ]
    assert seen == want, f"R19 | {seen}"


@pytest.mark.parametrize("terminal", [None, "hueco", "sin_operaciones_probable", "sin_explicar"])
def test_a_declared_minute_leaves_nothing_open(terminal: str | None) -> None:
    """What the order did in it is known, as in a credited one: only the result fails for it."""
    one = MinutoLast(None, terminal, declarado=T0)
    for dimension in Dimension:
        state = minuto_last(one, dimension)
        assert state is Minuto.CUMPLE, f"R19 | {terminal}: {state}"
    assert minuto_entero(one) is Minuto.CUMPLE, f"R19 | {terminal}, in a look"


def test_it_can_only_be_declared_after_the_24_hours() -> None:
    """Those that a candle or a list has do not count for it, also when the channel looks back."""
    came = at(60) + timedelta(hours=24, microseconds=1)
    gap = Hueco(at(20), at(30), at(50), acreditados=(Acreditado(at(0), came, declarado=True),))
    for t in (came - timedelta(microseconds=1), came):
        assert gap.resuelto(t, L) == (t == came), f"R19 | at {t}: {gap.resuelto(t, L)}"
    assert gap.cierre(L) == (came, at(60)), f"R19 | it is over at {gap.cierre(L)}"


@settings(max_examples=60, deadline=None)
@given(desmentidos(), st.lists(st.integers(3, END), min_size=1, max_size=4))
def test_a_trade_known_later_undoes_what_was_declared(
    given_: tuple[Mundillo, int, int, int | None], cuts: list[int]
) -> None:
    """Step by step, as a credit that the feed denies."""
    mundo, instants = given_[0], sorted({*cuts, END})
    steps = [
        _tagged("R19", lambda w=w: paso_a_paso(w, instants)) for w in (mundo, declarado(mundo))
    ]

    def says(p: Paso) -> Any:
        return p.vivo.fijado, p.retenido, p.revision and p.revision.desenlace, p.vivo.bloqueada

    for hasta, one, other in zip(instants, *steps, strict=True):
        assert says(one) == says(other), f"R19 | at {hasta}: {says(one)}, {says(other)}"


# A rate -------------------------------------------------------------------------------------------


def sin_tasas(rng: random.Random, m: Mercado) -> tuple[Mercado, Mercado]:
    """The market without some of its rates, that the owner declares later; and the one in which
    those same rates were published just then."""
    came, said = [], []
    for f in m.funding:
        if rng.random() < 0.6:
            when = f.t_k + rng.choice((2, 30, 61, 100)) * S
            said.append(TasaFunding(f.t_k, f.tasa, when))
        else:
            came.append(f)
    tks = tuple(sorted({*m.tks, *(f.t_k for f in m.funding)}))
    published = tuple(sorted((*came, *said), key=lambda f: f.t_k))
    without = replace(m, funding=tuple(came), declaradas=tuple(said), tks=tks)
    return without, replace(m, funding=published, tks=tks)


def con_tasas(rng: random.Random, m: Mercado) -> Mercado:
    """The market with rates declared, and with some of the true ones, later or just before."""
    without, _ = sin_tasas(rng, m)
    late = []
    for f in without.declaradas:
        if rng.random() < 0.8:
            came = (f.t_lib or f.t_k) + rng.choice((-1, 1, 5, 20)) * S
            late.append(TasaFunding(f.t_k, f.tasa * rng.choice((-1, 0, 1, 3)), came))
    return replace(without, funding=tuple(sorted((*without.funding, *late), key=lambda f: f.t_k)))


@pytest.mark.parametrize("block", range(4))
def test_a_declared_rate_is_worth_a_published_one(block: int) -> None:
    seen: Counter[str] = Counter()
    for seed in range(casos(40)):
        rng = random.Random(f"tasa-{block}-{seed}")
        p, pl, m, tiempos = vida(rng)
        without, published = sin_tasas(rng, m)
        if not without.declaradas:
            continue
        cut = T0 + rng.choice((90, 150, 330)) * S
        given_ = tiempos, Q, cut, 24, None, TRABAJO
        one, other = (
            _tagged("R19", lambda a=(p, pl, x, *given_): mundos(*a)) for x in (without, published)
        )
        where = f"R19 | {block}-{seed}"
        for a, b in zip(one.mundos, other.mundos, strict=True):
            x, y = a.linea, b.linea
            assert hace(x) == hace(y), f"{where}: {hace(x)}, {hace(y)}"
            assert x.posicion == y.posicion, f"{where}: {x.posicion}, {y.posicion}"
            assert x.procesado_hasta == y.procesado_hasta, f"{where}: another progress"
            whens = [[g.t_con for g in line.asentados] for line in (x, y)]
            assert whens[0] == whens[1], f"{where}: known at {whens}"
        said = (one.acotados, one.dudosos, one.falta, one.rango)
        assert said == (other.acotados, other.dudosos, other.falta, other.rango), where
        used = {s.instante: s.tasa for g in one.peor.linea.asentados for s in g.declaradas}
        known = {f.t_k: f.tasa for f in without.declaradas}
        assert used.items() <= known.items(), f"{where}: it says {used}"
        assert not any(g.declaradas for g in other.peor.linea.asentados), f"{where}: declared"
        seen["used"] += bool(used)
        seen["late"] += cut < HASTA and bool(used)
    assert min(seen["used"], seen["late"]) > 0, f"R19 | {block}: {seen}"


def con_tasa(m: Mercado, said: str, known: float, came: tuple[str, float] | None) -> Mercado:
    """The T_k of ``corto`` with a rate declared at ``known``, and the true one later."""
    (first, *rest) = m.funding
    funding = [TasaFunding(first.t_k, D(came[0]), at(came[1]))] if came is not None else []
    said_ = (TasaFunding(first.t_k, D(said), at(known)),)
    return replace(m, funding=(*funding, *rest), declaradas=said_, tks=(first.t_k,))


def test_a_result_with_a_declared_rate_is_never_verified() -> None:
    """And it says so: the T_k, the rate and when it was declared."""
    m = con_tasa(corto(ops=(op(1, 250, "105"),), sin=(60,)), "-0.02", 130, None)
    s = Series({}, {})
    found = mundos(position(direction=-1), CORTO, m, TIEMPOS, Q, at(300), 24, s)
    given = CORTO, TIEMPOS, True, at(300), series(None), {**VALID, "C3": "valida"}, m
    out = evaluar(found.peor.linea, *given, mundos=found)
    assert out.criterios.f2v is Criterio.FALLA and out.rango is None, f"R19 | {out}"
    rests = {d.supuesto: d for d in out.dependencias}
    want = Dependencia("tasa", at(60), at(130), valor=D("-0.02"))
    assert rests.get("tasa") == want and "index_5" in rests, f"R19 | {out.dependencias}"


@pytest.mark.parametrize(
    ("true", "outcome", "kept"),
    [
        ("-0.01", "conservada", "-8.1"),  # better than the one booked, that stays
        ("-0.02", None, "-8.1"),
        ("-0.03", "corregida", "-9.15"),
    ],
)
def test_the_true_rate_corrects_only_for_the_worse(
    true: str, outcome: str | None, kept: str
) -> None:
    """It comes at 290, with the position already closed. What is booked stays as it was."""
    m = con_tasa(corto(ops=(op(1, 250, "105"),)), "-0.02", 130, (true, 290))
    who = Caso(position(direction=-1), CORTO, TIEMPOS, Q, 24, "r-p")
    before = iniciar(who, m, at(129), Series({}, {}))
    assert before.vivo.fijado == (), f"R19 | booked before it was declared: {before.vivo.fijado}"
    first = iniciar(who, m.conocido(at(285)), at(285), Series({}, {}))
    assert first.retenido == D("-8.1") and not first.vivo.bloqueada, f"R19 | {first.retenido}"
    booked = [d for g in first.vivo.fijado for d in g.declaradas]
    assert [value for _, value in booked] == [D("-0.02")], f"R19 | {booked}"
    second = _tagged("R19", lambda: avanzar(first.vivo, who, m, at(300), Series({}, {})))
    said = second.revision.desenlace if second.revision is not None else None
    assert (said, second.retenido) == (outcome, D(kept)), f"R19 | {said}, {second.retenido}"
    assert second.vivo.fijado == first.vivo.fijado, "R19 | what is booked changed"
    assert not second.vivo.bloqueada, "R19 | blocked with both lines closed"


@pytest.mark.parametrize("block", range(3))
def test_no_step_changes_what_was_declared(block: int) -> None:
    """With the true rate later, or before what was declared is used: then only that one is."""
    seen: Counter[str] = Counter()
    for seed in range(casos(60)):
        rng = random.Random(f"pasos-{block}-{seed}")
        p, pl, m, tiempos = vida(rng)
        without = con_tasas(rng, m)
        who = Caso(p, pl, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
        paso: Paso | None = None
        when, first = 1.3, {}
        while when < 340:
            when += rng.uniform(10, 90)
            hasta = T0 + round(when, 3) * S
            now = without.conocido(hasta)
            before = paso.vivo.fijado if paso is not None else ()
            paso = _tagged("R19", lambda a=(who, now, hasta), b=paso: _paso(b, *a))
            where = f"R19 | {block}-{seed} at {when:.3f}"
            assert paso.vivo.fijado[: len(before)] == before, f"{where}: what is booked changed"
            for g in paso.vivo.fijado[len(before) :]:
                for name, value in g.declaradas:
                    first[name] = value
                    known = {f"funding:{f.t_k:%Y%m%dT%H%M%S%f}Z": f for f in now.funding}
                    assert name not in known, f"{where}: declared, and {known.get(name)} came"
            booked = dict(d for g in paso.vivo.fijado for d in g.declaradas)
            assert booked == first, f"{where}: it was {first}, and now {booked}"
            seen["declared"] += bool(booked)
            seen["both"] += any(f"funding:{f.t_k:%Y%m%dT%H%M%S%f}Z" in booked for f in now.funding)
    assert min(seen["declared"], seen["both"]) > 0, f"R19 | {block}: {seen}"


def _paso(before: Paso | None, who: Caso, m: Mercado, hasta: datetime) -> Paso:
    return iniciar(who, m, hasta) if before is None else avanzar(before.vivo, who, m, hasta)
