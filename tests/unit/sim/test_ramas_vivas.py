"""The memories of each branch and the branches that go on by themselves (02 §7.2.6;
F5E2A-13, F5E2A-14): two branches with the same balances but another trigger, order state or
pending attempt have different futures, and a component without a bound gets one when its
branches, each with its own orders, reach the same residual state later."""

from __future__ import annotations

from decimal import Decimal as D

from kbot.ledger.events import Correccion
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import Memoria, aplicar_suceso, estado_residual
from tests.unit.sim.test_motor import at, market, plan, position, received, run
from tests.unit.sim.test_vivo import balances, first, followed, ledger, step

# One contract of bid at 95, at 11: a stop exit of two contracts leaves one pending.
PARTIAL = LibroRecibido(Libro("PART", (Nivel(D(95), D(1)),), (Nivel(D(100), D(50)),)), at(11), True)


def _opened():
    return run(position(), plan(target=None), market(), 5).posicion


def test_another_trigger_order_state_or_attempt_is_another_residual_state() -> None:
    p = _opened()
    base = estado_residual(p, frozenset())
    trigger = aplicar_suceso(p, Memoria("d", at(6), "s1", "disparado", disparo=at(6))).posicion
    placed = aplicar_suceso(p, Memoria("c", at(6), "s1", "colocado", 1)).posicion
    waiting = aplicar_suceso(p, Memoria("p", at(6), "s1", "pendiente", 1)).posicion
    again = aplicar_suceso(p, Memoria("p2", at(6), "s1", "pendiente", 2)).posicion
    states = [estado_residual(x, frozenset()) for x in (trigger, placed, waiting, again)]
    assert p.abierto == trigger.abierto == placed.abierto == waiting.abierto, "S26 | same balance"
    assert len({base, *states}) == 5, "S26 | trigger, state and attempt set the futures apart"
    # The same order state since the same instant, crossed at another tau: another future.
    other = aplicar_suceso(p, Memoria("d", at(6), "s1", "disparado", disparo=at(5))).posicion
    assert [o.estado for o in other.ordenes] == [o.estado for o in trigger.ordenes], (
        "S26 | same states"
    )
    assert estado_residual(other, frozenset()) != states[0], "S26 | the trigger is a memory"


def test_the_orders_are_supervised_from_the_entry_and_the_target_active_from_t_act() -> None:
    # t_x0 = 1.2 s, t_con0 = 1.7 s, t_act = 1.9 s.
    before = run(position(), plan(), market(), 1.8).posicion
    after = run(position(), plan(), market(), 5).posicion
    assert [(o.id, o.estado, o.desde) for o in before.ordenes] == [
        ("s1", "supervisado", at(1.7)),
        ("t1", "colocado", at(1.7)),
    ], "S26 | the stop supervised and the target placed at t_con0"
    assert [(o.id, o.estado, o.desde) for o in after.ordenes] == [
        ("s1", "supervisado", at(1.7)),
        ("t1", "activo", at(1.9)),
    ], "S26 | the target active from t_act"


def test_a_partial_exit_keeps_the_trigger_the_attempt_and_its_pending_rest() -> None:
    m = market([Operacion(at(20), D(95), 1, at(22), at(22))], [received("C1", 0), PARTIAL])
    s = run(position(), plan(target=None), m, 30)
    assert s.disparo is not None and s.disparo.cruce == at(20), "S26 | the trigger at its crossing"
    assert s.posicion.abierto == 1, "S26 | one contract of two exited"
    assert s.posicion.stop_disparado == at(20), "S26 | the trigger is a memory of the position"
    assert [(o.id, o.estado, o.intento, o.pendiente) for o in s.posicion.ordenes] == [
        ("s1", "pendiente", 1, D(1))
    ], "S26 | the stop waits for a new book with its rest"


# Two contracts long at 100, the target at 110 crossed at 10 and the stop at 95 known at 11,
# with the partial book: the orderings of target, cancellation and stop leave branches closed
# and others with one contract. LATER (70) exits that one at 94; FRESH (80) renews the book.
OPS = [Operacion(at(9), D(95), 1, at(11), at(11)), Operacion(at(10), D(111), 2, at(12), at(12))]
LATER = received("LATER", 70, bid="94")
RECOVERY = market(OPS, [received("C1", 0), PARTIAL, LATER, received("FRESH", 80)])


def test_a_component_without_a_bound_gets_one_when_its_branches_close_later() -> None:
    early = run(position(), plan(), RECOVERY, 20)
    (r,) = early.resoluciones
    assert not r.acotada and early.sin_cota, "S27 | some branches still have a contract open"
    # The cancellation competes with the crossing alone: of the six orderings, four branches.
    assert r.ramas is not None, "S27 | enumerated"
    assert sorted(b.posicion.abierto for b in r.ramas if b.posicion) == [0, 0, 1, 1], (
        "S27 | two closed, two with a contract"
    )
    # Closed at 70, but LATER is still the last book: what each branch took of it differs.
    middle = run(position(), plan(), RECOVERY, 75)
    assert not middle.resoluciones[0].acotada, "S27 | the consumed liquidity sets them apart"
    late = run(position(), plan(), RECOVERY, 100)
    (r,) = late.resoluciones
    assert r.acotada and not late.sin_cota, "S27 | the branches went on and closed alike"
    assert (r.mejor, r.peor) == (D(20), D(-11)), "S27 | the target, or one at 95 and one at 94"
    assert r.eleccion is not None and r.peor_rama is not None and r.peor_rama != r.eleccion, (
        "S27 | bounded later by another branch"
    )
    assert late.posicion.res == D(5), "S27 | the line followed: one at 95, one at 110"


def test_the_followed_line_moves_to_the_worst_branch_with_one_correction() -> None:
    p = position()
    one = first(p, plan(), RECOVERY, 20)
    assert one.vivo.bloqueada, "S27 | without a bound, the account takes no risk"
    two = step(one, p, plan(), RECOVERY, 75)
    assert two.revision is None and two.vivo.bloqueada, "S27 | still blocked at 75"
    three = step(two, p, plan(), RECOVERY, 100)
    assert three.revision is not None and three.revision.desenlace == "corregida", (
        "S27 | a correction"
    )
    fixes = [e for e in three.eventos if isinstance(e, Correccion)]
    assert len(fixes) == 1, "S27 | one corrective entry to the worst branch"
    assert not three.vivo.bloqueada, "S27 | the bound ends the block"
    assert three.libre.posicion.res == three.retenido == D(-11), "S27 | the worst branch"
    assert balances(ledger(p, one, two, three)) == balances(followed(three)), (
        "S24 | what is booked is the line followed"
    )
    four = step(three, p, plan(), RECOVERY, 130)
    assert four.revision is None and four.eventos == (), "S27 | the correction is applied once"
    assert not four.vivo.bloqueada, "S27 | the bound holds"
