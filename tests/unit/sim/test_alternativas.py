"""The alternatives of the minutes of the windows (02 §7.2.6, §7.2.7; F5E2A-17): simulated,
bounded with a range when they share the residual state, without a bound otherwise, with the
account blocked until evidence bounds them, and the worse one booked with one correction."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from kbot.ledger.events import Correccion
from kbot.sim.alternativas import (
    MINUTE,
    _actua,
    _clases,
    _contexto,
    _firma,
    _juzgar,
    _liberaciones,
    _representantes,
    _umbrales,
    _vigentes,
    alternativas,
    con_supuestos,
)
from kbot.sim.clasificador import Criterio
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.marca import CanalPeriodico, CanalSucesos
from kbot.sim.motor import (
    Mercado,
    NivelStop,
    Plan,
    SalidaPlan,
    Simulacion,
    TasaFunding,
    ValorMark,
    simular,
)
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import estado_residual
from kbot.sim.resultado import Series, evaluar, rango
from kbot.sim.tiempos import Tiempos
from kbot.sim.ventanas import MinutoLast
from kbot.sim.vivo import Paso, avanzar, iniciar
from tests.unit.sim.test_motor import TIEMPOS, Q, at, market, op, plan, position, received
from tests.unit.sim.test_motor import run as _run
from tests.unit.sim.test_resultado import VALID, minute, series
from tests.unit.sim.test_vivo import balances, followed, ledger

HASTA = 300


def _tagged(rule: str, compute):
    """What the code under test raises is a failure of this test's rule, not a bare crash."""
    try:
        return compute()
    except AssertionError:
        raise
    except Exception as error:
        raise AssertionError(f"{rule} | it fails: {type(error).__name__}: {error}") from error


def run(*args):
    return _tagged("S28", lambda: _run(*args))


def alts(sim: Simulacion, pl: Plan, m: Mercado, s: Series, until: float = HASTA):
    return _tagged(
        "S28", lambda: alternativas(sim, position(), pl, m, TIEMPOS, Q, at(until), 24, s)
    )


def judge(sim: Simulacion, pl: Plan, m: Mercado, s: Series):
    found = alts(sim, pl, m, s)
    books = {b: "valida" for b in sim.libros} | VALID
    ev = _tagged(
        "S28",
        lambda: evaluar(sim, pl, TIEMPOS.lam, True, at(HASTA), s, books, m, alternativas=found),
    )
    return ev, found


def discrepant(minimos=("95", "95"), maximos=("100", "100")) -> MinutoLast:
    return MinutoLast("discrepante", None, minimos, maximos)


PROBABLE = MinutoLast(None, "sin_operaciones_probable")

# Long 2 at 100; the stop at 95 crossed at 20, released at 22: out at 94.5 with C2 (-11).
# C3 at 40 renews the last book, so no consumption sets two closed lines apart at the end.
STOP_BOOKS = [received("C1", 0), received("C2", 21, bid="94.5"), received("C3", 40)]
STOP_OPS = [op(1, 10, "96"), op(2, 20, "95")]


def test_a_discrepancy_that_crosses_nothing_is_partial_with_a_degenerate_range() -> None:
    m = market(STOP_OPS, STOP_BOOKS)
    sim = run(position(), plan(), m)
    s = series({minute(0): discrepant(maximos=("101", "102"))})
    ev, found = judge(sim, plan(), m, s)
    assert [(a.motivo, a.acotada, a.mejor) for a in found] == [("objetivo", True, None)], (
        "S28 | one alternative, degenerate"
    )
    assert ev.criterios.f2v is Criterio.PARCIAL, "S28 | an alternative, bounded"
    assert ev.rango == (D(-11), D(-11)), "S28 | nothing changes: a degenerate range"


def test_another_result_with_the_same_residual_state_is_partial_with_its_range() -> None:
    m = market(STOP_OPS, STOP_BOOKS)
    sim = run(position(), plan(), m)
    # The other version reaches 111: the target could have sold both at 110 in that minute.
    s = series({minute(0): discrepant(maximos=("101", "111"))})
    ev, found = judge(sim, plan(), m, s)
    assert len(found) == 1, "S28 | one alternative"
    (a,) = found
    assert a.acotada and (a.mejor, a.peor) == (D(20), D(-11)) and a.linea is None, (
        "S28 | bounded, not worse"
    )
    assert ev.criterios.f2v is Criterio.PARCIAL, "S28 | partial"
    assert ev.rango == (D(20), D(-11)), "S28 | the best of the alternative, the worst booked"


def test_another_residual_state_has_no_bound_and_fails() -> None:
    # The target sells at 150; a minute before, no operations, probably: the stop could have
    # acted then, and the book it consumed is still the last one at the end.
    m = market([op(1, 10, "96"), op(2, 150, "111")], [received("C1", 0)])
    sim = run(position(), plan(), m)
    assert sim.posicion.res == D(20), "S28 | the target sells both"
    s = series({minute(1): PROBABLE})
    stops = [a for a in alts(sim, plan(), m, s) if a.motivo == "stop"]
    assert stops, "S28 | the stop has an alternative"
    stop = stops[0]
    assert not stop.acotada, "S28 | the stop's alternative leaves another residual state"
    ev, _ = judge(sim, plan(), m, s)
    assert ev.criterios.f2v is Criterio.FALLA and ev.rango is None, "S28 | no range"


def test_an_alternative_without_its_book_has_no_result_and_no_bound() -> None:
    # No proof of life after 30 s: in minute 1, the attempt of the stop finds no book.
    m = market([op(1, 10, "96"), op(2, 150, "111")], [received("C1", 0)], proofs=[at(0)])
    sim = run(position(), plan(), m)
    s = series({minute(1): PROBABLE})
    stops = [a for a in alts(sim, plan(), m, s) if a.motivo == "stop"]
    assert stops, "S28 | the stop has an alternative"
    stop = stops[0]
    assert not stop.acotada, "S28 | the stop waits for a book that does not come"


def test_an_alternative_not_simulated_fails() -> None:
    m = market(STOP_OPS, STOP_BOOKS)
    sim = run(position(), plan(), m)
    s = series({minute(0): discrepant(maximos=("101", "111"))})
    books = VALID | {"C2": "valida"}
    ev = _tagged("S28", lambda: evaluar(sim, plan(), TIEMPOS.lam, True, at(HASTA), s, books, m))
    assert ev.criterios.f2v is Criterio.FALLA, "S28 | never partial without simulating it"


# Long 2 at 100 with a bad book at 5 (bid 90): a crossing in minute 0 before 21 exits at 90.
WORSE_BOOKS = [
    received("C1", 0),
    received("C0", 5, bid="90"),
    received("C2", 21, bid="94.5"),
    received("C3", 40),
]


def _first(m: Mercado, s: Series, until: float) -> Paso:
    return _tagged("S28", lambda: iniciar(position(), plan(), m, TIEMPOS, Q, at(until), 24, s))


def _step(paso: Paso, m: Mercado, s: Series, until: float) -> Paso:
    return _tagged(
        "S28",
        lambda: avanzar(paso.vivo, position(), plan(), m, TIEMPOS, Q, at(until), 24, "r-p", s),
    )


def test_a_worse_bounded_alternative_is_booked_with_one_correction() -> None:
    m = market(STOP_OPS, WORSE_BOOKS)
    s = series({minute(0): discrepant(minimos=("95", "94"))})
    sim = run(position(), plan(), m)
    discard, crossing = (a for a in alts(sim, plan(), m, s) if a.motivo == "stop")
    assert crossing.acotada and crossing.mejor is None, "S28 | both versions cross: no change"
    assert discard.acotada and discard.linea is not None, "S28 | a crossing before 21 s"
    assert (discard.mejor, discard.peor) == (D(-2), D(-20)), "S28 | out at 99, or at 90"
    one = _first(m, s, 30)
    assert one.vivo.bloqueada, "S28 | at 30 the book consumed is still the last: no bound"
    two = _step(one, m, s, 45)
    assert two.revision is not None and two.revision.desenlace == "corregida", "S28 | a correction"
    assert len([e for e in two.eventos if isinstance(e, Correccion)]) == 1, "S28 | one"
    assert two.vivo.linea.posicion.res == D(-20) and not two.vivo.bloqueada, (
        "S28 | out at 90, unblocked"
    )
    p = position()
    assert balances(ledger(p, one, two)) == balances(followed(two)), "S24 | booked = followed"
    three = _step(two, m, s, 60)
    assert three.revision is None and three.eventos == () and not three.vivo.bloqueada, (
        "S28 | applied once"
    )


def test_the_block_ends_when_the_evidence_removes_the_alternative() -> None:
    m = market([op(1, 10, "96"), op(2, 150, "111")], [received("C1", 0)])
    one = _first(m, series({minute(1): PROBABLE}), 200)
    assert one.vivo.bloqueada, "S28 | an alternative without a bound blocks the account"
    two = _step(one, m, series({minute(1): PROBABLE}), 210)
    assert two.vivo.bloqueada, "S28 | still without its evidence"
    three = _step(two, m, series(), 220)
    assert not three.vivo.bloqueada and three.revision is None, "S28 | the evidence arrives"


# F5E2A-17: an entry decided at 40 leaves the target active at 40.9; a crossing at 50 gives
# +20. A stop crossed late in the minute meets the funding of 01:15 in its component.
TARGET_PLAN = replace(plan(), t_d=at(40))
TARGET_MARKET = market(
    [op(1, 80, "95")], [received("C1", 0), received("C2", 81, bid="94.5"), received("FRESH", 100)]
)
FUNDING_MARKET = market(
    [op(1, 140, "111")],
    [received("C1", 0), received("FRESH", 200)],
    marks=[ValorMark(at(75), D(100), at(77))],
    funding=[TasaFunding(at(75), D(".001"))],
)
# The same with the funding of a T_k just after the minute (the order of the target with it
# changes at 59 s), and with proofs of life every 5 s from 2.5 s and a mark at 30 s (no other
# cut near the change of minute of the attempt, nor near the mark).
TARGET_FUNDING = replace(
    TARGET_MARKET,
    marks=(ValorMark(at(62), D(100), at(64)),),
    funding=(TasaFunding(at(62), D(".001")),),
)
SPARSE_MARKET = replace(
    FUNDING_MARKET,
    pruebas_libro=(at(0), *(at(2.5 + 5 * k) for k in range(60))),
    marks=(ValorMark(at(30), D(100), at(32)), *FUNDING_MARKET.marks),
)
# The third review (F5E2A-17): a stop crossed at 54 s is triggered at 56. The target at 55 s
# released at 55 is known closed before it (+20); released at 57, the stop triggers (-2).
CONFIRM_MARKET = market([op(1, 54, "95")], [received("C1", 0), received("FRESH", 100)])
# A mark every 70 s holds W back: a version at 10 s received at 11 is released at 70, and
# its exit meets the book of 70 (bid 80).
MARK_MARKET = replace(
    market(
        [op(1, 140, "111")],
        [received("C1", 0), received("BAD", 70, bid="80"), received("FRESH", 200)],
        marks=[ValorMark(at(70), D(100), at(72)), ValorMark(at(140), D(100), at(142))],
    ),
    canales=(
        CanalSucesos("last", tuple(at(k) for k in range(301))),
        CanalPeriodico("mark", ((at(0), at(0)), (at(70), at(70)), (at(140), at(140)))),
    ),
)
# The last without proofs of life from 30.25 s to 90 s: received, the version is one
# (released at tau + L, or with the mark every 5 s); without it, the proof of 30.25 s or of
# 90 s releases it. A book at 31 s (bid 85) splits the exits released around it, and a mark
# at 31 s the releases.
LAST_GAP_MARKET = replace(
    MARK_MARKET,
    marks=(ValorMark(at(31), D(100), at(33)), *MARK_MARKET.marks),
    libros=(
        received("C1", 0),
        received("LOW", 31, bid="85"),
        received("BAD", 70, bid="80"),
        received("FRESH", 200),
    ),
    canales=(
        CanalSucesos("last", (at(0), at(30.25), *(at(k) for k in range(90, 301)))),
        CanalPeriodico("mark", tuple((at(k), at(k)) for k in range(0, 301, 5))),
    ),
)
# The same with proofs of the books only at 0-2 s, 70 s and 200 s, and a mark at 50 s: with V
# under L, the receptions of most versions fall in one class.
SPARSE_LAST_MARKET = replace(
    LAST_GAP_MARKET,
    libros=(received("C1", 0), received("BAD", 70, bid="80"), received("FRESH", 200)),
    pruebas_libro=(at(0), at(1), at(2), at(70), at(200)),
    marks=(ValorMark(at(50), D(100), at(52)), *MARK_MARKET.marks),
)
# A mark that reaches the minute only at 250 s (its first half) and at 500 s, beyond the
# minute and its margin: the exits of the versions come before the funding of 400 s or after
# it. The line, without a stop, stays open: no bound.
LATE_MARK_MARKET = replace(
    market(
        [],
        [received("C1", 0), received("FRESH", 200)],
        proofs=[at(k) for k in range(601)],
        marks=[ValorMark(at(400), D(100), at(402))],
        funding=[TasaFunding(at(400), D(".001"))],
    ),
    canales=(
        CanalSucesos("last", tuple(at(k) for k in range(601))),
        CanalPeriodico("mark", ((at(0), at(0)), (at(30), at(250)), (at(60), at(500)))),
    ),
)
TARGET_STATE = discrepant(("96", "96"), ("100", "111"))
STOP_STATE = discrepant(("96", "94"), ("100", "100"))
# The bridge (F5E4A-03): the stop at 95 with a level of 98 from 20.25 s, fresh for 3.5 s (instants
# that no other cut meets), and books of 96 from 19 s
# and of 94 from 25 s; and a cierre consumed at 30 s against the stop. The old signature gave
# 21 s and 26 s one signature, with -8 and -12.
LEVEL_PLAN = replace(
    plan(target=None),
    stops=(NivelStop(at(20.25), D("98")),),
    frescura=timedelta(seconds=3.5),
)
LEVEL_MARKET = market(
    [op(1, 200, "90")],  # the line closes by the stop later: both closed, one residual state
    [received("C1", 0), received("C2", 19, bid="96"), received("C3", 25, bid="94")],
)
LEVEL_STATE = discrepant(("99", "97"), ("100", "100"))
# With one book after the entry, every version and the line end on it: one residual state. The
# level at 40.25 s has no other cut while its last is fresh, from 36.75 s.
LATE_LEVEL_PLAN = replace(LEVEL_PLAN, stops=(NivelStop(at(40.25), D("98")),))
LEVEL_ONE_BOOK = market([op(1, 200, "90")], [received("C1", 0), received("C2", 19, bid="96")])
CIERRE_PLAN = replace(plan(), salidas=(SalidaPlan("x1", at(30), "tiempo", D("2")),))
CASES = [
    ("objetivo", TARGET_PLAN, TARGET_MARKET, TARGET_STATE, 200, "111", True),
    ("objetivo_funding", TARGET_PLAN, TARGET_FUNDING, TARGET_STATE, 200, "111", True),
    ("objetivo_confirmacion", plan(), CONFIRM_MARKET, TARGET_STATE, 200, "111", True),
    ("stop", plan(), FUNDING_MARKET, STOP_STATE, HASTA, "94", True),
    ("stop_pruebas", plan(), SPARSE_MARKET, STOP_STATE, HASTA, "94", True),
    ("stop_marca", plan(), MARK_MARKET, STOP_STATE, HASTA, "94", True),
    ("stop_last_sin_pruebas", plan(), LAST_GAP_MARKET, STOP_STATE, HASTA, "94", True),
    ("stop_marca_tardia", plan(), LATE_MARK_MARKET, STOP_STATE, 600, "94", False),
    ("stop_nivel", LEVEL_PLAN, LEVEL_MARKET, LEVEL_STATE, HASTA, "97", False),
    ("stop_nivel_un_libro", LATE_LEVEL_PLAN, LEVEL_ONE_BOOK, LEVEL_STATE, HASTA, "97", True),
    ("stop_cierre", CIERRE_PLAN, FUNDING_MARKET, STOP_STATE, HASTA, "94", True),
]


def _replay(
    pl: Plan,
    m: Mercado,
    tau: float,
    released: float,
    price: str,
    until: float,
    received: float | None = None,
):
    extra = _op(tau, released, price, received)
    return run(position(), pl, replace(m, operaciones=(*m.operaciones, extra)), until)


def _key(sim: Simulacion, m: Mercado, until: float, extra: Operacion) -> tuple:
    """What two operations with the same signature share (F5E2A-20): the result, the range,
    the bound and the result pending, whether the position closes and whether the operation
    acts itself; and the residual state (with the memories and the live orders while open),
    unless the operation acts itself and the position stays open: then it keeps the
    instants of the operation, and the version has no bound."""
    vigentes = _vigentes(m, at(until))
    own = _tagged("S28", lambda: _actua(sim, frozenset({extra})))
    open_own = own and not sim.posicion.cerrada
    return (
        sim.posicion.res,
        rango(sim),
        sim.sin_cota,
        sim.suspenso,
        sim.posicion.cerrada,
        own,
        None if open_own else estado_residual(sim.posicion, vigentes),
    )


def _sample(
    rng: random.Random, m: Mercado, until: float, tiempos: Tiempos = TIEMPOS
) -> tuple[float, float, float] | None:
    """A version at a random instant of the minute, received at it or up to L later, with
    one of its releases (``_liberaciones``); None if it is not known by ``until``."""
    tau = rng.randrange(60_000_000) / 1_000_000
    span = tiempos.L // timedelta(microseconds=1)
    received = tau + rng.randrange(span + 1) / 1_000_000
    releases = _tagged("S28", lambda: _liberaciones(at(tau), at(received), m, tiempos))
    if not releases:
        return None
    released = (rng.choice(releases) - at(0)).total_seconds()
    return (tau, released, received) if released <= until else None


def test_the_range_covers_every_instant_of_the_minute() -> None:
    """The target after its activation, and the stop with another order against the funding:
    both outside the single instant that stood for the minute before (F5E2A-17)."""
    base = run(position(), TARGET_PLAN, TARGET_MARKET, 200)
    a = _one(alts(base, TARGET_PLAN, TARGET_MARKET, series({minute(0): TARGET_STATE}), 200))
    later = _replay(TARGET_PLAN, TARGET_MARKET, 50, 50, "111", 200)
    assert later.posicion.res == D(20), "S28 | a crossing after the activation"
    assert a.acotada and a.mejor is not None and a.mejor >= D(20), "S28 | it is in the range"
    base = run(position(), plan(), FUNDING_MARKET, HASTA)
    a = _one(alts(base, plan(), FUNDING_MARKET, series({minute(0): STOP_STATE})))
    late = _replay(plan(), FUNDING_MARKET, 59.9, 59.9, "94", HASTA)
    assert late.posicion.res == D("-2.2"), "S28 | a stop that meets the funding"
    assert a.acotada and a.peor is not None and a.peor <= D("-2.2"), "S28 | it is in the range"


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_any_operation_of_the_minute_is_in_the_range_and_its_signature_says_its_line(
    case,
) -> None:
    """Operations at random instants of the minute, received at them or up to L later and
    released as the channels release them: each line is in the range of the alternative, and
    two with the same signature give the same line, its residual state and its orders."""
    motivo, pl, m, state, until, price, acotada = case
    base = run(position(), pl, m, until)
    a = _one(alts(base, pl, m, series({minute(0): state}), until))
    assert a.acotada == acotada, f"S28 | bounded: {acotada}"
    assert not acotada or (a.mejor is not None and a.peor is not None), "S28 | its range"
    ctx = _tagged("S28", lambda: _contexto(minute(0), base, pl, m, TIEMPOS, Q, at(until)))
    rng = random.Random(f"F5E2A-17:{motivo}")
    lines: dict[tuple, tuple] = {}
    for _ in range(30):
        sample = _sample(rng, m, until)
        if sample is None:
            continue
        tau, released, received = sample
        sim = _replay(pl, m, tau, released, price, until, received)
        res = sim.posicion.res
        if a.peor is not None and a.mejor is not None:
            assert a.peor <= res <= a.mejor, f"S28 | {sample}: {res} out of the range"
        extra = _op(tau, released, price, received)
        firma = _tagged("S28", lambda extra=extra: _firma(ctx, extra))
        key = _key(sim, m, until, extra)
        assert lines.setdefault(firma, key) == key, f"S28 | {sample}: same signature"


def _one(found):
    assert len(found) == 1, f"S28 | one alternative of the minute, not {len(found)}"
    return found[0]


def _op(tau: float, released: float, price: str, received: float | None = None) -> Operacion:
    got = at(received if received is not None else released)
    return Operacion(at(tau), D(price), -1, got, at(released))


def _ctx(base: Simulacion, pl: Plan, m: Mercado, until: float):
    return _tagged("S28", lambda: _contexto(minute(0), base, pl, m, TIEMPOS, Q, at(until)))


def _sig(ctx, tau: float, released: float, price: str, received: float | None = None) -> tuple:
    return _tagged("S28", lambda: _firma(ctx, _op(tau, released, price, received)))


def test_another_line_has_another_signature() -> None:
    """The target before or after the change of minute against the funding of 01:02, and the
    attempt of the stop before or after 59 s against the funding of 01:15 (F5E2A-17)."""
    for pl, m, until, price, one, two in (
        (TARGET_PLAN, TARGET_FUNDING, 200, "111", 45, 59.5),
        (plan(), SPARSE_MARKET, HASTA, "94", 58.6, 58.8),
    ):
        base = run(position(), pl, m, until)
        ctx = _ctx(base, pl, m, until)
        a = _replay(pl, m, one, one, price, until).posicion.res
        b = _replay(pl, m, two, two, price, until).posicion.res
        assert a != b, f"S28 | {one} and {two} give two lines"
        assert _sig(ctx, one, one, price) != _sig(ctx, two, two, price), (
            f"S28 | {one} and {two}: two signatures"
        )


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_every_operation_of_the_minute_has_a_representative_with_its_signature(case) -> None:
    """Whatever instant of the minute, reception up to L later and release by the channels:
    its signature is that of one of the operations simulated (F5E2A-17)."""
    motivo, pl, m, _, until, price, _ = case
    base = run(position(), pl, m, until)
    ctx = _tagged("S28", lambda: _contexto(minute(0), base, pl, m, TIEMPOS, Q, at(until)))
    reps = _tagged(
        "S28",
        lambda: _representantes(minute(0), D(price), base, pl, m, TIEMPOS, Q, at(until)),
    )
    assert reps is not None, "S28 | bounded"
    firmas = {_firma(ctx, r) for r in reps}
    rng = random.Random(f"F5E2A-17:firmas:{motivo}")
    for _ in range(2000):
        sample = _sample(rng, m, until)
        if sample is None:
            continue
        tau, released, received = sample
        assert _sig(ctx, tau, released, price, received) in firmas, (
            f"S28 | {sample}: a signature without its representative"
        )


def test_the_confirmation_of_the_target_against_the_trigger_is_in_its_signature() -> None:
    """The third review (F5E2A-17): the target at 55 s released at 55 or at 57, against a
    stop triggered at 56. Two lines, two signatures, and both in the range."""
    base = run(position(), plan(), CONFIRM_MARKET, 200)
    ctx = _ctx(base, plan(), CONFIRM_MARKET, 200)
    known = _replay(plan(), CONFIRM_MARKET, 55, 55, "111", 200)
    late = _replay(plan(), CONFIRM_MARKET, 55, 57, "111", 200)
    assert known.posicion.res != late.posicion.res, "S28 | two lines"
    own = frozenset({_op(55, 55, "111")})
    assert _tagged("S28", lambda: _actua(known, own)), "S28 | the target of its own executes"
    assert _sig(ctx, 55, 55, "111") != _sig(ctx, 55, 57, "111"), "S28 | two signatures"
    # Released before the trigger both, confirmed before it (55.4 + c) or after it (55.8 + c).
    before = _replay(plan(), CONFIRM_MARKET, 55, 55.4, "111", 200)
    after = _replay(plan(), CONFIRM_MARKET, 55, 55.8, "111", 200)
    assert before.posicion.res != after.posicion.res, "S28 | the confirmation, two lines"
    assert _sig(ctx, 55, 55.4, "111") != _sig(ctx, 55, 55.8, "111"), (
        "S28 | the confirmation, two signatures"
    )
    a = _one(alts(base, plan(), CONFIRM_MARKET, series({minute(0): TARGET_STATE}), 200))
    both = (known.posicion.res, late.posicion.res)
    assert a.acotada and a.peor is not None and a.mejor is not None, "S28 | bounded"
    assert a.peor <= min(both) and max(both) <= a.mejor, f"S28 | {both} in the range"


def test_a_version_is_released_when_the_channels_release_it() -> None:
    """The third review (F5E2A-17): a version at 10 s received at 11 is released when the
    mark reaches it, at 70 s, not by 12; its exit meets the book of 70, and the alternative
    reaches it."""
    releases = _tagged("S28", lambda: _liberaciones(at(10), at(11), MARK_MARKET, TIEMPOS))
    assert releases == (at(70),), f"S28 | released by the mark: {releases}"
    base = run(position(), plan(), MARK_MARKET, HASTA)
    late = _replay(plan(), MARK_MARKET, 10, 70, "94", HASTA, received=11)
    a = _one(alts(base, plan(), MARK_MARKET, series({minute(0): STOP_STATE})))
    assert a.acotada and a.peor is not None, "S28 | bounded"
    assert a.peor <= late.posicion.res, f"S28 | {late.posicion.res} in the range"


def test_its_own_reception_is_a_proof_of_life_of_the_last() -> None:
    """Without proofs of the last from 30 s to 90 s, a version at 40 s received at 41 is
    released at 42 if its reception is the proof, at 90 with the channel as recorded: both
    are covered (F5E2A-17)."""
    releases = _tagged("S28", lambda: _liberaciones(at(40), at(41), LAST_GAP_MARKET, TIEMPOS))
    assert releases == (at(42), at(90)), f"S28 | both releases: {releases}"


def test_with_v_under_l_the_latest_reception_of_a_class_stands_for_it() -> None:
    """With V under L, the reception of a version keeps the last alive at tau + L only from
    tau + L - V: the operation of each class is received as late as the class allows, and
    every version still has its signature among them (F5E2A-17)."""
    tiempos = replace(TIEMPOS, V=timedelta(seconds=1))
    m = SPARSE_LAST_MARKET
    early = _tagged("S28", lambda: _liberaciones(at(40), at(40.5), m, tiempos))
    late = _tagged("S28", lambda: _liberaciones(at(40), at(41.5), m, tiempos))
    assert (early, late) == ((at(90),), (at(42), at(90))), f"S28 | {early}, {late}"
    pl, price = plan(), D("94")
    base = _tagged("S28", lambda: simular(position(), pl, m, tiempos, Q, at(HASTA), 24))
    ctx = _tagged("S28", lambda: _contexto(minute(0), base, pl, m, tiempos, Q, at(HASTA)))
    reps = _tagged(
        "S28", lambda: _representantes(minute(0), price, base, pl, m, tiempos, Q, at(HASTA))
    )
    assert reps is not None, "S28 | bounded"
    firmas = {_firma(ctx, r) for r in reps}
    rng = random.Random("F5E2A-17:V<L")
    for _ in range(2000):
        sample = _sample(rng, m, HASTA, tiempos)
        if sample is None:
            continue
        tau, released, received = sample
        extra = _op(tau, released, "94", received)
        assert _tagged("S28", lambda extra=extra: _firma(ctx, extra)) in firmas, (
            f"S28 | {sample}: a signature without its representative"
        )


V_UNDER_L = replace(TIEMPOS, V=timedelta(seconds=1))
CHANNELS = [
    ("marca", MARK_MARKET, TIEMPOS, HASTA),
    ("last_sin_pruebas", LAST_GAP_MARKET, TIEMPOS, HASTA),
    ("marca_tardia", LATE_MARK_MARKET, TIEMPOS, 600),
    ("v_bajo_l", SPARSE_LAST_MARKET, V_UNDER_L, HASTA),
]


@pytest.mark.parametrize("case", CHANNELS, ids=[c[0] for c in CHANNELS])
def test_in_each_class_of_the_instant_the_release_keeps_its_form(case) -> None:
    """Received L after its instant, a version is released at that instant plus L or at a
    fixed instant, the same in each class of the instant (``_umbrales``, F5E2A-17)."""
    _, m, tiempos, until = case
    pl = plan()
    base = _tagged("S28", lambda: simular(position(), pl, m, tiempos, Q, at(until), 24))
    cortes, _ = _tagged("S28", lambda: _umbrales(minute(0), base, pl, m, tiempos, Q, at(until)))
    taus = _clases(minute(0), minute(0) + MINUTE - timedelta(microseconds=1), cortes)

    def form(tau):
        got = _tagged("S28", lambda: _liberaciones(tau, tau + tiempos.L, m, tiempos))
        return tuple("L" if r == tau + tiempos.L else r for r in got)

    rng = random.Random(f"F5E2A-17:forma:{case[0]}")
    for _ in range(2000):
        tau = minute(0) + timedelta(microseconds=rng.randrange(60_000_000))
        lo, _ = next(c for c in taus if c[0] <= tau <= c[1])
        assert form(tau) == form(lo), f"S28 | {tau}: {form(tau)}, its class {form(lo)}"


def test_the_operation_of_each_pair_is_received_as_late_as_the_pair_allows() -> None:
    """With V under L, its own proof of life covers tau + L only from tau + L - V: each
    operation simulated is received L after its instant or at the end of its class of
    reception (F5E2A-17)."""
    m, tiempos, pl = SPARSE_LAST_MARKET, V_UNDER_L, plan()
    base = _tagged("S28", lambda: simular(position(), pl, m, tiempos, Q, at(HASTA), 24))
    _, cortes = _tagged("S28", lambda: _umbrales(minute(0), base, pl, m, tiempos, Q, at(HASTA)))
    last = minute(0) + MINUTE - timedelta(microseconds=1)
    recs = _clases(minute(0), last + tiempos.L, cortes)
    reps = _tagged(
        "S28", lambda: _representantes(minute(0), D("94"), base, pl, m, tiempos, Q, at(HASTA))
    )
    assert reps, "S28 | bounded"
    for op_ in reps:
        got = op_.disponible_en
        end = next(hi for lo, hi in recs if lo <= got <= hi)
        assert got in (op_.tau + tiempos.L, end), f"S28 | {op_}: received before the end"


# The fourth review (F5E2A-20): two contracts, a book with one at the bid and none after it.
PARTIAL_MARKET = market(
    [],
    [LibroRecibido(Libro("PART", (Nivel(D(99), D(1)),), (Nivel(D(100), D(50)),)), at(0), True)],
)
NO_TARGET = plan(target=None)


def test_a_partial_exit_of_its_own_keeps_its_instants_and_has_no_bound() -> None:
    """The stop crossed at 20 s and released at 22, or at 21 and released at 23: one
    signature, one contract still open, each with its own trigger and its own order since
    its attempt; the same result, and no bound (F5E2A-20)."""
    m, until = PARTIAL_MARKET, 100
    base = run(position(), NO_TARGET, m, until)
    ctx = _ctx(base, NO_TARGET, m, until)
    one = _replay(NO_TARGET, m, 20, 22, "94", until)
    two = _replay(NO_TARGET, m, 21, 23, "94", until)
    assert _sig(ctx, 20, 22, "94") == _sig(ctx, 21, 23, "94"), "S28 | one signature"
    assert not one.posicion.cerrada and not two.posicion.cerrada, "S28 | a contract open"
    vigentes = _vigentes(m, at(until))
    assert estado_residual(one.posicion, vigentes) != estado_residual(two.posicion, vigentes), (
        "S28 | each keeps its own instants"
    )
    assert _key(one, m, until, _op(20, 22, "94")) == _key(two, m, until, _op(21, 23, "94")), (
        "S28 | what the signature keeps"
    )
    a = _one(alts(base, NO_TARGET, m, series({minute(0): STOP_STATE}), until))
    assert not a.acotada, "S28 | no bound"


def test_a_version_of_its_own_left_open_has_no_bound_even_with_the_residual_of_the_line() -> None:
    """The line exits half with the stop crossed at 20 s and released at 22; a version at
    the same instants triggers it first (its sequence) and leaves the same residual state.
    Its operation acts itself and the position stays open: no bound (F5E2A-20)."""
    m, until = replace(PARTIAL_MARKET, operaciones=(op(1, 20, "94"),)), 100
    base = run(position(), NO_TARGET, m, until)
    version = frozenset({_op(20, 22, "94")})
    alt = run(position(), NO_TARGET, con_supuestos(m, version, frozenset()), until)
    vigentes = _vigentes(m, at(until))
    assert _tagged("S28", lambda: _actua(alt, version)), "S28 | its operation triggers"
    assert not alt.posicion.cerrada, "S28 | a contract open"
    assert estado_residual(alt.posicion, vigentes) == estado_residual(base.posicion, vigentes), (
        "S28 | the residual state of the line"
    )
    found = _tagged(
        "S28",
        lambda: _juzgar(
            minute(0),
            "stop",
            base,
            [(version, frozenset())],
            vigentes,
            lambda mk: _run(position(), NO_TARGET, mk, until),
            m,
        ),
    )
    assert not found.acotada, "S28 | no bound"


def test_the_cuts_meet_the_consumptions_of_the_bridge() -> None:
    """The level of 40.25 s, its fresh edge of 36.75 s, and the cierre of 30 s with its t_x:
    with proofs of life every few seconds other cuts fall near them, so the reduction does not
    show a missing one; the cuts themselves do (F5E4A-03)."""
    base = run(position(), LATE_LEVEL_PLAN, LEVEL_ONE_BOOK, HASTA)
    tau, rec = _tagged(
        "S28",
        lambda: _umbrales(minute(0), base, LATE_LEVEL_PLAN, LEVEL_ONE_BOOK, TIEMPOS, Q, at(HASTA)),
    )
    assert {at(40.25), at(36.75)} <= tau and at(40.25) in rec, (
        "S28 | the consumption of the level and the freshness of its last"
    )
    base = run(position(), CIERRE_PLAN, FUNDING_MARKET, HASTA)
    tau, rec = _tagged(
        "S28",
        lambda: _umbrales(minute(0), base, CIERRE_PLAN, FUNDING_MARKET, TIEMPOS, Q, at(HASTA)),
    )
    assert {at(30), at(30.2)} <= tau and {at(30), at(30.2)} <= rec, (
        "S28 | the cierre at its tau_c and its t_x"
    )


# F5E4A-03 (residual): the crossing is judged against the level that triggered the line, not the
# last one in force at that instant. Long 2 at 100, out by C2 at 99 (-2); the other version of the
# minute does not cross that level and leaves by the later crossing at 200 on C3 (-20).
LATER_BOOKS = [received("C1", 0), received("C2", 21), received("C3", 201, bid="90")]


def _crossing_case(stops, fresh: float, first: str, other: str, level: str) -> None:
    pl = replace(plan(target=None), stops=stops, frescura=timedelta(seconds=fresh))
    tau = 18 if fresh <= 1 else 17.9
    m = market([op(1, tau, first), op(2, 200, "90")], LATER_BOOKS)
    sim = run(position(), pl, m)
    assert sim.disparo is not None and sim.disparo.nivel == D(level), "S28 | the trigger's level"
    assert sim.posicion.res == D(-2), "S28 | the line leaves at 99"
    s = series({minute(0): discrepant((first, other), ("100", "100"))})
    stops_found = [a for a in alts(sim, pl, m, s) if a.motivo == "stop"]
    assert any(
        not a.acotada or (a.mejor is not None and a.peor is not None and a.peor <= D(-20))
        for a in stops_found
    ), "S28 | the other version (-20, another book) is in the range or has no bound"


def test_the_crossing_is_judged_by_the_level_that_triggered() -> None:
    # 94 released at 20 s triggers the stop of 95; the level of 98 consumed then finds a last
    # 2 s old (fresh 1 s). The other version, 96, crosses neither.
    _crossing_case((NivelStop(at(20), D("98")),), 1, "94", "96", "95")


def test_the_crossing_by_the_first_of_two_levels_of_one_reading() -> None:
    # 95.5, fresh, triggers the first level of the reading, 96; the other version, 97, does not
    # cross it (it would cross the second, 98, in force at that instant).
    stops = (NivelStop(at(20), D("96")), NivelStop(at(20), D("98")))
    _crossing_case(stops, 3, "95.5", "97", "96")
