"""The attempts of an exit inside a component (02 §7.2.12, point 6; S37)."""

from __future__ import annotations

from decimal import Decimal as D

from kbot.sim.motor import Mercado, Simulacion, TasaFunding, ValorMark, simular
from kbot.sim.ordenes import Operacion
from tests.unit.sim.reglas import admite, sola
from tests.unit.sim.test_motor import TIEMPOS, Q, at, market, op, plan, position, received
from tests.unit.sim.test_mundos import line
from tests.unit.sim.test_vivo import thin

simular = admite("S37")(simular)
T_K = "funding:20261211T120200000000Z"


def late(seq: int, tau: float, price: str, seconds: float) -> Operacion:
    """An operation received long after it happened."""
    return Operacion(at(tau), D(price), seq, at(seconds), at(seconds))


def replay(m: Mercado, contracts: int, until: float = 300) -> Simulacion:
    return simular(position(), plan(contracts), m, TIEMPOS, Q, at(until), 24)


def settled(s: Simulacion) -> list[set[str]]:
    return [{p.suceso.id for p in a.partes} for a in s.asentados[1:]]


def numbers(s: Simulacion) -> dict[str, set[int]]:
    """Of each attempt of the component, the numbers it has in its branches."""
    component = sola("S37", s.resoluciones)
    found: dict[str, set[int]] = {}
    for rama in component.ramas or ():
        for paso in rama.pasos:
            if paso.suceso.id.startswith("stop:"):
                found.setdefault(paso.suceso.id, set()).add(paso.suceso.intento)
    return found


# A stop out one by one: 94 before a T_k of 120, 93 after it. The mark of T_k arrives when both
# are decided, so neither knows on which side it is.
BY_ONE = market(
    [op(1, 118, "95")],
    [received("C1", 0), thin("C2", 119, "94"), thin("C3", 121, "93"), thin("C4", 130, "92")],
    marks=[ValorMark(at(120), D(100), at(122))],
    funding=[TasaFunding(at(120), D("0.01"), at(150))],
)

# The target of 51 s is known at 60, with the stop already sold in part at 94 and at 93. The last
# book, that nobody uses, leaves every branch with the same liquidity.
CROSSED = market(
    [op(1, 50, "95"), late(2, 51, "111", 60)],
    [
        received("C1", 0),
        thin("C2", 52, "94"),
        thin("C3", 56, "93"),
        received("C4", 70, bid="92"),
        received("C5", 90),
    ],
)


def test_a_retry_that_competes_opens_the_component_again() -> None:
    s = replay(BY_ONE, 3)
    assert settled(s) == [{"cancelacion:t1"}, {T_K, "stop:1", "stop:2"}, {"stop:3"}], (
        f"S37 | the second attempt goes with the T_k, and the third, that knew it, alone. What "
        f"goes before the second and competes with nothing, first: {settled(s)}"
    )
    component = sola("S37", s.resoluciones)
    where = {r.orden.index(T_K) for r in component.ramas or ()}
    assert where == {0, 1, 2}, f"S37 | the T_k before both, between them and after both: {where}"


def test_an_attempt_that_finds_nothing_is_an_event_with_its_number() -> None:
    s = replay(CROSSED, 3)
    component = sola("S37", s.resoluciones)
    idle = [
        r
        for r in component.ramas or ()
        for p in r.pasos
        if p.suceso.id == "stop:2" and not p.eventos
    ]
    assert idle, "S37 | with the target first, nothing is left for the second attempt"
    assert all("stop:2" in r.orden for r in component.ramas or ()), "S37 | in every branch"


def test_the_number_of_an_attempt_is_its_place_among_the_decided() -> None:
    for name, m in (("T_k", BY_ONE), ("target", CROSSED)):
        found = numbers(replay(m, 3))
        assert found == {"stop:1": {1}, "stop:2": {2}}, f"S37 | {name}: the same in all: {found}"
    # The worst branch sells one in each attempt, and its rest goes out in the third.
    s = line(CROSSED, pl=plan(3))
    assert s.posicion.res == D("-21"), f"S37 | 94, 93 and 92: {s.posicion.res}"
    assert settled(s)[-1] == {"stop:3"}, f"S37 | the third, after two decided: {settled(s)}"
