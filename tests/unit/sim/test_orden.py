"""The order of the events, their components and their branches (02 §7.2.6). Rule S20."""

from __future__ import annotations

import itertools
import os
from datetime import UTC, datetime, timedelta

import hypothesis.strategies as st
from hypothesis import HealthCheck, given, settings

from kbot.sim.orden import OrdenError, Suceso, cierre, componentes, orden_directo, ramas
from tests.unit.sim.reglas import rechaza

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
DELTA = timedelta(seconds=1)
B = 24


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def ids(component: list[Suceso]) -> set[str]:
    return {s.id for s in component}


def test_one_channel_with_a_continuous_sequence_is_ordered_by_its_sequence() -> None:
    a = Suceso("a", at(30), canal="last", secuencia=2)
    b = Suceso("b", at(30), canal="last", secuencia=1)
    assert orden_directo(a, b, DELTA) == 1, "S20 | the sequence orders one channel"
    assert componentes([a, b], DELTA) == [], "S20 | an ordered pair never competes"


def test_two_marks_of_one_minute_that_do_not_overlap_still_compete() -> None:
    a = Suceso("a", at(10), canal="last")
    b = Suceso("b", at(40), canal="mark")
    assert orden_directo(a, b, DELTA) is None, "S20 | non-overlapping marks are not an order"
    assert [ids(c) for c in componentes([a, b], DELTA)] == [{"a", "b"}], "S20 | they compete"
    assert ramas([a, b], [a, b], DELTA, B) == [("a", "b"), ("b", "a")], "S20 | both orders"


def test_the_minute_convention_takes_whole_minutes_in_their_order() -> None:
    a = Suceso("a", at(70), canal="mark")
    b = Suceso("b", at(10), canal="last")
    assert orden_directo(a, b, DELTA) == 1, "S20 | distinct whole minutes are ordered"
    edge = Suceso("e", at(59.5), canal="mark")  # touches minutes 0 and 1
    assert orden_directo(edge, Suceso("n", at(90), canal="last"), DELTA) is None, (
        "S20 | an instant across a minute competes with the minutes it touches"
    )
    assert orden_directo(edge, Suceso("l", at(130), canal="last"), DELTA) == -1, (
        "S20 | and is ordered with the minutes it does not touch"
    )


def test_the_causal_order_is_never_broken() -> None:
    decision = Suceso("decide", at(20))
    cancel = Suceso("cancela", at(20), antes=frozenset({"decide"}))
    assert orden_directo(decision, cancel, DELTA) == -1, "S20 | the decision comes first"
    assert componentes([decision, cancel], DELTA) == [], "S20 | a causal pair never competes"


def test_the_known_orders_are_closed_transitively() -> None:
    entry = Suceso("entrada", at(70))
    first = Suceso("op1", at(75), canal="last", secuencia=1, antes=frozenset({"entrada"}))
    second = Suceso("op2", at(80), canal="last", secuencia=2)
    assert orden_directo(entry, second, DELTA) is None, "S20 | no rule orders them directly"
    after = cierre([entry, first, second], DELTA)
    assert after["entrada"] == {"op1", "op2"}, "S20 | the closure orders the entry first"
    assert componentes([entry, first, second], DELTA) == [], "S20 | nothing competes"


def test_three_events_that_compete_have_six_branches_and_known_orders_remove_some() -> None:
    three = [
        Suceso(n, at(20 + i), canal=c)
        for i, (n, c) in enumerate([("stop", "last"), ("liq", "mark"), ("T1", None)])
    ]
    (component,) = componentes(three, DELTA)
    assert len(ramas(component, three, DELTA, B) or []) == 6, "S20 | three events, six branches"
    ordered = [
        Suceso("x1", at(20), canal="last", secuencia=1),
        Suceso("x2", at(25), canal="last", secuencia=2),
        Suceso("m", at(22), canal="mark"),
    ]
    (component,) = componentes(ordered, DELTA)
    got = ramas(component, ordered, DELTA, B)
    assert got == [("x1", "x2", "m"), ("x1", "m", "x2"), ("m", "x1", "x2")], (
        "S20 | the branches respect the known orders"
    )


def test_a_component_over_the_limit_is_unbounded_and_never_trimmed() -> None:
    four = [Suceso(f"e{i}", at(10 + i)) for i in range(4)]
    (component,) = componentes(four, DELTA)
    assert len(ramas(component, four, DELTA, 24) or []) == 24, "S20 | 24 branches fit in 24"
    assert ramas(component, four, DELTA, 23) is None, "S20 | over B_ramas, no branches at all"
    five = [Suceso(f"e{i}", at(10 + i)) for i in range(5)]
    (component,) = componentes(five, DELTA)
    assert ramas(component, five, DELTA, B) is None, "S20 | 120 branches are not enumerated"


def test_separate_components_and_the_pairs_whose_order_does_not_matter() -> None:
    events = [
        Suceso("a", at(10)),
        Suceso("b", at(20)),
        Suceso("c", at(70)),
        Suceso("d", at(80)),
    ]
    assert [ids(c) for c in componentes(events, DELTA)] == [{"a", "b"}, {"c", "d"}], (
        "S20 | the connected classes"
    )
    assert componentes(events, DELTA, cambia=lambda x, y: {x.id, y.id} != {"a", "b"}) == [
        [events[2], events[3]]
    ], "S20 | a pair whose order changes nothing does not compete"


def test_inconsistent_orders_are_refused() -> None:
    with rechaza("S20", OrdenError, "contradict"):
        orden_directo(
            Suceso("a", at(10), canal="last", secuencia=1, antes=frozenset({"b"})),
            Suceso("b", at(20), canal="last", secuencia=2),
            DELTA,
        )
    with rechaza("S20", OrdenError, "contradict"):
        orden_directo(Suceso("a", at(10), antes=frozenset({"b"})), Suceso("b", at(70)), DELTA)
    cycle = [
        Suceso("a", at(10), antes=frozenset({"c"})),
        Suceso("b", at(11), antes=frozenset({"a"})),
        Suceso("c", at(12), antes=frozenset({"b"})),
    ]
    with rechaza("S20", OrdenError, "before itself"):
        cierre(cycle, DELTA)
    with rechaza("S20", OrdenError, "own id"):
        cierre([Suceso("a", at(1)), Suceso("a", at(2))], DELTA)
    with rechaza("S20", OrdenError, "sequence"):
        cierre([Suceso("a", at(1), "last", 3), Suceso("b", at(2), "last", 3)], DELTA)
    with rechaza("S20", OrdenError, "at least 1"):
        ramas([Suceso("a", at(1))], [Suceso("a", at(1))], DELTA, 0)


# The oracle: written apart, from the rules of 02 §7.2.6, over brute-force permutations.

EXAMPLES = int(os.environ.get("KBOT_SIM_EXAMPLES", "300"))


def _minutes(moment: datetime) -> tuple[int, int]:
    lo = int((moment - DELTA - T0).total_seconds() // 60)
    hi = int((moment + DELTA - T0).total_seconds() // 60)
    return lo, hi


def _rules(a: Suceso, b: Suceso) -> set[bool]:
    """The verdicts "a before b" of every rule that applies to the pair."""
    out: set[bool] = set()
    if a.id in b.antes or b.id in a.antes:
        out.add(a.id in b.antes)
        if a.id in b.antes and b.id in a.antes:
            out.add(False)
    same = a.canal is not None and a.canal == b.canal
    if same and a.secuencia is not None and b.secuencia is not None:
        out.add(a.secuencia < b.secuencia)
    (a_lo, a_hi), (b_lo, b_hi) = _minutes(a.instante), _minutes(b.instante)
    if a_hi < b_lo or b_hi < a_lo:
        out.add(a_hi < b_lo)
    return out


@st.composite
def sucesos(draw: st.DrawFn) -> list[Suceso]:
    n = draw(st.integers(1, 6))
    out: list[Suceso] = []
    seqs: dict[str, int] = {}
    for i in range(n):
        canal = draw(st.sampled_from([None, "last", "mark"]))
        secuencia = None
        if canal is not None and draw(st.booleans()):
            secuencia = draw(st.integers(0, 4))
            if seqs.get(f"{canal}{secuencia}") is not None:
                secuencia = None
            else:
                seqs[f"{canal}{secuencia}"] = i
        moment = at(draw(st.sampled_from([5, 20, 59.5, 60.5, 70, 125])))
        antes = frozenset(f"s{j}" for j in range(n) if j != i and draw(st.integers(0, 9)) == 0)
        out.append(Suceso(f"s{i}", moment, canal, secuencia, antes))
    return out


@settings(max_examples=EXAMPLES, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(sucesos(), st.integers(1, 30))
def test_the_components_and_branches_against_a_brute_force(
    events: list[Suceso], limite: int
) -> None:
    pairs = list(itertools.combinations(events, 2))
    if any(len(_rules(a, b)) > 1 for a, b in pairs):
        with rechaza("S20", OrdenError):
            cierre(events, DELTA)
        return
    known = {
        (a.id, b.id) if _rules(a, b) == {True} else (b.id, a.id) for a, b in pairs if _rules(a, b)
    }
    orders = [
        p
        for p in itertools.permutations([e.id for e in events])
        if all(p.index(x) < p.index(y) for x, y in known)
    ]
    if not orders:
        with rechaza("S20", OrdenError):
            cierre(events, DELTA)
        return
    both = {
        frozenset((a.id, b.id))
        for a, b in pairs
        if {o.index(a.id) < o.index(b.id) for o in orders} == {True, False}
    }
    groups: list[set[str]] = [{e.id} for e in events]
    for pair in both:
        x, y = tuple(pair)
        gx = next(g for g in groups if x in g)
        gy = next(g for g in groups if y in g)
        if gx is not gy:
            gx |= gy
            groups.remove(gy)
    expected = sorted(sorted(g) for g in groups if len(g) > 1)
    try:
        got = componentes(events, DELTA)
    except OrdenError as error:
        raise AssertionError(f"S20 | consistent orders refused: {error}") from error
    assert sorted(sorted(ids(c)) for c in got) == expected, "S20 | the components"
    for component in got:
        names = ids(component)
        branches = {tuple(i for i in o if i in names) for o in orders}
        result = ramas(component, events, DELTA, limite)
        if len(branches) > limite:
            assert result is None, "S20 | over B_ramas, no branches at all"
        else:
            assert result is not None and set(result) == branches, "S20 | the branches"
            assert len(result) == len(branches), "S20 | each branch once"
