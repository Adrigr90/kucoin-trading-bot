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
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    Context,
    Inexact,
    Rounded,
    localcontext,
)
from decimal import Decimal as D

from kbot.ledger.book import Book
from kbot.ledger.events import Apertura, Reserva
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Comision, Libro, Nivel, Spot
from kbot.sim.motor import MotorError, NivelStop, Plan, SalidaPlan
from kbot.sim.ordenes import DisparoEntrada
from kbot.sim.posicion import Posicion
from kbot.sim.resultado import ventanas
from tests.unit.sim.reglas import rechaza
from tests.unit.sim.test_motor import (
    T0,
    TIEMPOS,
    at,
    book_,
    candles,
    market,
    op,
    plan,
    position,
    received,
    run,
    vela,
)
from tests.unit.sim.test_vivo import balances, first, followed, ledger, step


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


def test_one_market_exit_at_a_time_the_first_known_runs() -> None:
    """The crossing of the stop is known at 12 s, when the line books it (decided at 12.1 s):
    a cierre consumed after it finds the stop on its way (F5E4A-02)."""
    m = market([op(1, 10, "95")])
    tie = run(position(), replace(plan(), salidas=(cierre(12),)), m)
    assert tie.disparo is not None and tie.salida is None, "S32 | on a tie, the stop"
    later = run(position(), replace(plan(), salidas=(cierre(12.05),)), m)
    assert later.disparo is not None and later.salida is None, "S32 | the stop known first"
    first = run(position(), replace(plan(), salidas=(cierre(11.95),)), m)
    assert first.salida == "x1" and first.disparo is None, "S32 | the cierre known first"
    assert [a.t_eco for a in first.asentados if a.suceso.startswith("x1:")] == [at(12.15)], (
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
        "a level before the entry is known": levels((1.6, "98")),
        "levels out of order": levels((30, "97"), (20, "98")),
        "a level that moves back": levels((20, "98"), (30, "97")),
        "levels without the freshness": {"stops": (NivelStop(at(20), D("98")),)},
        "a cierre with the stop's id": {"salidas": (cierre(20, "s1"),)},
        "a cierre with a colon": {"salidas": (cierre(20, "x:1"),)},
        "a cierre before the entry is known": {"salidas": (cierre(1.6),)},
        "a cierre with an unknown cause": {"salidas": (cierre(20, cause="otra"),)},
        "a cierre of nothing": {"salidas": (replace(cierre(20), cantidad=D("0")),)},
        "a cierre of less than is open": {"salidas": (replace(cierre(20), cantidad=D("1")),)},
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

    # The entry is known at 1.7 s: what is consumed then, and two consumptions with the same
    # reading, in the order they were emitted (F5E4A-05).
    def accepted(case: str, fields: dict):
        try:
            return run(position(), replace(plan(), **fields), m)
        except MotorError as error:
            raise AssertionError(f"S34 | {case}: refused ({error})") from error

    at_entry = accepted("a cierre at the entry", {"salidas": (cierre(1.7),)})
    assert at_entry.salida == "x1", "S34 | a cierre consumed when the entry is known"
    same = accepted("levels at one reading", levels((1.7, "96"), (20, "97"), (20, "98")))
    assert same.disparo is None, "S34 | levels at the entry and two with the same reading"
    two = accepted("cierres at one reading", {"salidas": (cierre(20), cierre(20, "x2"))})
    assert two.salida == "x1", "S34 | two cierres with the same reading: the first emitted"
    more = accepted("a cierre of more", {"salidas": (replace(cierre(20), cantidad=D("3")),)})
    assert more.posicion.cerrada and more.salida == "x1", "S34 | a cierre of more than is open"


# F5E4A-02 and F5E4A-04: the prefix and the window of the stop.


def test_what_is_consumed_after_the_horizon_changes_nothing_before_it() -> None:
    """A level of 98 consumed at 20 s with 97 released at 19 s; a cierre consumed at 12.05 s
    after the crossing of the stop is known at 12 s."""
    pl = replace(plan(), **levels((20, "98"), fresh=3))
    m = market([op(1, 17, "97")])
    early = run(position(), pl, m, until=19)
    cut = run(position(), replace(pl, stops=()), m, until=19)
    assert early.disparo is None and early.posicion == cut.posicion, (
        "S31 | a level consumed after the horizon does not exist yet"
    )
    later = run(position(), pl, m, until=25)
    assert later.disparo is not None and later.disparo.instante == at(20), "S31 | then it acts"
    pending = run(position(), replace(plan(), salidas=(cierre(20),)), market(), until=10)
    alone = run(position(), plan(), market(), until=10)
    assert pending.salida is None and pending.posicion == alone.posicion, (
        "S32 | a cierre consumed after the horizon does not exist yet"
    )
    m = market([op(1, 10, "95")])
    for until in (12.02, 12.05, 30):
        full = run(position(), replace(plan(), salidas=(cierre(12.05),)), m, until=until)
        alone = run(position(), plan(), m, until=until)
        assert full.disparo is not None and full.disparo == alone.disparo, (
            f"S32 | at {until} s: the trigger known at 12 s stays"
        )
        assert full.posicion == alone.posicion, f"S32 | at {until} s: the same line"


def test_a_cierre_consumed_later_changes_nothing_booked_in_the_live_mode() -> None:
    m = market([op(1, 10, "95")])
    full = replace(plan(), salidas=(cierre(12.05),))
    one = first(position(), plan(), m, 12.02)
    two = step(one, position(), full, m, 30)
    alone = first(position(), full, m, 30)
    assert two.revision is None, "S32 | no revision: nothing booked changes"
    assert balances(ledger(position(), one, two)) == balances(followed(alone)), (
        "S32 | the steps book what one step books"
    )


def test_a_consumed_cierre_ends_the_window_of_the_stop() -> None:
    """The cierre of 20 s waits for a book until 200 s: the stop is not live after 20 s."""
    pl = replace(plan(target=None), salidas=(cierre(20),))
    proofs = [at(s) for s in range(0, 16)] + [at(200)]
    m = market(books=[received("C1", 0), received("C2", 200)], proofs=proofs)
    sim = run(position(), pl, m, until=300)
    stops = [w for w in ventanas(sim, pl, TIEMPOS.lam, True, at(300), m) if w.motivo == "stop"]
    assert stops and all(w.hasta <= at(20) for w in stops), (
        "S32 | the window of the stop ends at the consumption of the cierre"
    )


# F5E4A-06 and F5E4A-07: the order of the levels of one reading, and the trigger among them.


def _stop_order(sim):
    return next(o for o in sim.posicion.ordenes if o.tipo == "stop")


def test_levels_of_one_reading_apply_in_the_order_they_were_emitted() -> None:
    """Up to ten levels consumed at 20 s, from 96 to 105 (from 104 down to 95 for a short):
    each prefix of them leaves the last one, so every transition is in its order."""
    for direction, stop, delta in ((1, "95", 1), (-1, "105", -1)):
        base = plan() if direction == 1 else plan(stop=stop)
        for n in range(1, 11):
            pairs = [(20, str(D(stop) + delta * k)) for k in range(1, n + 1)]
            sim = run(position(direction=direction), replace(base, **levels(*pairs)), market())
            assert _stop_order(sim).precio == D(pairs[-1][1]), (
                f"S31 | {n} levels at one reading ({direction}): the last emitted"
            )


def test_a_level_of_the_same_reading_does_not_move_a_stop_already_triggered() -> None:
    """No admissible book after 20 s: the exit waits and the order keeps its price."""
    proofs = [at(s) for s in range(0, 16)]
    books = [received("C1", 0)]
    # 94 released at 20 s triggers the stop of 95, judged before the level of 98 consumed then.
    m = market([op(1, 18, "94")], books, proofs)
    sim = run(position(), replace(plan(), **levels((20, "98"), fresh=1)), m, until=21)
    assert sim.disparo is not None and sim.disparo.nivel == D("95"), "S31 | the stop before"
    order = _stop_order(sim)
    assert (order.precio, order.estado) != (D("98"), "supervisado") and order.precio == D("95"), (
        "S31 | the level of 98 finds it triggered: the price of 95 stays"
    )
    # 95.5, fresh at 20 s, triggers the level of 96; the level of 98 of the same reading after.
    m = market([op(1, 17.9, "95.5")], books, proofs)
    sim = run(position(), replace(plan(), **levels((20, "96"), (20, "98"), fresh=3)), m, until=21)
    assert sim.disparo is not None and sim.disparo.nivel == D("96"), "S31 | the first level"
    assert _stop_order(sim).precio == D("96"), "S31 | the next level keeps it at 96"
    # The short, the same two traces mirrored.
    short = replace(plan(stop="105", target="90"), **levels((20, "102"), fresh=1))
    m = market([op(1, 18, "106")], books, proofs)
    sim = run(position(direction=-1), short, m, until=21)
    assert _stop_order(sim).precio == D("105"), "S31 | a short: the price of 105 stays"
    short = replace(plan(stop="105", target="90"), **levels((20, "104"), (20, "102"), fresh=3))
    m = market([op(1, 17.9, "104.5")], books, proofs)
    sim = run(position(direction=-1), short, m, until=21)
    assert _stop_order(sim).precio == D("104"), "S31 | a short: the next level keeps it at 104"


# F5E4B-05: in Spot, the gate authorizes what is open rounded down to the step.
ETH = Spot("ETH", D("0.01"), D("0.01"), D("0"))
BASE_FEE = Comision(D("0.001"), "conjunto:prueba")


def spot_position() -> Posicion:
    book = book_(Book(), Apertura(T0, "apertura", D("10000")))
    return Posicion("p", ETH, 1, book_(book, Reserva(T0, "reserva", "o1", "p", D("1000"))))


def spot_plan(cantidad: str | None = None) -> Plan:
    base = replace(plan(contracts=1, target=None), comision=BASE_FEE)
    if cantidad is None:
        return base
    return replace(base, salidas=(replace(cierre(30), cantidad=D(cantidad)),))


def test_a_spot_cierre_authorizes_what_can_be_sold_and_the_rest_goes_to_dust() -> None:
    """A buy of 1 with a fee of 0.001 in base leaves 0.999: the gate authorizes 0.99."""
    m = market()
    assert run(spot_position(), spot_plan(), m).posicion.abierto == D("0.999"), "S34 | open"
    try:
        sim = run(spot_position(), spot_plan("0.99"), m)
    except MotorError as error:
        raise AssertionError(f"S34 | 0.99 of 0.999 refused ({error})") from error
    sold = [e for a in sim.asentados for e in a.eventos if type(e).__name__ == "VentaSpot"]
    assert sim.posicion.cerrada and sum(e.q for e in sold) == D("0.99"), "S32 | 0.99 sold"
    assert sold[-1].min_base == D("0.01"), "S32 | the residue of 0.009, below u, to dust"
    with rechaza("S34 | a Spot cierre of less than can be sold", MotorError):
        run(spot_position(), spot_plan("0.98"), m)


def test_a_spot_position_below_a_step_closes_by_dust() -> None:
    """F5E4B-05 (residual): a buy of 0.01 leaves 0.00999, nothing to sell; the gate answers
    nada_que_cerrar and the cierre of 0 is one cierre_polvo, with no sale."""
    small = replace(spot_plan(), aprobada=D("0.01"))
    m = market()
    assert run(spot_position(), small, m).posicion.abierto == D("0.00999"), "S34 | open"
    dust = replace(small, salidas=(replace(cierre(30), cantidad=D("0")),))
    try:
        sim = run(spot_position(), dust, m)
    except MotorError as error:
        raise AssertionError(f"S34 | the dust closure refused ({error})") from error
    events = [type(e).__name__ for a in sim.asentados for e in a.eventos]
    assert sim.posicion.cerrada and "VentaSpot" not in events, "S32 | closed, nothing sold"
    assert events.count("CierrePolvo") == 1, "S32 | one cierre_polvo"
    assert run(spot_position(), dust, m) == sim, "S32 | the same again"
    with rechaza("S34 | a cierre of 0 with something to sell", MotorError):
        run(spot_position(), spot_plan("0"), m)


def test_what_can_be_sold_does_not_depend_on_the_callers_decimal_context() -> None:
    """F5E4B-06: a step of 1E-8; the quotient of the remainder has more digits than 3."""
    tiny = Spot("ETH", D("0.00000001"), D("0.00000001"), D("0"))

    def go(cantidad):
        book = book_(Book(), Apertura(T0, "apertura", D("10000")))
        pos = Posicion("p", tiny, 1, book_(book, Reserva(T0, "reserva", "o1", "p", D("1000"))))
        pl = replace(plan(contracts=1, target=None), comision=BASE_FEE)
        if cantidad is not None:
            pl = replace(pl, salidas=(replace(cierre(30), cantidad=D(cantidad)),))
        return run(pos, pl, market())

    reference = [go(None), go("0.999")]
    for prec in (3, 28, 60, 80):
        for rounding in (ROUND_HALF_EVEN, ROUND_DOWN, ROUND_CEILING):
            for traps in ([], [Inexact, Rounded]):
                with localcontext(Context(prec=prec, rounding=rounding, traps=traps)):
                    try:
                        found = [go(None), go("0.999")]
                    except MotorError as error:
                        raise AssertionError(f"S34 | refused at {prec} ({error})") from error
                    except ArithmeticError as error:
                        raise AssertionError(f"S34 | {prec}: {type(error).__name__}") from error
                    with rechaza("S34 | a step less than can be sold", MotorError):
                        go("0.99899999")
                assert found == reference, f"S34 | the same simulation at {prec}, {rounding}"
