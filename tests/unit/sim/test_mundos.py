"""The joint worlds of several doubtful minutes (02 §7.2.12, point 12; S44, F5E2C-05), what an
operation that was not received can change without crossing anything (S44, F5E2C-07), and the books
that a result, its bound and its range rest on (S45, F5E2C-06)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from kbot.sim import alternativas
from kbot.sim.alternativas import Mundos, mundos, peor_rama
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.marca import CanalSucesos, Hueco
from kbot.sim.motor import (
    Mercado,
    NivelStop,
    Plan,
    SalidaPlan,
    Simulacion,
    TasaFunding,
    ValorMark,
    Variante,
    simular,
)
from kbot.sim.orden import compite_hasta
from kbot.sim.ordenes import Operacion
from kbot.sim.resultado import Evaluacion, Series, evaluar, f3, libros_de, rango, ventanas
from kbot.sim.tiempos import Tiempos
from kbot.sim.ventanas import Criterio, MinutoLast, MinutoMark, SinClasificar, Uso
from kbot.sim.vivo import Paso, Vivo, avanzar, clasificar, iniciar, retomar
from tests.unit.sim.test_alternativas import PROBABLE, STOP_OPS, _tagged, discrepant
from tests.unit.sim.test_motor import (
    TIEMPOS,
    Q,
    S,
    at,
    market,
    op,
    plan,
    position,
    received,
    vela,
)
from tests.unit.sim.test_resultado import minute, series
from tests.unit.sim.test_vivo import caso

TARGET = discrepant(maximos=("101", "111"))  # the target at 110 may have been crossed
STOP = discrepant(minimos=("96", "94"))  # and the stop at 95
# The stop, with a level of 98 from 70 s, which looks at a last of 60 s at most.
LEVEL = replace(plan(), stops=(NivelStop(at(70), D("98")),), frescura=60 * S)


def worlds(
    m: Mercado, s: Series, until: float = 300, pl: Plan | None = None, tiempos: Tiempos = TIEMPOS
) -> Mundos:
    return _tagged("S44", lambda: mundos(position(), pl or plan(), m, tiempos, Q, at(until), 24, s))


def line(m: Mercado, until: float = 300, pl: Plan | None = None) -> Simulacion:
    """The line of the worst branches of a market as it is."""
    return _tagged(
        "S44",
        lambda: peor_rama(
            lambda e: simular(position(), pl or plan(), m, TIEMPOS, Q, at(until), 24, e)
        ),
    )


def ends(found: Mundos) -> set[tuple[int, D]]:
    """How many versions each world takes, and where it ends."""
    return {(len(w.versiones), w.linea.posicion.res) for w in found.mundos}


def extra(tau: float, price: str, seq: int = -9) -> Operacion:
    return Operacion(at(tau), D(price), seq, at(tau), at(tau + 2))


def with_ops(m: Mercado, *more: Operacion) -> Mercado:
    ops = sorted((*m.operaciones, *more), key=lambda o: (o.tau, o.secuencia))
    return replace(m, operaciones=tuple(ops))


def judged(
    found: Mundos, s: Series, books: dict[str, str | None], pl: Plan | None = None
) -> Evaluacion:
    """The criteria of the replay: what is followed, with its market."""
    w = found.peor
    given = (w.linea, pl or plan(), TIEMPOS, True, at(300), s, books, w.mercado)
    try:
        return evaluar(*given, mundos=found)
    except SinClasificar:
        raise
    except Exception as error:
        raise AssertionError(f"S45 | it fails: {type(error).__name__}: {error}") from error


def waits(rule: str, compute) -> None:
    try:
        got = compute()
    except SinClasificar:
        return
    raise AssertionError(f"{rule} | classified without the state of everything: {got}")


# the range of several minutes ----------------------------------------------------------------

# Long 2 at 100, out by the stop of 150 at 94.5 (-11). Minutes 0 and 1 may have crossed the target,
# with an operation that did not arrive: +20 in either, once.
TWO_MINUTES = market(
    [op(1, 10, "96"), op(4, 150, "95")],
    [received("C1", 0), received("C2", 151, bid="94.5"), received("C3", 190)],
)


def test_two_doubtful_minutes_of_one_target_are_not_added() -> None:
    s = series({minute(0): TARGET, minute(1): TARGET})
    found = worlds(TWO_MINUTES, s)
    assert found.acotados and found.rango == (D(20), D(-11)), (
        f"S44 | the target is sold once: {found.rango}, {found.falta}"
    )
    # The four joint realities, written by hand: none is out of the range, and both ends are one.
    first, second = extra(30, "111"), extra(90, "111", -8)
    real = [
        line(with_ops(TWO_MINUTES, *ops)).posicion.res
        for ops in ((), (first,), (second,), (first, second))
    ]
    assert real == [D(-11), D(20), D(20), D(20)], f"S44 | the joint realities: {real}"
    ev = judged(found, s, dict.fromkeys(("C1", "C2", "C3"), "valida"))
    assert ev.criterios.f2v is Criterio.PARCIAL and ev.rango == (D(20), D(-11)), (
        f"S44 | the range of the result: {ev.criterios.f2v}, {ev.rango}"
    )


def test_in_live_mode_the_range_is_the_same() -> None:
    s = series({minute(0): TARGET, minute(1): TARGET})
    case = caso(position(), plan())
    steps = _tagged("S44", lambda: _live(case, TWO_MINUTES, (100, 200, 300), s))
    assert steps[0].vivo.bloqueada, "S44 | with the position open, the target may have closed it"
    last = steps[-1]
    assert last.mundos.rango == (D(20), D(-11)) and not last.vivo.bloqueada, (
        f"S44 | closed, there is a bound: {last.mundos.rango}, {last.mundos.falta}"
    )
    assert last.retenido == D(-11), "S44 | the worst of them is what is booked"


def _live(case, m: Mercado, until: tuple[float, ...], s: Series) -> list[Paso]:
    out: list[Paso] = []
    for t in until:
        now = m.conocido(at(t))
        out.append(
            avanzar(out[-1].vivo, case, now, at(t), s) if out else iniciar(case, now, at(t), s)
        )
    return out


def test_a_doubtful_minute_that_only_another_world_reaches_counts() -> None:
    """The stop of 20 s may not have been crossed: then the position goes on, and its minute 2,
    without operations, may hide the crossing of the stop or of the target. It is closed by its
    time at 250. The line observed ends in minute 0: its windows do not have that minute."""
    pl = replace(plan(), salidas=(SalidaPlan("x1", at(250), "tiempo", D(1000)),))
    books = [
        received("C1", 0),
        received("C2", 21, bid="94.5"),
        received("LOW", 125, bid="90"),
        received("C3", 200),
        received("C4", 280),
    ]
    m = market(STOP_OPS, books)
    s = series({minute(0): discrepant(minimos=("96", "95")), minute(2): PROBABLE})
    found = worlds(m, s, pl=pl)
    assert found.acotados, f"S44 | every world is closed: {found.falta}"
    assert found.dudosos == {(minute(0), "stop"), (minute(2), "stop"), (minute(2), "objetivo")}, (
        "S44 | the minutes of every world"
    )
    got = ends(found)
    assert {(0, D(-11)), (1, D(-2))} <= got, f"S44 | out at 94.5, or at 250: {got}"
    assert {(2, D(-20)), (2, D(20))} <= got, f"S44 | or in minute 2, at 90 or at 110: {got}"
    assert found.rango == (D(20), D(-20)), f"S44 | the ends of the worlds: {found.rango}"
    valid: dict[str, str | None] = {b.libro.book_id: "valida" for b in books}
    assert judged(found, s, valid, pl).criterios.f2v is Criterio.PARCIAL, "S44 | bounded"


def test_the_minutes_of_every_world_are_judged() -> None:
    """The stop of 20 s may not have been crossed, and then the position goes on until 250. The
    minutes of that world hold its end, though the line observed ends in minute 0: without the
    state of one of them the result waits, and with one that fails, F2-V does."""
    pl = replace(plan(), salidas=(SalidaPlan("x1", at(250), "tiempo", D(1000)),))
    m = market(STOP_OPS, [received("C1", 0), received("C2", 21, bid="94.5"), received("C3", 200)])
    m = replace(m, libros=(*m.libros, received("C4", 280)))
    valid: dict[str, str | None] = dict.fromkeys(("C1", "C2", "C3", "C4"), "valida")
    whole = series({minute(0): discrepant(minimos=("96", "95"))})

    def verdict(last=None, mark=None) -> Criterio:
        s = Series({**whole.last, **(last or {})}, {**whole.mark, **(mark or {})})
        return judged(worlds(m, s, pl=pl), s, valid, pl).criterios.f2v

    assert verdict() is Criterio.PARCIAL, "S44 | all the minutes of the two worlds are there"
    assert verdict({minute(3): MinutoLast(None, "hueco")}) is Criterio.FALLA, (
        "S44 | a gap in a minute that only the other world watches"
    )
    assert verdict(mark={minute(3): MinutoMark(True, "S2", True)}) is Criterio.FALLA, (
        "S44 | and in the mark of its liquidation"
    )
    waits("S44", lambda: verdict({minute(3): MinutoLast(None, "datos")}))
    only = Series({k: v for k, v in whole.last.items() if k != minute(3)}, whole.mark)
    waits("S44", lambda: judged(worlds(m, only, pl=pl), only, valid, pl))


# The reviewer's of F5E5B-05: the target is crossed before the stop, and the book sells at 90.
BOTH = market(
    [op(1, 5, "100"), op(2, 20, "111"), op(3, 40, "95"), op(4, 50, "100")],
    [received("C1", 0), received("C2", 15, bid="90"), received("C3", 100, bid="90")],
)


def test_the_same_extremes_do_not_say_which_crossing_was_first() -> None:
    """F5E5B-05: with one operation more in the candle, of the same extremes, it may have been one
    at 95 before the one at 111, and then the stop was first."""
    calm = worlds(BOTH, series())
    assert calm.rango == (D(20), D(20)), f"S44 | with all its operations: {calm.rango}"
    found = worlds(BOTH, series({minute(0): discrepant(("95", "95"), ("111", "111"))}))
    assert found.acotados and found.rango == (D(20), D(-20)), f"S44 | one more: {found.rango}"


def test_two_versions_of_an_operation_have_no_bound_if_they_reach_a_level() -> None:
    """F5E5B-05: nothing says which one is true, so there is no world to simulate."""

    def with_two(m: Mercado, bajo: str, alto: str) -> Mundos:
        state = replace(discrepant((bajo, bajo), (alto, alto)), contraste="contradictoria")
        return worlds(m, series({minute(0): state}))

    for low, high in (("95", "111"), ("95", "101"), ("96", "111")):
        found = with_two(BOTH, low, high)
        assert not found.acotados, f"S44 | {low} and {high}: a bound with an operation in doubt"
        assert found.falta is not None and "two versions" in found.falta, f"S44 | {found.falta}"
    calm = market([op(1, 5, "100"), op(2, 20, "101"), op(3, 40, "99")])
    assert with_two(calm, "99", "101").acotados, "S44 | no level is within its reach"


# The reviewer's of F5E5B-09: out at the target of minute 1, for +20. The operation 2 also came with
# another price or in another minute, which its minute does not say. The books sell at 90, and those
# of the short buy at 110.
QUIET = market(
    [op(1, 5, "100"), op(2, 20, "101"), op(3, 40, "100"), op(4, 90, "111")],
    [received("C1", 0), received("C2", 15, bid="90"), received("C3", 150, bid="90")],
)
SHORT_QUIET = market(
    [op(1, 5, "100"), op(2, 20, "99"), op(3, 40, "100"), op(4, 90, "89")],
    [
        received("C1", 0, bid="100", ask="101"),
        received("C2", 15, ask="110"),
        received("C3", 150, ask="110"),
    ],
)
SHORT_PLAN = plan(stop="105", target="90")


def seen_twice(m: Mercado, tau: float, price: str, known: float) -> Mercado:
    """The operation 2 of ``m``, received again at ``known`` with another time or price."""
    first = next(o for o in m.operaciones if o.secuencia == 2)
    both = (
        Variante(first.tau, first.precio, 2, first.disponible_en),
        Variante(at(tau), D(price), 2, at(known)),
    )
    return replace(m, variantes=both)


def _known(o: Operacion, known: float) -> Operacion:
    return replace(o, disponible_en=at(known), t_lib=at(known))


def of_both(direction: int, m: Mercado, until: float = 300, pl: Plan | None = None) -> Mundos:
    given = pl or (plan() if direction == 1 else SHORT_PLAN)
    return _tagged(
        "S44",
        lambda: mundos(
            position(direction=direction), given, m, TIEMPOS, Q, at(until), 24, series()
        ),
    )


@pytest.mark.parametrize(
    ("direction", "m", "stop", "target", "calm"),
    [(1, QUIET, "94", "112", "102"), (-1, SHORT_QUIET, "106", "88", "98")],
    ids=["long", "short"],
)
def test_the_other_version_of_an_operation_counts_for_the_bound(
    direction: int, m: Mercado, stop: str, target: str, calm: str
) -> None:
    """F5E5B-09: every minute is closed and checked, and no extreme reaches a level."""
    alone = of_both(direction, m)
    assert alone.acotados and alone.rango == (D(20), D(20)), f"S44 | {alone.rango}"
    true = replace(m, operaciones=(*m.operaciones[:1], extra(20.001, stop, 2), *m.operaciones[2:]))
    pl = plan() if direction == 1 else SHORT_PLAN
    assert of(true, pl, direction).posicion.res == D(-20), "S44 | the other one is the stop"
    # its minute, one more, and the one of the target; and the one that may take the target away
    for tau, price, motivo in (
        (20.001, stop, "stop"),
        (20.001, target, "objetivo"),
        (70, stop, "stop"),
    ):
        found = of_both(direction, seen_twice(m, tau, price, 23))
        assert not found.acotados and "two versions" in (found.falta or ""), (
            f"S44 | {price} at {tau}: {found.rango}, {found.falta}"
        )
        assert (minute(int(tau // 60)), motivo) in found.dudosos, f"S44 | {found.dudosos}"
    # nothing with either of them, nor once the position is closed
    for tau, price in ((20.001, calm), (200, stop)):
        found = of_both(direction, seen_twice(m, tau, price, 230))
        assert found.acotados and found.rango == (D(20), D(20)), f"S44 | {tau}: {found.falta}"


def test_the_first_version_may_be_the_false_one() -> None:
    """The crossing of the target is of an operation that also came as another one."""
    crossing = QUIET.operaciones[-1]
    both = (
        Variante(crossing.tau, crossing.precio, 4, crossing.disponible_en),
        Variante(crossing.tau, D("100"), 4, at(95)),
    )
    found = of_both(1, replace(QUIET, variantes=both))
    assert not found.acotados and "two versions" in (found.falta or ""), f"S44 | {found.falta}"


def test_another_version_counts_since_it_is_received() -> None:
    m = seen_twice(QUIET, 20.001, "94", 200)
    before, then = of_both(1, m, 199.999), of_both(1, m, 200)
    assert before.acotados and before.rango == (D(20), D(20)), f"S44 | before: {before.falta}"
    assert not then.acotados, "S44 | since it is known, there is no bound"
    assert then.mundos[0].linea.posicion.res == D(20), "S44 | the line is still the first one"
    crossing = QUIET.operaciones[-1]
    copy = Variante(crossing.tau, crossing.precio, 4, crossing.disponible_en)
    same = of_both(1, replace(QUIET, variantes=(copy, replace(copy, disponible_en=at(95)))))
    assert same.acotados, f"S44 | a copy is not another version: {same.falta}"


def test_another_version_may_matter_only_in_one_of_the_worlds() -> None:
    """What was observed sells at the target of 90 s, and nothing of minute 3 competes with that.
    Without that operation, that its minute does not confirm, the position goes on until the one of
    200 s, and the stop is looked at then."""
    s = series({minute(1): discrepant(maximos=("101", "111"))})
    two = with_ops(QUIET, op(5, 200, "112"))
    for tau, bound in ((40, True), (190, False)):
        m = seen_twice(two, tau, "94" if not bound else "102", 195)
        found = worlds(m, s)
        assert found.acotados is bound, f"S44 | another one at {tau}: {found.falta}"
    assert worlds(two, s).acotados, "S44 | with one version of each"


def test_another_version_may_be_the_last_one_of_a_look() -> None:
    """The look at 70 s with a level of 98 (F5E2C-07): the last one received then decides, and
    none of these crosses anything."""
    m = market([op(1, 40, "99"), op(2, 50, "99.5"), op(3, 200, "97")], LOOK.libros)
    assert worlds(m, series(), pl=LEVEL).acotados, "S44 | with one version of each"
    for tau, bound in ((50.001, False), (65, False), (45, False), (71, False)):
        found = worlds(seen_twice(m, tau, "99.4", 68), series(), pl=LEVEL)
        assert found.acotados is bound, f"S44 | another one at {tau}: {found.falta}"
    before = replace(
        m,
        variantes=(
            Variante(at(40), D("99"), 1, at(42)),
            Variante(at(41), D("99"), 1, at(43)),
        ),
    )
    assert worlds(before, series(), pl=LEVEL).acotados, "S44 | none of the two is the last one"


# The reviewer's of F5E5B-10: the operation 1 crosses the target at 10 and is received at 30. When
# the exit is decided, at 20, only the operation 2 says that it had been crossed.
WITNESS = {
    1: market(
        [_known(op(1, 10, "111"), 30), _known(op(2, 15, "100"), 17), _known(op(3, 60, "100"), 62)],
        [received("C1", 0, bid="90"), received("C2", 190, bid="90")],
    ),
    -1: market(
        [_known(op(1, 10, "89"), 30), _known(op(2, 15, "100"), 17), _known(op(3, 60, "100"), 62)],
        [received("C1", 0, bid="100", ask="110"), received("C2", 190, ask="110")],
    ),
}


def exit_at(direction: int, t_d: float) -> Plan:
    pl = plan() if direction == 1 else SHORT_PLAN
    return replace(pl, salidas=(SalidaPlan("x", at(t_d), "tiempo", D(2)),))


@pytest.mark.parametrize("direction", [1, -1], ids=["long", "short"])
def test_a_witness_with_two_versions_may_say_two_things(direction: int) -> None:
    """F5E5B-10: with the other version of the operation 2, before the crossing, nothing said by
    20 that the target had been crossed, and the exit may come first, for -20."""
    m, pl = WITNESS[direction], exit_at(direction, 20)
    alone = of_both(direction, m, 200, pl)
    assert alone.acotados and alone.rango == (D(20), D(20)), f"S44 | {alone.rango}"
    other = _known(op(2, 5, "100"), 35)
    true = replace(m, operaciones=(other, m.operaciones[0], m.operaciones[2]))
    assert of_both(direction, true, 200, pl).rango == (D(20), D(-20)), "S44 | the other one"
    found = of_both(direction, seen_twice(m, 5, "100", 35), 200, pl)
    assert not found.acotados and "what a decision knew" in (found.falta or ""), (
        f"S44 | {found.rango}, {found.falta}"
    )
    assert found.dudosos == {(minute(0), "objetivo")}, f"S44 | {found.dudosos}"
    assert found.mundos[0].linea.posicion.res == D(20), "S44 | the line is still the first one"
    # until the other one is received, and without a decision between
    before = of_both(direction, seen_twice(m, 5, "100", 35), 34.999, pl)
    assert before.acotados and before.rango == (D(20), D(20)), f"S44 | before: {before.falta}"
    late = of_both(direction, seen_twice(m, 5, "100", 35), 200, exit_at(direction, 40))
    assert late.acotados and late.rango == (D(20), D(20)), f"S44 | its own reception: {late.falta}"


@pytest.mark.parametrize(
    ("tau", "known", "bound"),
    [
        (12, 18, True),  # both after the crossing, and received before the decision
        (12, 20, True),  # at the decision: what is released by then counts
        (12, 20.001, False),  # after it
        (10, 18, True),  # at the instant of the crossing, with a later sequence
        (9.999999, 18, False),  # a microsecond before it
        (5, 18, False),
        (5, 35, False),
        (70, 72, False),  # after the crossing, and nobody knew it at the decision
    ],
)
def test_what_a_witness_says_with_each_version(tau: float, known: float, bound: bool) -> None:
    for direction, m in WITNESS.items():
        # The same price, and another one that crosses nothing.
        for price in ("100", "101" if direction == 1 else "99"):
            found = of_both(
                direction, seen_twice(m, tau, price, known), 200, exit_at(direction, 20)
            )
            assert found.acotados is bound, f"S44 | {price} at {tau}, {known}: {found.falta}"
            assert not bound or found.rango == (D(20), D(20)), f"S44 | {found.rango}"


def test_the_false_witness_may_be_the_second_version() -> None:
    """What was received first says nothing of the crossing, and the other version does."""
    m, pl = WITNESS[1], exit_at(1, 20)
    first = _known(op(2, 5, "100"), 7)
    m = replace(m, operaciones=(first, m.operaciones[0], m.operaciones[2]))
    alone = of_both(1, m, 200, pl)
    assert alone.acotados and alone.rango == (D(20), D(-20)), f"S44 | {alone.rango}"
    assert not of_both(1, seen_twice(m, 15, "100", 17), 200, pl).acotados, "S44 | one does"
    assert of_both(1, seen_twice(m, 6, "100", 17), 200, pl).acotados, "S44 | none of them does"


def test_a_copy_of_a_version_says_nothing_else() -> None:
    """F5E5B-11: the two versions of the operation 2 are received by 20, and both are of after the
    crossing. Either of them again, later, changes nothing; a third one does."""
    for direction, m in WITNESS.items():
        pl = exit_at(direction, 20)
        first, second = m.operaciones[1], _known(op(2, 12, "100"), 18)
        two = tuple(Variante(o.tau, o.precio, 2, o.disponible_en) for o in (first, second))
        for tau, price, bound in (
            (12, "100", True),
            (12, "100.00", True),
            (15, "100", True),
            (13, "100", False),
        ):
            again = Variante(at(tau), D(price), 2, at(25))
            for order in ((*two, again), (again, *two)):
                found = of_both(direction, replace(m, variantes=order), 200, pl)
                assert found.acotados is bound, f"S44 | {direction}, {tau}, {price}: {found.falta}"
                if bound:
                    assert found.rango == (D(20), D(20)), f"S44 | {found.rango}"


def test_a_copy_of_a_version_leaves_the_range_of_the_worlds() -> None:
    """F5E5B-11, with a minute whose candle has a price that no operation says: the range is of
    more than one world, and the copy, of after the exit is decided, does not take it away."""
    m, pl = WITNESS[1], exit_at(1, 100)
    crossing, first, last = m.operaciones
    m = replace(m, operaciones=(_known(crossing, 150), first, _known(last, 200)))
    seen = [
        Variante(o.tau, o.precio, 2, o.disponible_en) for o in (first, _known(op(2, 12, "100"), 80))
    ]
    states = series({at(0): discrepant(("100", "100"), ("100", "111"))})
    before, then = (
        worlds(replace(m, variantes=(*seen, *more)), states, pl=pl)
        for more in ((), (replace(seen[1], disponible_en=at(120)),))
    )
    assert before.acotados and before.rango == (D(20), D(-20)), f"S44 | {before.rango}"
    assert (then.acotados, then.rango) == (True, before.rango), f"S44 | {then.falta}"


def test_another_witness_keeps_what_the_decision_knew() -> None:
    m, pl = WITNESS[1], exit_at(1, 20)
    for tau, known, bound in ((16, 18, True), (16, 21, False), (9, 18, False)):
        third = _known(op(4, tau, "100"), known)
        ops = sorted((*m.operaciones, third), key=lambda o: (o.tau, o.secuencia))
        found = of_both(1, seen_twice(replace(m, operaciones=tuple(ops)), 5, "100", 35), 200, pl)
        assert found.acotados is bound, f"S44 | another one at {tau}, {known}: {found.falta}"
        assert not bound or found.rango == (D(20), D(20)), f"S44 | {found.rango}"


def test_a_witness_of_what_competes_with_nothing_leaves_the_bound() -> None:
    """The exit of 20 s sold before the crossing of 200 s: whoever says that one happened, and
    whatever is decided later, the position was closed."""
    m = market(
        [op(1, 5, "100"), op(2, 210, "100"), op(3, 200, "111")],
        [received("C1", 0), received("C2", 15, bid="90")],
    )
    m = replace(
        m, operaciones=(*m.operaciones[:1], _known(m.operaciones[2], 240), op(2, 210, "100"))
    )
    pl = exit_at(1, 20)
    pl = replace(pl, salidas=(*pl.salidas, SalidaPlan("y", at(220), "tiempo", D(2))))
    found = of_both(1, seen_twice(m, 100, "100", 215), 300, pl)
    assert found.acotados and found.rango == (D(-20), D(-20)), f"S44 | {found.rango} {found.falta}"


def test_a_witness_may_matter_only_in_one_of_the_worlds() -> None:
    """What was observed goes to the target without a decision. With an operation of the stop that
    was not received, up to 11.95, the exit is decided up to 12.15, and only the operation 2 says
    by then that the target had been crossed."""
    first, _, last = WITNESS[1].operaciones
    m = replace(WITNESS[1], operaciones=(first, _known(op(2, 10.05, "100"), 12.06), last))
    s = series({minute(0): discrepant(("96", "94"), ("111", "111"))})
    alone = mundos(position(), plan(), m, TIEMPOS, Q, at(200), 24, s)
    assert alone.acotados and alone.rango == (D(20), D(-20)), f"S44 | {alone.falta}"
    # The last one says the same, but for a decision between the two receptions.
    for tau, known in ((5, 35), (10.1, 35), (10.1, 12.07)):
        two = seen_twice(m, tau, "100", known)
        found = mundos(position(), plan(), two, TIEMPOS, Q, at(200), 24, s)
        assert not found.acotados and "what a decision knew" in (found.falta or ""), (
            f"S44 | {tau}, {known}: {found.falta}"
        )
        assert of_both(1, two, 200).acotados, "S44 | in the observed one nothing is decided"
    # What only a second version says takes no order away from the range: those of both are in it.
    early = replace(m, operaciones=(_known(op(2, 9.9, "100"), 10.1), first, last))
    two = mundos(
        position(), plan(), seen_twice(early, 10.1, "100", 11.5), TIEMPOS, Q, at(200), 24, s
    )
    assert two.acotados and two.rango == (D(20), D(-20)), f"S44 | {two.falta}"


def test_in_a_minute_of_a_gap_the_candle_is_the_source() -> None:
    """02 §7.3.6: the operations received of it are not looked at, nor their versions."""
    lost = Hueco(at(3), at(8), at(30), ((at(0), at(62)),))
    m = replace(
        seen_twice(QUIET, 20.001, "94", 23),
        velas=(vela(0, "101", "100", 62),),
        canales=(CanalSucesos("last", QUIET.pruebas_libro, (lost,)),),
    )
    found = of_both(1, m)
    assert found.acotados, f"S44 | {found.falta}"


def test_two_suppositions_give_the_end_of_one_of_them() -> None:
    """Minute 0 may hide the crossing of the stop, of the target, or of both, in any order."""
    s = series({minute(0): discrepant(("96", "94"), ("101", "111"))})
    found = worlds(TWO_MINUTES, s)
    assert found.acotados and found.dudosos == {(minute(0), "stop"), (minute(0), "objetivo")}, (
        f"S44 | two orders in doubt: {found.falta}"
    )
    assert all(len(w.versiones) < 2 for w in found.mundos), "S44 | only one of them acts"
    best, worst = found.rango
    for stop, target in ((10, 20), (20, 10), (20, 20.1), (20.1, 20), (20, 21.9), (20, 22.2)):
        both = line(with_ops(TWO_MINUTES, extra(stop, "94"), extra(target, "111", -8)))
        top, low = rango(both)
        assert worst <= low and top <= best, (
            f"S44 | the stop at {stop} and the target at {target}: {top}, {low}"
        )
        assert set(both.soporte) <= found.soporte, "S45 | its books are held"


def test_an_exit_that_leaves_something_open_has_no_bound_with_the_target_in_doubt() -> None:
    """The stop of a version sells one contract, and the target could sell the other one: a mixture
    that neither of the two worlds has. With the target out of doubt, there is a bound."""
    part = LibroRecibido(Libro("PART", (Nivel(D(94), D(1)),), (Nivel(D(100), D(50)),)), at(3), True)
    m = market(
        [op(4, 150, "95")], [received("C1", 0), part, received("C2", 90), received("C3", 190)]
    )
    both = worlds(m, series({minute(0): discrepant(("96", "94"), ("101", "111"))}))
    assert not both.acotados and "leaves something open" in (both.falta or ""), (
        f"S44 | the target may sell the rest: {both.falta}"
    )
    assert both.mundos[0].versiones == () and len(both.mundos) == 1, "S44 | what was observed"
    one = worlds(m, series({minute(0): STOP}))
    assert one.acotados, f"S44 | with only the stop in doubt: {one.falta}"


def test_with_something_not_confirmed_between_two_suppositions_there_is_no_bound() -> None:
    """Orders that take 70 s: the stop of a version of minute 0 goes on until minute 2, where the
    target is crossed, in doubt, and minute 3 may have crossed it too. That last one alone was
    not visited."""
    slow = replace(TIEMPOS, lam=timedelta(seconds=70))
    pl = replace(plan(), t_d=at(-100))
    m = market([op(1, 65, "111")], [received("C0", -90), received("C1", 0), received("C2", 200)])
    m = replace(m, pruebas_libro=tuple(at(k) for k in range(-90, 301)))
    s = series({minute(0): STOP, minute(1): discrepant(maximos=("111", "109")), minute(2): TARGET})
    found = worlds(m, s, 300, pl, slow)
    assert not found.acotados and "in between" in (found.falta or ""), (
        f"S44 | not visited: {found.falta}"
    )


def test_each_extreme_of_a_discrepant_minute_crosses_its_own_levels() -> None:
    """The stop is 95, and 98 from 100 s. In minute 1 something was received at 97, before the level
    of 98: nothing acts. The other version of the minute reaches 94: an operation that did not
    arrive may have crossed 95 at any instant of it, also with the book of 75 s, at 90."""
    pl = replace(
        plan(),
        stops=(NivelStop(at(100), D("98")),),
        frescura=60 * S,
        salidas=(SalidaPlan("x1", at(250), "tiempo", D(1000)),),
    )
    books = [
        received("C1", 0),
        received("LOW", 75, bid="90"),
        received("BACK", 85),
        received("C3", 200),
        received("C4", 280),
    ]
    m = market([op(1, 10, "100"), op(2, 70, "97"), op(3, 95, "100")], books)
    for pair in (("97", "94"), ("94", "97")):
        found = worlds(m, series({minute(1): discrepant(minimos=pair)}), pl=pl)
        assert found.acotados and found.rango == (D(-2), D(-20)), (
            f"S44 | an operation at 94 with the book at 90: {found.rango}, {found.falta}"
        )


def test_a_version_that_crosses_too_may_not_confirm_the_operation_that_acted() -> None:
    """The stop acted at 10 with an operation at 94, and sold at 99. In the other version the minute
    does not go below 95: the one at 94 is not confirmed, and the stop acted with the one at 95,
    received later, or, if none was received there, with another at any instant of the minute."""
    books = [received("C1", 0), received("LOW", 51, bid="90"), received("C3", 190)]
    given = market([op(1, 10, "94"), op(2, 50, "95")], books)
    found = worlds(given, series({minute(0): discrepant(minimos=("94", "95"))}))
    assert found.acotados and found.rango == (D(-2), D(-20)), (
        f"S44 | out at 99, or at 90 with the one at 95: {found.rango}, {found.falta}"
    )
    lost = market([op(1, 10, "94"), op(2, 50, "96")], books)
    found = worlds(lost, series({minute(0): discrepant(minimos=("94", "94.5"))}))
    assert found.acotados and found.rango == (D(-2), D(-20)), (
        f"S44 | out at 99, or at 90 with one that did not arrive: {found.rango}, {found.falta}"
    )
    assert all(w.linea.disparo is not None for w in found.mundos), (
        "S44 | in both versions the stop is crossed in that minute"
    )


@pytest.mark.parametrize("state", ["discrepante", "sin operaciones"])
@pytest.mark.parametrize(("high", "other", "end"), [("112", "109", -2), ("109", "112", -2)])
def test_a_doubtful_minute_of_a_candle(high: str, other: str, end: int, state: str) -> None:
    """Minute 2 is only known by its candle, and the target at 110 depends on its high; without it
    a cierre goes out at 99. The other version is the candle with the other extreme. One without
    operations takes nothing from the candle that came: it only adds one that reaches a level."""
    candles = [vela(k, high if k == 2 else "101", "99", 60 * k + 61) for k in range(5)]
    m = replace(
        market(books=[received("C1", 0), received("C2", 299), received("C3", 330)]),
        velas=tuple(candles),
        solo_velas=True,
        pruebas_libro=tuple(at(k) for k in range(401)),
    )
    pl = replace(plan(), salidas=(SalidaPlan("cierre", at(300), "tiempo", D(2)),))
    doubt = discrepant(maximos=(high, other)) if state == "discrepante" else PROBABLE
    found = worlds(m, series({minute(2): doubt}), 400, pl)
    got = {w.linea.posicion.res for w in found.mundos}
    want = {D(20)} if state != "discrepante" and high == "112" else {D(20), D(end)}
    assert got == want, f"S44 | {state}, the candle with a high of {high}: {got}, {found.falta}"
    assert found.rango == (max(want), min(want)), f"S44 | and its range: {found.rango}"


def test_a_supposition_that_does_nothing_is_not_the_one_that_acts() -> None:
    """The candle of minute 0 never executes the target, not even its other version. So that of
    minute 1, that takes back the crossing, and that of minute 2, that adds one, go as without it.
    """
    m = replace(
        market(books=[received("C1", 0), received("C2", 299), received("C3", 330)]),
        velas=tuple(vela(k, "112" if k == 1 else "101", "99", 60 * k + 61) for k in range(5)),
        solo_velas=True,
        pruebas_libro=tuple(at(k) for k in range(401)),
    )
    pl = replace(plan(), salidas=(SalidaPlan("cierre", at(300), "tiempo", D(2)),))
    highs = {0: ("101", "111"), 1: ("112", "109"), 2: ("101", "112")}
    s = series({minute(k): discrepant(maximos=v) for k, v in highs.items()})
    found = worlds(m, s, 400, pl)
    assert found.acotados and found.rango == (D(20), D(-2)), f"S44 | {found.falta}"
    assert ends(found) == {
        (0, D(20)),
        (1, D(20)),
        (1, D(-2)),
        (2, D(-2)),
        (2, D(20)),
        (3, D(20)),
    }, f"S44 | with that version and without it: {ends(found)}"


@pytest.mark.parametrize(
    ("late", "ops", "want"),
    [
        ("111", [op(3, 130, "95")], (D(20), D(-11))),
        ("94", [op(3, 130, "111")], (D(20), D(-11))),
    ],
)
def test_what_a_gap_leaves_out_hides_no_supposition(late: str, ops, want) -> None:
    """The last is lost from 3 to 30 s, and minute 0 goes by its candle, that crosses nothing. An
    operation of that minute that arrives at 100 is not taken by any line: one of minute 1 that
    was not received is still the first that crosses."""
    lost = Hueco(at(3), at(8), at(30), ((at(0), at(62)),))
    proofs = tuple(at(k) for k in (*range(4), *range(30, 400)))
    came = Operacion(at(40), D(late), 1, at(100), at(100))
    m = replace(
        market(
            [op(1, 1, "100"), came, *ops],
            [received("C1", 0), *(received(f"C{k}", 30 * k, bid="94.5") for k in range(2, 9))],
        ),
        velas=(vela(0, "101", "99", 62),),
        canales=(CanalSucesos("last", proofs, (lost,)),),
    )
    found = worlds(m, series({minute(1): PROBABLE}))
    assert found.rango == want, f"S44 | {late}: {found.rango}, {found.falta}"


def test_the_target_that_executed_may_have_been_crossed_later() -> None:
    """The target sold at 10 with an operation at 112. In the other version nothing goes beyond 111,
    received at 50: before it, the stop is crossed at 30, and sells at 99."""
    m = market(
        [op(1, 10, "112"), op(2, 30, "95"), op(3, 50, "111")],
        [received("C1", 0), received("C3", 90)],
    )
    found = worlds(m, series({minute(0): discrepant(maximos=("112", "111"))}))
    assert found.acotados and found.rango == (D(20), D(-2)), (
        f"S44 | the target, or the stop before it: {found.rango}, {found.falta}"
    )


def test_a_book_a_second_does_not_leave_the_minute_without_a_bound() -> None:
    """The feed keeps a valid book for each second (§7.3.2): a minute has an exit for each."""
    books = [received(f"B{k}", k, bid=str(99 - k % 60 * D("0.01"))) for k in range(300)]
    m = market([op(1, 10, "96"), op(2, 200, "95")], books)
    found = worlds(m, series({minute(1): PROBABLE}))
    assert found.acotados, f"S44 | {found.falta}"
    exits = {b for w in found.mundos for b in w.linea.libros}
    assert len(exits) > 60, f"S44 | an exit for each second: {len(exits)}"


def test_beyond_the_limit_of_worlds_there_is_no_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    s = series({minute(0): TARGET, minute(1): TARGET})
    count = len(worlds(TWO_MINUTES, s).mundos)
    monkeypatch.setattr(alternativas, "_MAX_MUNDOS", count)
    assert worlds(TWO_MINUTES, s).acotados, "S44 | as many as the limit"
    monkeypatch.setattr(alternativas, "_MAX_MUNDOS", count - 1)
    found = worlds(TWO_MINUTES, s)
    assert not found.acotados and found.mundos[0].versiones == (), "S44 | one more than the limit"
    monkeypatch.setattr(alternativas, "_MAX_MUNDOS", 4096)
    monkeypatch.setattr(alternativas, "_MAX_VERSIONES", 0)
    assert not worlds(TWO_MINUTES, s).acotados, "S44 | too many versions of a minute"


def test_the_range_of_a_component_stays_in_its_world() -> None:
    """The stop is crossed in the minute of a T_k that pays 1: out at 94.5 before it (-11) or after
    it (-12). Minute 0 may have crossed the target (+20), where there is no such component."""
    m = market(
        [op(1, 10, "96"), op(4, 118.5, "95")],
        [received("C1", 0), received("C2", 119.5, bid="94.5"), received("C3", 190)],
        marks=[ValorMark(at(120), D(100), at(122))],
        funding=[TasaFunding(at(120), D(".005"), at(122))],
    )
    found = worlds(m, series({minute(0): TARGET}))
    assert found.acotados and rango(found.mundos[0].linea) == (D(-11), D(-12)), (
        f"S44 | the line observed has its own range: {rango(found.mundos[0].linea)}"
    )
    assert found.rango == (D(20), D(-12)), f"S44 | nothing is added: {found.rango}"


# what one that crosses nothing can change (F5E2C-07) --------------------------------------------

# The case of the fourth review: two contracts at 100 and the level of 98 from 70 s. The last one
# received then, at 97, sets off the stop: out at 99 (-2). With another at 99 in between, it does
# not, and the one of 200 s does: out at 90 (-20). Minute 1 may have had it.
LOOK = market(
    [op(1, 50, "97"), op(3, 200, "97")],
    [received("C1", 0), received("C2", 60), received("C3", 190, bid="90"), received("C4", 260)],
)
FOUR: dict[str, str | None] = dict.fromkeys(("C1", "C2", "C3", "C4"), "valida")
# The same, upside down: a short, with the stop at 105 and a level of 102.
SHORT_LEVEL = replace(
    plan(stop="105", target="90"), stops=(NivelStop(at(70), D("102")),), frescura=60 * S
)
SHORT_LOOK = market(
    [op(1, 50, "103"), op(3, 200, "103")],
    [
        received("C1", 0, bid="100", ask="101"),
        received("C2", 60, ask="101"),
        received("C3", 190, bid="109", ask="110"),
        received("C4", 260),
    ],
)


def of(m: Mercado, pl: Plan, direction: int = 1) -> Simulacion:
    return _tagged(
        "S44", lambda: simular(position(direction=direction), pl, m, TIEMPOS, Q, at(300), 24)
    )


def unbounded(found: Mundos, why: str, clave: tuple, s: Series, pl: Plan) -> None:
    """Without a bound, for the reason of ``why``: F2-V fails, and what is followed is what was
    observed."""
    assert not found.acotados and why in (found.falta or ""), f"S44 | {why}: {found.falta}"
    assert clave in found.dudosos and len(found.mundos) == 1, f"S44 | {found.dudosos}"
    books: dict[str, str | None] = {b.libro.book_id: "valida" for b in found.peor.mercado.libros}
    assert judged(found, s, books, pl).criterios.f2v is Criterio.FALLA, "S44 | F2-V fails"


@pytest.mark.parametrize(
    ("direction", "pl", "m", "between"),
    [(1, LEVEL, LOOK, "99"), (-1, SHORT_LEVEL, SHORT_LOOK, "101")],
    ids=["long", "short"],
)
def test_one_that_crosses_nothing_may_hide_the_last_one_of_a_look(
    direction: int, pl: Plan, m: Mercado, between: str
) -> None:
    ends = [of(x, pl, direction).posicion.res for x in (m, with_ops(m, extra(65, between)))]
    assert ends == [D(-2), D(-20)], f"S44 | with it, the stop is not set off at 70: {ends}"
    for state in (PROBABLE, discrepant(minimos=(between, between), maximos=(between, between))):
        s = series({minute(1): state})
        found = _tagged(
            "S44",
            lambda s=s: mundos(position(direction=direction), pl, m, TIEMPOS, Q, at(300), 24, s),
        )
        unbounded(found, "may not be the last", (minute(1), "stop"), s, pl)


def test_a_look_has_its_own_window() -> None:
    sim = of(LOOK, LEVEL)
    table = ventanas(sim, LEVEL, TIEMPOS, True, at(300), LOOK)
    looks = [(v.desde, v.hasta, v.motivo) for v in table if v.uso is Uso.MIRADA]
    assert looks == [(at(50), at(70), "stop")], f"S44 | from the last one to the look: {looks}"
    # The minute of the last one counts too, whatever its extremes; the ones of after do not.
    s = series({minute(0): discrepant(minimos=("97", "97"))})
    unbounded(worlds(LOOK, s, pl=LEVEL), "may not be the last", (minute(0), "stop"), s, LEVEL)
    after = worlds(LOOK, series({minute(3): PROBABLE}), pl=LEVEL)
    assert after.acotados and after.rango == (D(-2), D(-2)), f"S44 | sold before: {after.falta}"
    known = Series({k: v for k, v in series().last.items() if k != minute(0)}, series().mark)
    waits("S44", lambda: judged(worlds(LOOK, known, pl=LEVEL), known, FOUR, LEVEL))


def test_the_last_of_a_look_is_judged_by_its_age_and_its_release() -> None:
    """At 60 s of age it sets off the stop, and one more microsecond is too old. The one that hides
    it is released by 70 s, or it does not."""
    s = series({minute(1): PROBABLE})
    fresh, old = (
        replace(LOOK, operaciones=(op(1, x, "97"), *LOOK.operaciones[1:])) for x in (10, 9.999999)
    )
    assert [of(x, LEVEL).posicion.res for x in (fresh, old)] == [D(-2), D(-20)], "S44 | the age"
    unbounded(worlds(fresh, s, pl=LEVEL), "may not be the last", (minute(1), "stop"), s, LEVEL)
    found = worlds(old, s, pl=LEVEL)
    assert found.acotados and found.rango == (D(20), D(-20)), (
        f"S44 | no look: the versions of minute 1, and the line: {found.rango}, {found.falta}"
    )
    hidden = [of(with_ops(LOOK, extra(x, "99")), LEVEL).posicion.res for x in (68, 68.000001)]
    assert hidden == [D(-20), D(-2)], f"S44 | released at 70, and just after: {hidden}"


def test_a_look_that_a_supposed_one_sets_off_has_its_bound() -> None:
    """Nothing received crosses the level of 70 s, and one of minute 1 may have. Hidden by another,
    it is as if there were none."""
    m = with_ops(replace(LOOK, operaciones=LOOK.operaciones[1:]), op(1, 50, "99"))
    found = worlds(m, series({minute(1): PROBABLE}), pl=LEVEL)
    assert found.acotados and found.rango == (D(20), D(-20)), f"S44 | {found.rango}, {found.falta}"
    looked = [
        w.linea for w in found.mundos if w.linea.disparo and w.linea.disparo.instante == at(70)
    ]
    assert looked and all(x.posicion.res == D(-2) and not x.miradas[1].dispara for x in looked), (
        "S44 | set off at 70, out at 99, by what was not received"
    )


LATE = replace(plan(), t_d=at(130))  # the supervision begins at 130.7 s


def test_the_start_looks_at_one_of_an_earlier_minute() -> None:
    """The last one received before the supervision begins is of minute 0. One of minute 1 may have
    crossed the stop, and would set it off when it begins (out at 90); or hide the one received."""
    books = [
        received("C1", 0),
        received("LOW", 130.5, bid="90"),
        received("C3", 190),
        received("C4", 260),
    ]
    s = series({minute(1): PROBABLE})
    calm = market([op(1, 50, "100"), op(3, 200, "95")], books)
    found = worlds(calm, s, pl=LATE)
    assert found.acotados and found.rango == (D(-2), D(-20)), (
        f"S44 | the stop, when it begins or at 200: {found.rango}, {found.falta}"
    )
    assert found.dudosos == {(minute(1), "stop")}, f"S44 | {found.dudosos}"
    real = of(with_ops(calm, extra(90, "95")), LATE)
    assert real.posicion.res == D(-20) and real.disparo.instante == at(130.7), "S44 | at the start"
    crossed = replace(calm, operaciones=(op(1, 50, "94"), calm.operaciones[1]))
    assert of(crossed, LATE).posicion.res == D(-20), "S44 | the one received sets it off"
    assert of(with_ops(crossed, extra(90, "100")), LATE).posicion.res == D(-2), "S44 | or not"
    unbounded(worlds(crossed, s, pl=LATE), "may not be the last", (minute(1), "stop"), s, LATE)
    nothing = replace(calm, operaciones=calm.operaciones[1:])
    unbounded(worlds(nothing, s, pl=LATE), "before the start", (minute(1), "stop"), s, LATE)


def test_the_last_one_of_a_look_has_to_be_confirmed() -> None:
    """The level of 98 begins at 108 and looks at one of 70 s, at 99: it does not cross. In the
    other version of its minute nothing went below 99.2. Without it, the last one is that of 50 s,
    at 97: out at 99, and not at 90."""
    pl = replace(plan(), stops=(NivelStop(at(108), D("98")),), frescura=60 * S)
    books = [
        received("C1", 0),
        received("LOW", 190, bid="90"),
        received("C3", 210, bid="90"),
        received("C4", 260),
    ]
    m = market([op(1, 50, "97"), op(2, 70, "99"), op(3, 200, "97")], books)
    s = series({minute(1): discrepant(minimos=("99", "99.2"))})
    without = replace(m, operaciones=(m.operaciones[0], m.operaciones[2]))
    ends = [of(x, pl).posicion.res for x in (m, without)]
    assert ends == [D(-20), D(-2)], f"S44 | what the one at 99 hides: {ends}"
    unbounded(worlds(m, s, pl=pl), "is not confirmed", (minute(1), "stop"), s, pl)
    sure = replace(m, operaciones=(m.operaciones[0], op(2, 70, "99.2"), m.operaciones[2]))
    found = worlds(sure, s, pl=pl)
    assert found.acotados and found.rango == (D(-20), D(-20)), (
        f"S44 | within both versions, it is the last one in both: {found.rango}, {found.falta}"
    )
    late = series({minute(1): discrepant(minimos=("98.5", "98.5"), maximos=("99", "98.8"))})
    unbounded(worlds(m, late, pl=pl), "is not confirmed", (minute(1), "stop"), late, pl)
    # And when the supervision begins, though what it hides is of the same minute.
    start = market([op(1, 65, "94"), op(2, 70, "99"), op(3, 200, "95")], books)
    s = series({minute(1): discrepant(minimos=("94", "94"), maximos=("99", "98.8"))})
    unbounded(worlds(start, s, pl=LATE), "is not confirmed", (minute(1), "stop"), s, LATE)


def test_one_missing_at_any_price_up_to_the_extreme() -> None:
    """The minute reached 94 before the supervision begins, and both versions say so. One at 94
    after it is out at once, at 99; one at 97 crosses only the level of 98, that comes at 125: out
    at 90. The two extremes alone would not tell it."""
    pl = replace(plan(), t_d=at(70), stops=(NivelStop(at(125), D("98")),), frescura=60 * S)
    books = [
        received("C1", 0),
        received("LOW", 123, bid="90"),
        received("C3", 190),
        received("C4", 260),
    ]
    m = market([op(1, 61, "94"), op(2, 65, "100"), op(4, 200, "94")], books)
    s = series({minute(1): discrepant(minimos=("94", "94"))})
    real = [of(with_ops(m, extra(100, x)), pl).posicion.res for x in ("94", "97", "99")]
    assert real == [D(-2), D(-20), D(-2)], f"S44 | at 94, at 97 and at 99: {real}"
    found = worlds(m, s, pl=pl)
    assert found.acotados and found.rango == (D(-2), D(-20)), (
        f"S44 | the one at 97 counts: {found.rango}, {found.falta}"
    )
    valid: dict[str, str | None] = {b.libro.book_id: "valida" for b in books}
    assert judged(found, s, valid, pl).criterios.f2v is Criterio.PARCIAL, "S44 | in doubt, bounded"
    calm = series({minute(1): discrepant(minimos=("99", "99"))})
    none = worlds(replace(m, operaciones=m.operaciones[1:]), calm, pl=pl)
    assert none.acotados and len(none.mundos) == 1 and not none.dudosos, "S44 | it reaches nothing"
    assert judged(none, calm, valid, pl).criterios.f2v is Criterio.CUMPLE, "S44 | nothing in doubt"


def test_one_missing_besides_what_a_version_does_not_confirm() -> None:
    """The stop acted at 10 with one at 94. In the other version the minute does not go below 95,
    received at 50; and there may have been another at 95, that did not arrive, at 30."""
    books = [
        received("C1", 0),
        received("DEEP", 30, bid="80"),
        received("LOW", 51, bid="90"),
        received("C3", 190),
    ]
    m = market([op(1, 10, "94"), op(2, 50, "95")], books)
    found = worlds(m, series({minute(0): discrepant(minimos=("94", "95"))}))
    assert found.acotados and found.rango == (D(-2), D(-40)), (
        f"S44 | at 99, at 90 or at 80: {found.rango}, {found.falta}"
    )


def _silent(m: Mercado, first: float, last: float) -> Mercado:
    """Without the proofs of life of the books strictly between two instants."""
    return replace(
        m, pruebas_libro=tuple(p for p in m.pruebas_libro if not at(first) < p < at(last))
    )


def test_one_received_in_a_silence_tells_that_the_connection_was_alive() -> None:
    """The stop is set off at 121, and the connection was silent from 113 to 125: no book is
    admissible at 121.3. With one received at 119, that of 99 is; without it, the next at 90."""
    books = [
        received("C1", 0),
        received("LOW", 125, bid="90"),
        received("C3", 190),
        received("C4", 260),
    ]
    m = market([op(1, 10, "100"), op(2, 119, "95")], books)
    silent = _silent(m, 113, 125)
    s = series({minute(1): discrepant(minimos=("95", "95"))})
    assert of(silent, plan()).posicion.res == D(-20), "S44 | no book until 125"
    alive = replace(silent, pruebas_libro=tuple(sorted((*silent.pruebas_libro, at(119)))))
    assert of(alive, plan()).posicion.res == D(-2), "S44 | with one received at 119"
    found = worlds(silent, s)
    unbounded(found, "silent", (minute(1), "conexion"), s, plan())
    assert worlds(m, s).acotados, "S44 | without the silence, one more proof changes nothing"
    limit = _silent(m, 113, 118)  # five seconds without a proof, and no more
    assert worlds(limit, s).acotados, "S44 | exactly V"
    assert not worlds(_silent(m, 113, 119), s).acotados, "S44 | and one second more"


def test_the_silence_counts_in_the_life_of_the_position() -> None:
    """Also in a minute of no window, while the exit waits for a book, and for the channel of the
    last too; not once the position is closed."""
    empty = LibroRecibido(Libro("NONE", (), (Nivel(D(100), D(50)),)), at(15), True)
    books = [received("C1", 0), empty, received("C3", 170), received("C4", 260)]
    m = market([op(1, 10, "100"), op(2, 20, "95")], books)
    s = series({minute(2): PROBABLE})
    sim = of(m, plan())
    assert sim.posicion.cerrada and sim.asentados[-1].t_eco > at(165), "S44 | it waits until 170"
    alone = worlds(m, s)
    assert alone.acotados and not alone.dudosos, "S44 | minute 2 is of no window"
    unbounded(worlds(_silent(m, 130, 140), s), "silent", (minute(2), "conexion"), s, plan())
    after = worlds(_silent(m, 250, 260), series({minute(4): PROBABLE}))
    assert after.acotados, f"S44 | after the closing: {after.falta}"
    proofs = tuple(at(x) for x in range(301))
    alive, dead = (
        replace(m, canales=(CanalSucesos("last", tuple(x for x in proofs if ok(x)), ()),))
        for ok in (lambda x: True, lambda x: not at(130) < x < at(140))
    )
    assert worlds(alive, s).acotados, "S44 | the channel of the last, alive"
    unbounded(worlds(dead, s), "silent", (minute(2), "conexion"), s, plan())


def test_in_live_mode_a_look_in_doubt_keeps_the_account_blocked() -> None:
    s = series({minute(1): PROBABLE})
    steps = _tagged("S44", lambda: _live(caso(position(), LEVEL), LOOK, (100, 200, 300), s))
    assert all(x.vivo.bloqueada for x in steps), "S44 | no bound: nobody knows its worst end"
    assert steps[-1].mundos.peor.linea.posicion.res == D(-2), "S44 | what was observed is followed"
    sure = _tagged("S44", lambda: _live(caso(position(), LEVEL), LOOK, (100, 200, 300), series()))
    assert not sure[-1].vivo.bloqueada, "S44 | with the minute out of doubt, it is not"


# the minutes and the books that a result rests on -------------------------------------------------


def test_the_minutes_of_the_line_without_the_precautionary_exit_count() -> None:
    """The candle of the entry crosses the stop, before the supervision began or after it: out at 80
    (-40), or supervised until minute 3 (-2). In that second line minute 2 is in doubt, and out in
    it, at 60, is the worst of all; the line followed ended in minute 1."""
    books = [
        received("C1", 0),
        received("LOW", 61, bid="80"),
        received("MID", 100),
        received("DEEP", 181, bid="60"),
        received("C3", 200),
        received("C4", 260),
    ]
    candles = ((0, "94", 61), (1, "99", 122), (2, "99", 182), (3, "94", 242))
    m = replace(
        market(books=books),
        velas=tuple(vela(k, "101", low, came) for k, low, came in candles),
        solo_velas=True,
    )
    doubt = {minute(2): discrepant(minimos=("99", "94"))}
    assert worlds(m, series()).rango == (D(-2), D(-40)), "S45 | with every minute out of doubt"
    found = worlds(m, series(doubt))
    assert found.acotados and found.rango == (D(-2), D(-80)), (
        f"S45 | minute 2 counts, though the line followed is out before: {found.rango}"
    )
    valid: dict[str, str | None] = {b.libro.book_id: "valida" for b in books}

    def verdict(s: Series) -> Criterio:
        return judged(worlds(m, s), s, valid).criterios.f2v

    assert verdict(series()) is Criterio.PARCIAL, "S45 | two lines"
    gap = series({minute(3): MinutoLast(None, "hueco")})
    assert verdict(gap) is Criterio.FALLA, "S45 | a gap in a minute that only the other line has"
    calm = series()
    dark = Series(calm.last, {**calm.mark, minute(3): MinutoMark(True, "S2", True)})
    assert verdict(dark) is Criterio.FALLA, "S45 | and in the mark of its liquidation"


def test_the_minutes_of_a_branch_that_goes_on_by_itself_count() -> None:
    """A short of two at 100, with a margin of 200. The mark of 119.5 liquidates it only if the T_k
    of 120, where it pays 1, came before. In the other branch it goes on, until its stop of 270 s
    (out at 101). One that did not arrive in minute 3 may have crossed it, with the book at 400."""
    short = position("200", -1)
    pl = replace(plan(stop="105", target="90"), reservada=D(200))
    books = [
        received("C1", 0, bid="100", ask="101"),
        received("DEEP", 200, bid="399", ask="400"),
        received("C3", 239, bid="100", ask="101"),
        received("C4", 285, bid="100", ask="101"),
    ]
    m = market(
        [op(1, 10, "100"), op(2, 270, "105")],
        books,
        marks=[ValorMark(at(119.5), D("199.5"), at(121.5)), ValorMark(at(120), D(100), at(122))],
        funding=[TasaFunding(at(120), D("-.005"), at(122))],
    )

    def of_short(s: Series) -> Mundos:
        return _tagged("S45", lambda: mundos(short, pl, m, TIEMPOS, Q, at(300), 24, s))

    sure = of_short(series())
    found = sure.peor.linea.resoluciones
    assert len(found) == 1, "S36 | the mark can come after the T_k that lets it liquidate"
    r = found[0]
    assert sure.acotados and r.acotada and r.ramas is not None and len(r.ramas) == 2, (
        f"S45 | liquidated, or out at 270: {sure.falta}"
    )
    best, worst = sure.rango
    assert best > D(-10) and worst < D(-190), f"S45 | the two ends: {sure.rango}"
    assert sure.soporte == {"C1", "C3"}, f"S45 | the best one sells later: {sorted(sure.soporte)}"
    assert sure.peor.linea.posicion.res == worst, "S45 | the one liquidated is followed"
    found = of_short(series({minute(3): PROBABLE}))
    assert found.acotados and found.rango[1] < D(-500), (
        f"S45 | out in minute 3, at 400: {found.rango}, {found.falta}"
    )
    valid: dict[str, str | None] = {b.libro.book_id: "valida" for b in books}
    calm = series()
    dark = Series(calm.last, {**calm.mark, minute(3): MinutoMark(True, "S2", True)})
    assert judged(of_short(dark), dark, valid, pl).criterios.f2v is Criterio.FALLA, (
        "S45 | the mark of its life counts too"
    )


# The case of the third review, with the level of 98 from 70 s (``LEVEL``). The candle of the
# entry crosses the stop (out at C1, -2), the one of the level crosses it (at C2, +4), and the one
# of minute 3 crosses it for sure (at C3, -8).
THREE_LINES = replace(
    market(
        books=[
            received("C1", 0),
            received("C2", 100, bid="102"),
            received("C3", 241, bid="96"),
            received("C4", 260),
        ]
    ),
    velas=tuple(
        vela(k, "101", low, came)
        for k, low, came in ((0, "94", 61), (1, "97.5", 122), (2, "99", 182), (3, "97", 242))
    ),
    solo_velas=True,
)


VALID: dict[str, str | None] = dict.fromkeys(("C1", "C3", "C4"), "valida")


def _states(ev: Evaluacion) -> tuple:
    return ev.criterios.f2v, ev.criterios.f3, ev.rango


def test_the_book_of_a_line_that_is_not_followed_is_judged_too() -> None:
    found = worlds(THREE_LINES, series(), 290, LEVEL)
    assert found.rango == (D(4), D(-8)) and found.peor.linea.posicion.res == D(-8), (
        f"S45 | three lines: {found.rango}"
    )
    assert set(found.peor.linea.libros) == {"C1", "C3"}, "S45 | the line followed"
    assert found.soporte == {"C1", "C2", "C3"}, f"S45 | what the range rests on: {found.soporte}"
    waits("S45", lambda: judged(found, series(), {**VALID, "C2": None}, LEVEL))
    bad = judged(found, series(), {**VALID, "C2": "invalida"}, LEVEL)
    assert _states(bad) == (Criterio.PARCIAL, Criterio.FALLA, None), f"S45 | not valid: {bad}"
    good = judged(found, series(), {**VALID, "C2": "valida"}, LEVEL)
    assert _states(good) == (Criterio.PARCIAL, Criterio.CUMPLE, (D(4), D(-8))), f"S45 | {good}"
    # Its line says it by itself, without the worlds.
    line = found.peor.linea
    assert libros_de(line) == {"C1", "C2", "C3"}, f"S45 | of the line: {sorted(libros_de(line))}"
    assert f3(line, {**VALID, "C2": "invalida"}) is Criterio.FALLA, "S45 | of the line, not valid"


def test_in_live_mode_and_after_a_restart_too() -> None:
    case = caso(position(), LEVEL)
    one, two = _tagged("S45", lambda: _live(case, THREE_LINES, (100, 290), series()))
    assert set(one.linea.libros) == {"C1"} and two.retenido == D(-8), (
        "S45 | C1, and corrected to C3"
    )
    again = _tagged("S45", lambda: _retomado(two, case, THREE_LINES))
    assert again == two.vivo, "S45 | what is resumed is what there was"
    after = _tagged("S45", lambda: avanzar(again, case, THREE_LINES, at(295), series()))
    for paso in (two, after):
        assert paso.libros == {"C1", "C2", "C3"}, f"S45 | {sorted(paso.libros)}"
        waits("S45", lambda paso=paso: clasificar(paso, case, series(), {**VALID, "C2": None}))
        bad = clasificar(paso, case, series(), {**VALID, "C2": "invalida"})
        assert _states(bad) == (Criterio.PARCIAL, Criterio.FALLA, None), f"S45 | {bad}"
        good = clasificar(paso, case, series(), {**VALID, "C2": "valida"})
        assert _states(good) == (Criterio.PARCIAL, Criterio.CUMPLE, (D(4), D(-8))), f"S45 | {good}"
    assert after.asentados == () and after.revision is None, "S45 | and nothing booked is undone"


def _retomado(paso: Paso, case, m: Mercado) -> Vivo:
    v = paso.vivo
    return retomar(
        case,
        m.conocido(v.hasta),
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


def test_the_book_of_a_branch_that_is_not_followed_is_judged_too() -> None:
    """A short of two at 100. The mark that liquidates it and the exit by the stop compete: the
    worst branch loses its margin, and the best one sells on the book of 119.5."""
    m = market(
        [op(1, 118.5, "105")],
        [received("C1", 0), received("OUT", 119.5, ask="106"), received("C3", 190)],
        marks=[ValorMark(at(119.9), D(700), at(122))],
    )
    short = position(direction=-1)
    pl = plan(stop="105", target="90")
    found = _tagged("S45", lambda: mundos(short, pl, m, TIEMPOS, Q, at(300), 24, series()))
    best, worst = found.rango
    assert found.acotados and best > worst, f"S45 | two ends: {found.rango}, {found.falta}"
    assert "OUT" not in found.peor.linea.libros, (
        "S45 | liquidated: the branch followed sells nothing"
    )
    assert found.soporte == {"C1", "OUT"}, f"S45 | the best end rests on it: {found.soporte}"
    # Not liquidated in that one: its mark counts until the exit, and what competes with it.
    liquidation = [
        v for v in found.peor.tabla if v.uso is Uso.DESCARTE and v.motivo == "liquidacion"
    ]
    assert [v.hasta for v in liquidation] == [compite_hasta(at(120.8), TIEMPOS.delta)], (
        f"S45 | {liquidation}"
    )


def test_the_books_of_every_version_are_judged_too() -> None:
    """The versions that cross the stop before 20 s sell at 99 on C1 or at 90 on C0; the one booked
    is the worst. The best rests on C1, and the line observed on C2."""
    books = [
        received("C1", 0),
        received("C0", 5, bid="90"),
        received("B9", 12, bid="93"),
        received("C2", 21, bid="94.5"),
        received("C3", 40),
    ]
    found = worlds(market(STOP_OPS, books), series({minute(0): discrepant(minimos=("95", "94"))}))
    assert found.rango == (D(-2), D(-20)), f"S45 | at 99 or at 90: {found.rango}"
    assert found.soporte == {"C1", "C0", "B9", "C2"}, f"S45 | each version has its book: {found}"
    states: dict[str, str | None] = dict.fromkeys(found.soporte, "valida")
    s = series({minute(0): discrepant(minimos=("95", "94"))})
    for book in sorted(found.soporte - {*found.peor.linea.soporte}):
        waits("S45", lambda book=book: judged(found, s, {**states, book: None}))
        bad = judged(found, s, {**states, book: "invalida"})
        assert bad.criterios.f3 is Criterio.FALLA, f"S45 | {book}, of another version: {bad}"


def test_the_books_of_a_correction_stay_when_the_evidence_leaves_it_out() -> None:
    """At 45, a version of minute 0 sold at 90 on C0: what is booked moves there. Then its state
    arrives, and nothing was sold at 90: what is retained does not improve, and still rests on
    C0; so does it after a restart."""
    books = [
        received("C1", 0),
        received("C0", 5, bid="90"),
        received("C2", 21, bid="94.5"),
        received("C3", 40),
    ]
    m, case = market(STOP_OPS, books), caso(position(), plan())
    doubt = series({minute(0): discrepant(minimos=("95", "94"))})
    one = _tagged("S45", lambda: iniciar(case, m.conocido(at(45)), at(45), doubt))
    two = _tagged("S45", lambda: avanzar(one.vivo, case, m.conocido(at(200)), at(200), doubt))
    assert two.retenido == D(-20) and two.vivo.corregidos == {"C1", "C0"}, (
        f"S45 | corrected: {two.retenido}, {two.vivo.corregidos}"
    )
    three = _tagged("S45", lambda: avanzar(two.vivo, case, m, at(250), series()))
    assert three.mundos.rango == (D(-11), D(-11)) and three.retenido == D(-20), (
        "S45 | the evidence says -11 now, and what is retained never improves"
    )
    assert three.mundos.soporte == {"C1", "C2"} and three.libros == {"C0", "C1", "C2"}, (
        f"S45 | what is retained rests on C0: {sorted(three.libros)}"
    )
    valid = dict.fromkeys(("C1", "C2", "C3"), "valida")
    assert clasificar(three, case, series(), {**valid, "C0": "invalida"}).criterios.f3 is (
        Criterio.FALLA
    ), "S45 | F3 judges it"
    again = _tagged("S45", lambda: _retomado(three, case, m))
    assert again == three.vivo and again.corregidos == {"C1", "C0"}, "S45 | and after a restart"


def test_the_windows_go_on_while_something_competes_with_their_end() -> None:
    """The exit cancels the target at 72.2; with ±1 s, an operation of up to 121 is not known to
    come after it, so the target may have sold in the first second of minute 2 (F5E2C-07)."""
    books = [received(name, s) for name, s in (("C1", 0), ("C2", 60), ("C3", 190), ("C4", 260))]
    m = market([op(1, 10, "100"), op(2, 70, "95")], books)
    sim = of(m, plan())
    last = compite_hasta(at(72.2), TIEMPOS.delta)
    assert last == at(121) - timedelta(microseconds=1), f"S35 | the last that competes: {last}"
    ends = [
        v.hasta for v in ventanas(sim, plan(), TIEMPOS, True, at(300), m) if v.uso is Uso.DESCARTE
    ]
    assert ends == [at(72), last, last], f"S45 | trigger, cancellation and closing: {ends}"
    found = worlds(m, series({minute(2): PROBABLE}))
    alone = worlds(with_ops(m, extra(120.5, "111", 9)), series())
    late = worlds(with_ops(m, extra(121.5, "111", 9)), series())
    assert alone.rango[0] > late.rango[0] == found.peor.linea.posicion.res, "S45 | only the first"
    assert found.acotados and found.rango == alone.rango, f"S45 | {found.rango}, {alone.rango}"
    assert not worlds(m, series({minute(3): PROBABLE})).dudosos, (
        "S45 | nothing competes in minute 3"
    )
