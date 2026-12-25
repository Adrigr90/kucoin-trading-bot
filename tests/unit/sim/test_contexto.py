"""Nothing of a result depends on the decimal context of who asks for it (F5E2C-08; 02 §7.2.12,
S47). What is exact keeps its own context, and what is rounded on purpose says how."""

from __future__ import annotations

import itertools
import random
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_UP,
    Clamped,
    Context,
    FloatOperation,
    Inexact,
    Rounded,
    Subnormal,
    Underflow,
    setcontext,
)
from decimal import Decimal as D
from decimal import getcontext as current

import pytest

from kbot.sim import vivo as live
from kbot.sim.alternativas import mundos
from kbot.sim.motor import Mercado, TasaFunding, ValorMark, simular
from kbot.sim.resultado import Series
from kbot.sim.ventanas import SinClasificar
from tests.unit.sim.azar import (
    CRUZADA,
    MIN,
    T0,
    TRABAJO,
    S,
    casos,
    estados_de,
    libro,
    mundo,
    sin_los_vacios,
)
from tests.unit.sim.azar import Q as WAIT
from tests.unit.sim.reglas import admite
from tests.unit.sim.test_alternativas import discrepant
from tests.unit.sim.test_motor import TIEMPOS, Q, at, market, op, plan, position, received
from tests.unit.sim.test_resultado import OK_MARK, minute, series

simular, mundos = admite("S47")(simular), admite("S47")(mundos)
ROUNDINGS = (ROUND_HALF_EVEN, ROUND_DOWN, ROUND_UP, ROUND_FLOOR, ROUND_CEILING)
TRAPS = [t for n in range(3) for t in itertools.combinations((Inexact, Rounded), n)]
WIDE = (-999_999, 999_999)
SMALL = (Subnormal, Underflow, Clamped)
# How the caller may have it: any rounding and any trap; and with limits of the exponent so
# narrow that a step of 1E-18 is a subnormal, that a mere minus sign makes 0 or raises.
CALLERS = [
    *((rounding, traps, WIDE) for rounding, traps in itertools.product(ROUNDINGS, TRAPS)),
    *(
        (rounding, traps, limits)
        for rounding in (ROUND_HALF_EVEN, ROUND_UP)
        for traps in ((), (Subnormal,), (Underflow,), (*SMALL, Inexact, Rounded))
        for limits in ((-9, 9), (0, 0))
    ),
]


@contextmanager
def caller(prec: int, rounding: str, traps, limits: tuple[int, int] = WIDE) -> Iterator[None]:
    before = current().copy()
    low, high = limits
    setcontext(Context(prec=prec, rounding=rounding, traps=list(traps), Emin=low, Emax=high))
    try:
        yield
    except ArithmeticError as error:
        raise AssertionError(f"S47 | {prec}, {rounding}, {traps}, {limits}: {error!r}") from error
    finally:
        setcontext(before)


BOOKS = [received("C1", 0), received("C2", 151, bid="94.5"), received("C3", 200)]
SEEN = [op(1, 10, "96"), op(2, 150, "95")]
DOUBT = series({minute(0): discrepant(minimos=("96", "96"), maximos=("100", "111"))})


@pytest.mark.parametrize("prec", [1, 3, 28, 60, 80])
def test_the_worlds_do_not_depend_on_the_context_of_the_caller(prec: int) -> None:
    """The target of 110 crossed in the doubtful minute: +20. With 3 digits, 110 plus a step was
    110 again, that crosses nothing, and the range said (-11, -11)."""

    def ask():
        return mundos(position(), plan(), market(SEEN, BOOKS), TIEMPOS, Q, at(300), 24, DOUBT)

    whole = ask()
    assert whole.acotados and whole.rango == (D(20), D(-11)) and len(whole.mundos) == 3, (
        f"S44 | the worlds of the doubtful minute: {whole.rango}, {len(whole.mundos)}"
    )
    real = simular(
        position(),
        plan(),
        market([SEEN[0], op(3, 30, "111"), SEEN[1]], BOOKS),
        TIEMPOS,
        Q,
        at(300),
        24,
    )
    assert real.posicion.res == 20, "S47 | what could have happened"
    for who in CALLERS:
        with caller(prec, *who):
            found = ask()
        assert repr(found) == repr(whole), f"S47 | {prec}, {who}: {found.rango}"


SHORT_BOOKS = [received("C1", 0), received("C2", 151, ask="104.5"), received("C3", 200)]
SHORT_SEEN = [op(1, 10, "104"), op(2, 150, "105")]
SHORT_DOUBT = series({minute(0): discrepant(minimos=("100", "89"), maximos=("104", "104"))})


@pytest.mark.parametrize("prec", [1, 3, 28, 60, 80])
def test_nor_those_of_a_short_one(prec: int) -> None:
    """The target of 90 crossed in the doubtful minute: +18. The step under it is a negative one,
    and with narrow limits its minus sign made it 0: the range said (-11, -11)."""
    who, how = position(direction=-1), plan(stop="105", target="90")

    def ask():
        m = market(SHORT_SEEN, SHORT_BOOKS)
        return mundos(who, how, m, TIEMPOS, Q, at(300), 24, SHORT_DOUBT)

    whole = ask()
    assert whole.acotados and whole.rango == (D(18), D(-11)) and len(whole.mundos) == 3, (
        f"S44 | the worlds of the doubtful minute: {whole.rango}, {len(whole.mundos)}"
    )
    real = simular(
        who,
        how,
        market([SHORT_SEEN[0], op(3, 30, "89"), SHORT_SEEN[1]], SHORT_BOOKS),
        TIEMPOS,
        Q,
        at(300),
        24,
    )
    assert real.posicion.res == 18, "S47 | what could have happened"
    for context in CALLERS:
        with caller(prec, *context):
            found = ask()
        assert repr(found) == repr(whole), f"S47 | {prec}, {context}: {found.rango}"


@pytest.mark.parametrize("prec", [1, 3, 28, 60, 80])
@pytest.mark.parametrize("direction", [1, -1])
def test_the_marks_that_liquidate_do_not_depend_on_it_either(direction: int, prec: int) -> None:
    """The bound that discards the marks is rounded, always outwards, whatever the caller does."""
    # The long one, with most of its margin paid by a funding; the short one, without it.
    level, rate = (D(94), D(".975")) if direction == 1 else (D(700), D(0))
    m = market(
        (),
        BOOKS,
        marks=[ValorMark(at(10), D(100), at(12)), ValorMark(at(40), level, at(42))],
        funding=[TasaFunding(at(10), rate, at(12))],
    )
    who = position(direction=direction)
    how = plan() if direction == 1 else plan(stop="105", target="90")

    def ask():
        return simular(who, how, m, TIEMPOS, Q, at(300), 24)

    whole = ask()
    assert whole.posicion.cerrada, "S47 | liquidated"
    for context in CALLERS:
        with caller(prec, *context):
            assert repr(ask()) == repr(whole), f"S47 | {prec}, {context}"


FIRMES = {T0 + k * MIN: CRUZADA for k in range(-1, 8)}


def _judged(paso: live.Paso, case: live.Caso, now: Mercado, known: Series) -> tuple[object, ...]:
    """All that is asked of a step: its criteria, its state resumed and what it books."""
    v = paso.vivo
    try:
        found: object = live.clasificar(paso, case, known, dict.fromkeys(paso.libros, "valida"))
    except SinClasificar as error:
        found = str(error)
    again = live.retomar(
        case,
        now,
        v.hasta,
        v.entrada,
        v.fijado,
        v.correcciones,
        v.revision,
        v.base,
        v.corregidos,
        distinta=v.distinta,
        bloqueada=v.bloqueada,
    )
    return paso, found, again, paso.retenido, paso.eventos


def _pasos(rng: random.Random, seed: int, seen: Counter) -> None:
    p, how, m, tiempos = mundo(rng, rng.random() < 0.25)
    m = replace(m, libros=(*m.libros, libro("CF", D(99), D(50), 330)))
    doubts = estados_de(rng, how, m, p.direccion)[0]
    m = sin_los_vacios(m, doubts)
    case = live.Caso(p, how, tiempos, WAIT, 24, "r-p", b_trabajo=TRABAJO)
    traps = rng.choice([*TRAPS, (*SMALL, Inexact, Rounded, FloatOperation), (Subnormal,)])
    limits = rng.choice((WIDE, (-9, 9), (0, 0)))
    who = rng.choice((1, 2, 5, 17, 40)), rng.choice(ROUNDINGS), traps, limits
    state, t = None, 1.3
    while t < 340:
        t += rng.uniform(40, 130)
        hasta = T0 + round(t, 3) * S
        last = {k: s for k, s in doubts.items() if k + 2 * MIN <= hasta}
        known = Series(FIRMES | last, dict.fromkeys(FIRMES, OK_MARK))
        now = m.conocido(hasta)

        def step(state=state, now=now, hasta=hasta, known=known) -> tuple[object, ...]:
            if state is None:
                return _judged(live.iniciar(case, now, hasta, known), case, now, known)
            return _judged(live.avanzar(state, case, now, hasta, known), case, now, known)

        a = step()
        with caller(*who):
            b = step()
        assert repr(b) == repr(a), f"S47 | {seed} at {t:.3f}, {who}"
        seen["mundos"] += len(a[0].mundos.mundos) > 1
        seen["juzgados"] += not isinstance(a[1], str)
        state = a[0].vivo


@pytest.mark.parametrize("parte", range(2))
def test_no_live_step_depends_on_it(parte: int) -> None:
    seen: Counter = Counter()
    for n in range(casos(12)):
        seed = 47_000 + 1000 * parte + n
        _pasos(random.Random(seed), seed, seen)
    assert seen["mundos"] and seen["juzgados"], f"S47 | {seen}"
