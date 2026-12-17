"""What the bridge consumed later, in the simulator (02 §7.4.6, F5-E4a): the stop levels, the
``cierre`` exits and the entry at or past its stop.

Rules: S31 a stop level is valid from its consumption and never before, with the F4 rule at
its consumption, and never undoes a stop already triggered; S32 a consumed ``cierre`` acts at
``tau_c + lambda``, only reduces, does nothing once the system knows the position closed, and
is the one market exit of the position with the stop (the first decided runs); S33 the entry
at or past its stop triggers it when the entry is known, and the entry does not depend on the
target; S34 a plan that breaks the rules of the bridge is refused.

Times of the fixture: the entry acts at 1.2 s and is known at 1.7 s; q is 0.1 s, lambda
0.2 s; the last of an operation at tau is released at tau + 2 s."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import MotorError, NivelStop, SalidaPlan
from kbot.sim.ordenes import DisparoEntrada
from tests.unit.sim.reglas import rechaza
from tests.unit.sim.test_motor import (
    at,
    candles,
    market,
    op,
    plan,
    position,
    received,
    run,
    vela,
)


def levels(*pairs: tuple[float, str], fresh: float = 5) -> dict:
    return {
        "stops": tuple(NivelStop(at(s), D(level)) for s, level in pairs),
        "frescura": timedelta(seconds=fresh),
    }


def cierre(seconds: float, ident: str = "x1", cause: str = "tiempo") -> SalidaPlan:
    return SalidaPlan(ident, at(seconds), cause, D("2"))


def book(c: str, seconds: float, bids, asks=(("102", "50"),)) -> LibroRecibido:
    side = lambda levels: tuple(Nivel(D(p), D(q)) for p, q in levels)  # noqa: E731
    return LibroRecibido(Libro(c, side(bids), side(asks)), at(seconds), True)


def stop_order(sim):
    return next(o for o in sim.posicion.ordenes if o.tipo == "stop")


# S31: the stop levels.


def test_a_stop_level_is_valid_from_its_consumption_and_never_before() -> None:
    """98 from 20 s: 97 released at 12 s does not see it; 97.5 released at 27 s does."""
    m = market([op(1, 10, "97"), op(2, 25, "97.5")])
    sim = run(position(), replace(plan(), **levels((20, "98"))), m)
    d = sim.disparo
    assert d is not None and (d.instante, d.cruce) == (at(27), at(25)), (
        "S31 | the level judges what is released after its consumption, never before"
    )
    early = run(position(), replace(plan(), **levels((20, "98"))), m, until=22)
    assert early.disparo is None and stop_order(early).precio == D("98"), (
        "S31 | from 20 s the supervised stop is at 98"
    )
    assert stop_order(early).estado == "supervisado", "S31 | still supervised"


def test_a_fresh_last_already_past_the_new_level_triggers_it_at_its_consumption() -> None:
    """The last released at 19 s is 97 (tau 17 s): fresh within 3 s, stale within 2 s."""
    m = market([op(1, 17, "97")])
    sim = run(position(), replace(plan(), **levels((20, "98"), fresh=3)), m)
    d = sim.disparo
    assert d is not None and (d.instante, d.cruce) == (at(20), at(17)), (
        "S31 | a fresh last past the new level triggers it at its consumption"
    )
    stale = run(position(), replace(plan(), **levels((20, "98"), fresh=2)), m)
    assert stale.disparo is None and not stale.posicion.cerrada, (
        "S31 | a stale one does not: the level waits for the next operation"
    )


def test_an_operation_that_crosses_during_the_wait_is_seen_by_the_stop_before() -> None:
    """94 at tau 18 s, released at 20 s: the stop at 95 is still valid then."""
    m = market([op(1, 18, "94")])
    sim = run(position(), replace(plan(), **levels((20, "98"), fresh=1)), m)
    d = sim.disparo
    assert d is not None and (d.instante, d.cruce) == (at(20), at(18)), (
        "S31 | the stop before the consumption sees what is released up to it"
    )


def test_a_stop_already_triggered_goes_on_and_a_new_level_does_not_undo_it() -> None:
    """Triggered at 12 s with no book until 40 s; the level of 13 s finds it on its way."""
    proofs = [at(s) for s in range(0, 7)] + [at(40)]
    books = [received("C1", 0), received("C2", 40, bid="93")]
    m = market([op(1, 10, "95")], books, proofs)
    sim = run(position(), replace(plan(), **levels((13, "98"))), m, until=30)
    assert sim.disparo is not None and sim.disparo.instante == at(12), "S31 | triggered at 12 s"
    order = stop_order(sim)
    assert order.precio == D("95") and order.estado != "supervisado", (
        "S31 | a new level does not undo a stop already triggered"
    )


def test_with_candles_a_level_judges_from_the_candle_of_its_minute_as_a_precaution() -> None:
    """98 from 70 s: minute 0 (low 97) is wholly before it; minute 1 (low 97.5) contains it."""
    velas = [vela(0, "101", "97", 61), vela(1, "101", "97.5", 121)]
    sim = run(position(), replace(plan(), **levels((70, "98"))), candles(velas))
    d = sim.disparo
    assert d is not None and d.precautoria and (d.instante, d.cruce) == (at(121), at(70)), (
        "S31 | the candle of the minute of its consumption, from it, as a precaution"
    )


# S32: the consumed cierre exits.


def test_a_consumed_cierre_acts_at_its_tau_c_plus_lambda() -> None:
    books = [received("C1", 0), received("C2", 19, bid="101")]
    sim = run(position(), replace(plan(), salidas=(cierre(20),)), market(books=books))
    assert sim.salida == "x1" and sim.disparo is None, "S32 | the exit ran for the cierre"
    exits = [a for a in sim.asentados if a.suceso.startswith("x1:")]
    assert [a.t_eco for a in exits] == [at(20.2)], "S32 | at tau_c + lambda, once"
    assert sim.posicion.cerrada and sim.posicion.res == D("2"), "S32 | two contracts at 101"


def test_a_cierre_once_the_system_knows_the_position_closed_does_nothing() -> None:
    """The target executes at 10 s (released at 12 s, known at 12.5 s)."""
    m = market([op(1, 10, "111")])
    late = run(position(), replace(plan(), salidas=(cierre(30),)), m)
    assert late.salida is None and late.posicion.res == D("20"), (
        "S32 | the system knew it closed: the cierre does nothing"
    )
    early = run(position(), replace(plan(), salidas=(cierre(11),)), m)
    assert early.posicion.cerrada and early.posicion.res in (D("20"), D("-2")), (
        "S32 | consumed before it knew, in the same minute: one of them closes it, never both"
    )


def test_a_partial_exit_of_a_cierre_waits_for_a_new_book_and_closes_the_rest() -> None:
    books = [received("C1", 0), book("C2", 19, [("101", "1")]), received("C3", 25, bid="102")]
    pl = replace(plan(), salidas=(cierre(20),))
    sim = run(position(), pl, market(books=books))
    exits = [a for a in sim.asentados if a.suceso.startswith("x1:")]
    assert [a.t_eco for a in exits] == [at(20.2), at(25.2)], "S32 | the rest with a new book"
    assert sim.posicion.cerrada and sim.posicion.res == D("3"), "S32 | 1 at 101 and 1 at 102"
    waiting = run(position(), pl, market(books=books), until=22)
    assert len(waiting.posicion.ordenes) == 1, (
        "S32 | the cierre ends the stop and cancels the target: only its exit is left"
    )
    (order,) = waiting.posicion.ordenes
    assert (order.id, order.tipo, order.estado, order.pendiente) == (
        "x1",
        "salida",
        "pendiente",
        D("1"),
    ), "S32 | the exit order waits with its rest"


def test_one_market_exit_at_a_time_the_first_decided_runs() -> None:
    """The stop triggers at 12 s and is decided at 12.1 s."""
    m = market([op(1, 10, "95")])
    tie = run(position(), replace(plan(), salidas=(cierre(12.1),)), m)
    assert tie.disparo is not None and tie.salida is None, "S32 | on a tie, the stop"
    first = run(position(), replace(plan(), salidas=(cierre(12.05),)), m)
    assert first.salida == "x1" and first.disparo is None, "S32 | the cierre decided first"
    assert [a.t_eco for a in first.asentados if a.suceso.startswith("x1:")] == [at(12.25)], (
        "S32 | and the stop adds nothing"
    )


def test_a_cierre_ends_the_stop_and_cancels_the_target() -> None:
    """No book from 16 s to 200 s: the cierre of 20 s waits; 111 and 94 come two minutes
    later, so their order with the cancellation is known (§7.2.6)."""
    proofs = [at(s) for s in range(0, 16)] + [at(200)]
    books = [received("C1", 0), received("C2", 200)]
    m = market([op(1, 125, "111"), op(2, 126, "94")], books, proofs)
    sim = run(position(), replace(plan(), salidas=(cierre(20),)), m, until=130)
    assert sim.disparo is None and not sim.posicion.cerrada, (
        "S32 | neither the target nor the stop act once the cierre is decided"
    )
    assert [o.id for o in sim.posicion.ordenes] == ["x1"], "S32 | only the exit order is live"


# S33: the entry at or past its stop.


def test_an_entry_at_or_past_its_stop_triggers_it_when_the_entry_is_known() -> None:
    sim = run(position(), plan(stop="100"), market())
    d = sim.disparo
    assert isinstance(d, DisparoEntrada) and (d.instante, d.cruce) == (at(1.7), at(1.2)), (
        "S33 | P_e = 100 at the stop: triggered at t_con"
    )
    assert run(position(), plan(stop="99.99"), market()).disparo is None, "S33 | before it: no"
    two = [book("C1", 0, [("99", "50")], [("100", "1"), ("101", "1")])]
    sim = run(position(), plan(stop="100.4"), market(books=two))
    assert sim.entrada_media == (D("201"), D("2")) and sim.disparo is None, (
        "S33 | P_e is the mean of both levels, 100.5, past 100.4"
    )
    assert isinstance(
        run(position(), plan(stop="100.5"), market(books=two)).disparo, DisparoEntrada
    ), "S33 | and at 100.5 it is at the stop"
    short = run(position(direction=-1), plan(stop="99"), market())
    assert isinstance(short.disparo, DisparoEntrada), "S33 | a short sold at 99, its stop 99"
    assert run(position(direction=-1), plan(stop="99.01"), market()).disparo is None, (
        "S33 | a short below its stop: no"
    )


def test_the_entry_is_the_same_with_or_without_the_target() -> None:
    a = run(position(), plan(), market())
    b = run(position(), plan(target=None), market())
    assert a.entrada == b.entrada and a.entrada_media == b.entrada_media, (
        "S33 | the entry does not depend on the target"
    )
    assert repr(a.asentados[0].eventos) == repr(b.asentados[0].eventos), (
        "S33 | the same events, byte for byte"
    )


# S34: a plan that breaks the rules of the bridge.


def test_a_plan_that_breaks_the_rules_of_the_bridge_is_refused() -> None:
    m = market()
    wrong = {
        "a level that does not get closer": levels((20, "94")),
        "a level equal to the stop": levels((20, "95")),
        "a level before the entry is known": levels((1.7, "98")),
        "levels out of order": levels((30, "97"), (20, "98")),
        "a level that moves back": levels((20, "98"), (30, "97")),
        "levels without the freshness": {"stops": (NivelStop(at(20), D("98")),)},
        "a cierre with the stop's id": {"salidas": (cierre(20, "s1"),)},
        "a cierre with a colon": {"salidas": (cierre(20, "x:1"),)},
        "a cierre before the entry is known": {"salidas": (cierre(1.7),)},
        "a cierre with an unknown cause": {"salidas": (cierre(20, cause="otra"),)},
        "a cierre of nothing": {"salidas": (replace(cierre(20), cantidad=D("0")),)},
        "cierres out of order": {"salidas": (cierre(30), cierre(20, "x2"))},
        "two cierres with one id": {"salidas": (cierre(20), cierre(30))},
    }
    for case, fields in wrong.items():
        with rechaza(f"S34 | {case}", MotorError):
            run(position(), replace(plan(), **fields), m)
    with rechaza("S34 | a short's level above the stop before", MotorError):
        run(position(direction=-1), replace(plan(stop="105"), **levels((20, "106"))), m)
    sim = run(position(direction=-1), replace(plan(stop="105"), **levels((20, "104"))), m)
    assert sim.disparo is None, "S34 | a short's level below it is accepted"
