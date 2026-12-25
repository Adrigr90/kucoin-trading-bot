"""An operation with two versions (F5E5B-09 and 10, S44) against the two realities that they leave:
with a bound, the position does the same in both. ``test_mundos.py`` has the fixed cases."""

from __future__ import annotations

from dataclasses import replace

from hypothesis import example, given, settings
from hypothesis import strategies as st

from kbot.sim.motor import SalidaPlan, Variante
from kbot.sim.ordenes import Operacion
from kbot.sim.resultado import rango
from tests.unit.sim.test_motor import D, at, market, op, plan, received
from tests.unit.sim.test_mundos import LEVEL, line, worlds
from tests.unit.sim.test_resultado import series

PRICES = ("93", "94", "97", "98", "99", "100", "102", "109", "110", "111", "112")
TIMES = st.integers(4, 200)
ON_TIME = [2] * 9


def _op(n: int, tau: float, price: str, late: float) -> Operacion:
    known = at(tau + late)
    return replace(op(n, tau, price), disponible_en=known, t_lib=known)


@settings(max_examples=250, deadline=None)
@given(
    st.lists(
        st.tuples(TIMES, st.sampled_from(PRICES)), min_size=2, max_size=8, unique_by=lambda x: x[0]
    ),
    st.integers(0, 7),
    st.tuples(TIMES, st.sampled_from(PRICES)),
    st.booleans(),
    st.none() | TIMES,
    st.lists(st.integers(0, 30), min_size=9, max_size=9),
)
@example([(20, "101"), (90, "111")], 0, (21, "94"), False, None, ON_TIME)
@example([(50, "97"), (200, "97")], 0, (50, "99"), True, None, ON_TIME)
@example([(40, "97"), (50, "99"), (200, "97")], 1, (30, "99"), True, None, ON_TIME)
@example([(10, "111"), (15, "100"), (60, "100")], 1, (5, "100"), False, 20, [20, *ON_TIME[1:]])
def test_with_a_bound_either_version_gives_the_same(
    seen: list[tuple[int, str]],
    which: int,
    other: tuple[int, str],
    look: bool,
    leaves: int | None,
    late: list[int],
) -> None:
    """The two realities, each with one of the versions as if it were the only one: with a bound,
    the position does the same in both, whichever is true, and its range is the same. With
    ``leaves``, an exit is decided then; and each operation is received ``late``."""
    seen = sorted(seen)
    which %= len(seen)
    pl = LEVEL if look else plan()
    if leaves is not None:
        pl = replace(pl, salidas=(SalidaPlan("x", at(leaves), "tiempo", D(2)),))
    books = [received("C1", 0), received("C2", 60, bid="97"), received("C3", 130, bid="90")]
    ops = [_op(n, tau, price, late[n - 1]) for n, (tau, price) in enumerate(seen, start=1)]
    two = (ops[which], _op(which + 1, *other, late[-1]))
    first, second = sorted(two, key=lambda o: o.disponible_en)
    ops[which] = first  # the one received first is what the market has
    real = [
        line(
            market(sorted((*ops[:which], x, *ops[which + 1 :]), key=lambda o: o.tau), books), pl=pl
        )
        for x in (first, second)
    ]
    both = tuple(Variante(o.tau, o.precio, o.secuencia, o.disponible_en) for o in (first, second))
    found = worlds(replace(market(ops, books), variantes=both), series(), pl=pl)
    if found.acotados:
        res = [(x.posicion.res, rango(x)) for x in real]
        assert res[0] == res[1], (
            f"S44 | {res} with a bound: {seen}, {which}, {other}, {look}, {leaves}, {late}"
        )
