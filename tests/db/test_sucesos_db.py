"""What each event of a component is, and what it leaves (02 §7.5.7; F5-E5a, part 3), in the
PostgreSQL of the CI.

F5E5A-15: an event is what its name says, by what the base has recorded: a T_k of its calendar,
a mark, a trade or a candle, or an order of the position. It leaves what it must on what is open
in its branch, and a T_k that competes with an execution is one of the events; so nothing is
hidden behind another outcome or another name, nor left out. How a component is booked is in
``tests/db/test_componentes_db.py``.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import datetime
from decimal import Decimal as D
from typing import Any

import pytest

from kbot.core.instancia import INSTANCE, KUCOIN
from kbot.ledger.events import Event, Liquidacion
from tests.db.conftest import Partitions
from tests.db.test_alimento import after, second
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import (
    COMPONENT,
    CROSSING,
    FUNDING,
    SECOND,
    C,
    Desk,
    Step,
    as_dust,
    changed,
    dust_of,
    future_symbol,
    stamp,
)
from tests.db.test_asiento_db import desk as desk
from tests.db.test_asiento_reglas_db import MINUTE, TINY, aged, minute
from tests.db.test_componentes_db import HALF, Due, Trace, bad, booked, known, rehearsed
from tests.db.test_intenciones_db import spot_metadata, spot_symbol
from tests.db.test_resultados import accepted, check

pytestmark = pytest.mark.db

# The rule of these tests, as "Rn | what failed": R7, the settlement.

CLOSE = {"delta_us": 2_000_000}  # with 2 s, an event a second before a T_k competes with it


# none is left out --------------------------------------------------------------------------


def test_a_funding_is_not_left_out_by_its_outcome_nor_by_its_name(desk: Desk) -> None:
    # T_0 is booked, and T_1 has its rate and its mark. A lot of 1 contract, a second before it,
    # leaves 2 open: with 2 s they compete, and the branch puts the lot first
    trace = Trace(desk)
    one, at = trace.one, trace.one.at - SECOND
    lot = trace.sold(1, at)
    steps = trace.zero.paid(trace.position, 3), lot
    data = desk.component(trace.position, trace.zero.released, *steps, **CLOSE)[0]
    bad(desk, data, "a component with T_0, and without T_1", "funding_pendiente")
    data, desk.libro.book = trace.zero.alone(trace.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))

    def build(event: Step) -> dict[str, Any]:
        latest = max(trace.known, event[2][1])  # what it is known by
        return desk.component(trace.position, latest, lot, event, **CLOSE)[0]

    for name, outcome, why in (
        (one.name, "sin_efecto", "component_events_clase"),
        (one.name, "funding_sin_efecto", "efecto: funding"),
        (trace.mark(one.at)[0], "sin_efecto", "funding_pendiente"),
        (f"cancelacion:{trace.target}", "sin_efecto", "funding_pendiente"),
        (trace.crossed(at), "sin_efecto", "component_events_una_vez"),
        ("stop:1", "sin_efecto", "funding_pendiente"),
        ("x", "sin_efecto", "funding_pendiente"),
    ):
        hidden = build((name, outcome, (one.at, one.released)))
        bad(desk, hidden, f"T_1 as {name}, {outcome}", why)
    bad(desk, build(trace.mark(at)), "a component without T_1", "funding_pendiente")
    # it is due when the component is known, although its lot is before it
    whole = desk.component(trace.position, trace.latest, lot, one.paid(trace.position, 2), **CLOSE)
    booked(desk, whole, "the lot, and T_1 of what it leaves")
    check("R7", desk.last(trace.position) == (4, "abierta", 2), f"{desk.last(trace.position)}")


def test_only_a_funding_of_nothing_is_left_out(desk: Desk) -> None:
    # the rate of T_1 is 0: before the lot or after it, nothing changes
    trace = Trace(desk, rates=("0.0001", "0"))
    data, desk.libro.book = trace.zero.alone(trace.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    at = trace.one.at - SECOND
    # if it is one of the events, it goes by its name, and not by the one of its mark
    named: Step = (trace.mark(trace.one.at)[0], *trace.one.paid(trace.position, 2)[1:])
    steps = trace.sold(1, at), named
    data = desk.component(trace.position, trace.latest, *steps, **CLOSE)[0]
    bad(desk, data, "a funding by the name of a mark", "component_events_clase")
    steps = trace.sold(1, at), trace.mark(at)
    built = desk.component(trace.position, trace.known, *steps, **CLOSE)
    booked(desk, built, "a component without a T_1 of 0")
    # but a lot after it leaves it behind, and that a mark is of its instant does not hide it
    other = Trace(desk, trace.zero.at, ("0", "0.0001"))
    steps = other.sold(1, other.zero.at + SECOND), other.mark(other.zero.at)
    data = desk.component(other.position, other.known, *steps, delta_us=0)[0]
    bad(desk, data, "a T_0 of 0, left behind", "funding_pendiente")
    # nor does it excuse the next one
    data, desk.libro.book = other.zero.alone(other.position, 3)
    accepted("R7", "a T_0 of 0, by itself", lambda: desk.send(FUNDING, data))
    steps = other.sold(1, at), other.mark(at)
    data = desk.component(other.position, other.known, *steps, **CLOSE)[0]
    bad(desk, data, "a T_1, with a T_0 of 0", "funding_pendiente")
    # nor is it 0 because somebody announced it so, or because the one of another contract is
    said = Trace(desk, trace.zero.at)
    desk.announce(said.symbol, said.one.at, said.one.at - 30 * SECOND, MINUTE, "0")
    data, desk.libro.book = said.zero.alone(said.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    steps = said.sold(1, at), said.mark(at)
    data = desk.component(said.position, said.known, *steps, **CLOSE)[0]
    bad(desk, data, "a T_1 announced as 0", "funding_pendiente")


def test_a_funding_that_no_execution_competes_with_is_not_asked(desk: Desk) -> None:
    # with 1 s, T_1 competes with T_0, with a mark and with a cancellation half a second before
    # T_0, and not with the lot, a second and a half before it: a minute later, it follows it
    trace = Trace(desk)
    order, half = desk.closing(trace.position, "1"), trace.zero.at - SECOND / 2
    acting(desk, order, half)
    lot, rest = trace.sold(1, trace.zero.at - 1.5 * SECOND), trace.zero.paid(trace.position, 2)

    def build(event: Step) -> tuple[dict[str, Any], Any]:
        latest = trace.zero.released
        return desk.component(trace.position, latest, lot, event, rest, delta_us=1_000_000)

    with rehearsed(desk, build(trace.mark(half))[0], "one with a mark, that T_1 follows"):
        pass
    booked(desk, build(desk.cancelled(trace.position, order)), "one that T_1 follows")
    data = trace.one.alone(trace.position, 2)[0]
    accepted("R7", "T_1 by itself, after it", lambda: desk.send(FUNDING, data))


def test_a_funding_that_competes_with_a_liquidation_is_asked(desk: Desk) -> None:
    # F5E5A-16: a mark a second before T_1 liquidates, and another a second after it finds the
    # position closed. Both go by the name of a mark, and only the first one executes
    trace = Trace(desk)
    data, desk.libro.book = trace.zero.alone(trace.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    one = trace.one
    first, second_mark = trace.liquidation(one.at - SECOND), trace.mark(one.at + SECOND)

    def build(*steps: Step, **parts: Any) -> tuple[dict[str, Any], Any]:
        return desk.component(trace.position, trace.latest, *steps, **{**CLOSE, **parts})

    def outcomes() -> list[tuple[str, str]]:
        return [(name, outcome) for name, outcome, *_ in known(desk, trace.position)]

    bad(desk, build(first, second_mark)[0], "a liquidation without T_1", "funding_pendiente")
    with rehearsed(desk, build(first, one.nothing(), second_mark)[0], "T_1 after the liquidation"):
        want = [
            (first[0], "lote"),
            (one.name, "funding_sin_efecto"),
            (second_mark[0], "sin_efecto"),
        ]
        check("R7", outcomes() == want, f"the base has {outcomes()}, and not {want}")
    whole = build(one.paid(trace.position, 3), first, second_mark)
    booked(desk, whole, "T_1 before the liquidation, over the 3 contracts")
    want = [(one.name, "funding"), (first[0], "lote"), (second_mark[0], "sin_efecto")]
    check("R7", outcomes() == want, f"the base has {outcomes()}, and not {want}")
    paid = known(desk, trace.position)[0][3]
    check("R7", D(paid) == D(one.amount(3) or 0), f"T_1 paid {paid}")


def test_a_liquidation_does_not_ask_for_a_funding_that_changes_nothing(desk: Desk) -> None:
    # a T_1 of 0, or one known to come after the liquidation, although a mark competes with it
    free = Trace(desk, rates=("0.0001", "0"))
    data, desk.libro.book = free.zero.alone(free.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    steps = free.liquidation(free.one.at - SECOND), free.mark(free.one.at + SECOND)
    built = desk.component(free.position, free.known, *steps, **CLOSE)
    booked(desk, built, "a liquidation without a T_1 of 0")
    trace = Trace(desk)
    steps = (
        trace.liquidation(trace.zero.at - 1.5 * SECOND),
        trace.mark(trace.zero.at - SECOND / 2),
        trace.zero.nothing(),
    )
    built = desk.component(trace.position, trace.zero.released, *steps, delta_us=1_000_000)
    booked(desk, built, "a liquidation that T_1 follows")


def test_a_funding_due_by_the_last_release_is_asked_and_not_a_later_one(desk: Desk) -> None:
    late = Late(desk)
    steps = late.crossing(1), late.due.paid(late.position, 2), late.cancel
    data = late.component(*steps)[0]
    with rehearsed(desk, data, "a component with every T_k"):
        pass
    # by the release, and not by the instant of what is released
    short = late.component(late.crossing(1), late.due.paid(late.position, 2))[0]
    with desk.conn.transaction(force_rollback=True):
        desk.announce(late.symbol, late.due.released, late.at)
        bad(desk, short, "a component without the T_k due at its last release", "funding_pendiente")
    # one due after the last of its data came and before the component is known was not known when
    # it was resolved (§7.2.12, point 10): what follows has it
    with desk.conn.transaction(force_rollback=True):
        desk.announce(late.symbol, late.acts + TINY, late.at)
        with rehearsed(desk, data, "a component without a T_k due after its last release"):
            pass
    desk.announce(late.symbol, late.acts, late.at)
    bad(desk, data, "a component without the T_k due at its last release", "funding_pendiente")


# each one is what the base has recorded ----------------------------------------------------


def test_a_component_does_not_take_what_another_has(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    steps = (trace.zero.paid(trace.position, 3), trace.one.paid(trace.position, 3),
             trace.sold(1, exit_at), trace.mark(exit_at))  # fmt: skip
    booked(desk, desk.component(trace.position, trace.latest, *steps))
    first, last = trace.sold(1, exit_at, 1), trace.sold(1, exit_at + SECOND)

    def build(event: Step) -> tuple[dict[str, Any], Any]:
        return desk.component(trace.position, trace.known, first, event, last)

    bad(desk, build(trace.mark(exit_at))[0], "a mark of another", "component_events_una_vez")
    booked(desk, build(trace.mark(exit_at + SECOND)), "one with another mark")
    # nor what is booked by itself, although nothing is left open when it comes
    alone = Trace(desk, trace.zero.at)
    data, desk.libro.book = alone.zero.alone(alone.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    steps = alone.sold(3, alone.zero.at + SECOND), alone.zero.nothing()
    data = desk.component(alone.position, alone.zero.released, *steps, delta_us=0)[0]
    bad(desk, data, "a T_0 that is booked", "suceso")


def acting(desk: Desk, order: str, at: datetime) -> None:
    """Takes an order to the instant in which it acts: nothing waits for it."""
    with desk.conn.transaction():
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        desk.conn.execute(
            "UPDATE trading.sim_orders SET decided_at = %(at)s - latency_us * interval"
            " '1 microsecond', acts_at = %(at)s WHERE order_id = %(order)s",
            {"at": at, "order": order},
        )


def deciding(desk: Desk, order: str, at: datetime) -> None:
    """Takes the decision of an order to an instant, and leaves when it acts."""
    with desk.conn.transaction():
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        desk.conn.execute(
            "UPDATE trading.sim_orders SET decided_at = %(at)s, latency_us = round(extract("
            "epoch FROM acts_at - %(at)s) * 1000000) WHERE order_id = %(order)s",
            {"at": at, "order": order},
        )


def test_a_mark_is_one_of_the_recorded(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    steps = (trace.zero.paid(trace.position, 3), trace.sold(1, exit_at),
             trace.one.paid(trace.position, 2))  # fmt: skip

    def build(event: Step) -> dict[str, Any]:
        latest = max(trace.latest, event[2][1])
        return desk.component(trace.position, latest, *steps, event)[0]

    # one of half a second later is only of another contract, and it is released when that one came
    half = exit_at + SECOND / 2
    foreign = desk.observed(future_symbol(), marks=[half])
    for what, event in (
        ("an instant without marks", trace.mark(half + SECOND / 4, trace.latest)),
        ("a mark of another contract", trace.mark(half, foreign)),
        ("a mark a little after it", trace.mark(exit_at + TINY)),
        ("a mark released before it came", trace.mark(exit_at, trace.known - TINY)),
        ("the mark of another instant", (trace.mark(trace.one.at)[0], *trace.mark(exit_at)[1:])),
    ):
        bad(desk, build(event), what, "suceso")
    came = desk.observed(trace.symbol, marks=[half])
    for event in (trace.mark(exit_at), trace.mark(half, came)):
        with rehearsed(desk, build(event), f"the mark {event[0]}"):
            pass


def test_a_crossing_is_of_a_recorded_trade(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    zero, one = trace.zero.paid(trace.position, 3), trace.one.paid(trace.position, 2)
    good = trace.sold(1, exit_at)
    trigger = good[0].removeprefix("objetivo:")

    def build(at: datetime, trigger: str, released: datetime | None = None) -> dict[str, Any]:
        lot = f"objetivo:{trigger}", "lote", trace.lot(1, at, trigger, released)
        latest = max(trace.latest, released or trace.latest)
        return desk.component(trace.position, latest, zero, lot, one)[0]

    # of the same instant and already received, but of another contract or of another market
    foreign, spot = next(desk.sequence), next(desk.sequence)
    others = (
        desk.observed(future_symbol(), [(foreign, exit_at)]),
        desk.observed(trace.symbol, [(spot, exit_at)], market="SPOT"),
    )
    for what, data in (
        ("nobody recorded", build(exit_at, f"op:{next(desk.sequence)}", max(others))),
        ("of another contract", build(exit_at, f"op:{foreign}", max(others))),
        ("of another market", build(exit_at, f"op:{spot}", max(others))),
        ("released before it came", build(exit_at, trigger, trace.known - TINY)),
        ("at another instant", build(exit_at + TINY, trigger)),
    ):
        bad(desk, data, f"a trade {what}", "suceso")
    # the name is the one of its trade
    named = trace.crossed(exit_at, 1), "lote", good[2]
    data = desk.component(trace.position, trace.latest, zero, named, one)[0]
    bad(desk, data, "a lot by the name of another trade", "suceso")
    with rehearsed(desk, build(exit_at, trigger), "the recorded one"):
        pass
    # a trade before the target acts crosses nothing, also with nothing open
    before = trace.zero.at - 25 * SECOND
    check("R7", before < trace.acts, "the trade is not before the target acts")
    closed = trace.sold(3, trace.zero.at - 5 * SECOND)
    for when, why in ((before, "suceso"), (trace.zero.at - SECOND, None)):
        late: Step = (trace.crossed(when), "sin_efecto", (when, trace.known))
        steps = closed, late, trace.zero.nothing()
        built = desk.component(trace.position, trace.zero.released, *steps, delta_us=HALF)
        if why:
            bad(desk, built[0], "a trade before the target acts", why)
            continue
        # nor is it a lot, when it finds nothing open
        sale = trace.sold(3, when)
        lot = desk.component(trace.position, trace.zero.released, sale, late)[0]["events"][0]
        wrong = changed(built[0], "events.1", lot)
        bad(desk, wrong, "a lot with nothing open", "efecto: objetivo")
        booked(desk, built, "a trade that finds nothing open")


def test_a_crossing_is_of_a_recorded_candle(desk: Desk, partitions: Partitions) -> None:
    # that of the minute of T_0 stands at its middle, and competes with T_0 and with T_1
    trace = Trace(desk)
    start = trace.zero.at
    partitions((start - MINUTE).date(), trace.one.at.date())
    zero, one = trace.zero.paid(trace.position, 3), trace.one.paid(trace.position, 2)

    def build(released: datetime, at: datetime = start + MINUTE / 2) -> dict[str, Any]:
        trigger = f"vela:{stamp(start)}"
        step = f"objetivo:{trigger}", "lote", trace.lot(1, at, trigger, released)
        latest = max(trace.latest, released)
        return desk.component(trace.position, latest, zero, step, one)[0]

    # in Kraken's base the candle that is not there proves no trade, and that is looked at before
    unseen = "suceso" if INSTANCE.name == KUCOIN else "KS3"
    for what, symbol, series in (
        ("the marks", trace.symbol, "mark"),
        ("another contract", future_symbol(), "last"),
    ):
        came = desk.candle(symbol, start, series)
        bad(desk, build(came), f"a candle of {what}", unseen)
    came = desk.candle(trace.symbol, start)
    bad(desk, build(came - TINY), "a candle released before it came", unseen)
    bad(desk, build(came, start + 31 * SECOND), "a candle at another instant of it", "suceso")
    with rehearsed(desk, build(came), "the recorded one"):
        pass
    # nor does the one of the minute in which the target was placed, also with nothing open
    placed = minute(trace.acts)
    came = desk.candle(trace.symbol, placed)
    early: Step = (f"objetivo:vela:{stamp(placed)}", "sin_efecto", (placed + MINUTE / 2, came))
    closed = trace.sold(3, trace.zero.at - 5 * SECOND)
    steps = closed, early, trace.zero.nothing()
    latest = max(came, trace.zero.released)
    data = desk.component(trace.position, latest, *steps, delta_us=HALF)[0]
    acting(desk, trace.target, placed + TINY)
    bad(desk, data, "the candle in which the target was placed", "suceso")
    acting(desk, trace.target, placed)
    with rehearsed(desk, data, "the candle that begins when the target is placed"):
        pass


class Late:
    """A trade crosses the target a second after a T_k, and an exit of 1 contract is decided when
    both are known: its order cancels the target when it acts, and all of them compete."""

    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.symbol, self.position = aged(desk)
        at = second(desk.now()) - 2 * SECOND
        desk.announce(self.symbol, at, at - MINUTE)
        self.at, self.number = at + SECOND, next(desk.sequence)
        self.known = desk.observed(self.symbol, [(self.number, self.at)], [at])
        self.due = Due(desk, self.symbol, at, mark=self.known)
        self.order = desk.closing(self.position, "1")
        self.cancel = desk.cancelled(self.position, self.order)
        self.acts: datetime = self.cancel[2][0]
        self.target, _ = desk.order(f"objetivo:{self.position}", "objetivo")

    def crossing(self, quantity: int) -> Step:
        """The trade, and what it sells: nothing, if there is nothing to sell."""
        name = f"objetivo:op:{self.number}"
        if not quantity:
            return name, "sin_efecto", (self.at, self.known)

        def build(latest: datetime | None) -> tuple[dict[str, Any], Any]:
            return self.desk.lot(
                self.target, f"op:{self.number}", "limitada", self.at,
                self.desk.sold(self.position, quantity, "110"), self.position,
                released=self.known, latest=latest,
            )  # fmt: skip

        return name, "lote", build

    def component(self, *steps: Step) -> tuple[dict[str, Any], Any]:
        """Of these events, known when the last of them is."""
        last = self.acts if self.cancel in steps else self.due.released
        return self.desk.component(self.position, last, *steps)


def test_a_cancellation_is_of_an_order_of_exit(desk: Desk) -> None:
    late = Late(desk)
    other = desk.closing(desk.position(), "1")
    foreign = desk.cancelled(late.position, other)
    steps = late.crossing(1), late.due.paid(late.position, 2)
    name, outcome, (acts, _) = late.cancel
    for what, wrong in (
        ("at another instant", (name, outcome, (acts + TINY, acts + TINY))),
        ("released after its order acts", (name, outcome, (acts, acts + TINY))),
        ("of an order that is not the target", (f"cancelacion:{late.order}", *late.cancel[1:])),
        ("by the exit of another position", foreign),
    ):
        latest = wrong[2][1]
        data = desk.component(late.position, latest, *steps, wrong)[0]
        bad(desk, data, f"a cancellation {what}", "suceso")
    # it is the last one known, and nothing of the component is known before
    soon = desk.component(late.position, late.due.released, *steps, late.cancel)[0]
    bad(desk, soon, "a component known before its cancellation", "cronologia")
    booked(desk, late.component(*steps, late.cancel), "one known when its cancellation is")
    when = {row[2] for row in known(desk, late.position) if row[2] is not None}
    check("R7", when == {acts + C}, f"when its events are known: {when}, and not {acts + C}")
    # an order does not cancel itself when it starts to act
    trace = Trace(desk)
    itself: Step = (f"cancelacion:{trace.target}", "sin_efecto", (trace.acts, trace.acts))
    steps = itself, trace.sold(1, trace.zero.at - SECOND), trace.zero.paid(trace.position, 2)
    data = desk.component(trace.position, trace.zero.released, *steps, delta_us=HALF)[0]
    bad(desk, data, "a target that cancels itself", "suceso")


def test_a_target_sells_nothing_once_cancelled(desk: Desk) -> None:
    late = Late(desk)
    other = desk.closing(desk.position(), "1")
    all_, rest = late.due.paid(late.position, 3), late.due.paid(late.position, 2)
    nothing, lot, cancel = late.crossing(0), late.crossing(1), late.cancel
    deciding(desk, late.order, late.at)  # before any of them is known: every order is a branch

    def says(what: str, right: tuple[Step, ...], wrong: tuple[Step, ...]) -> None:
        with rehearsed(desk, late.component(*right)[0], f"{what}, right"):
            pass
        bad(desk, late.component(*wrong)[0], f"{what}, wrong", "efecto: objetivo")

    # the branch says which one goes first, when both are of the component
    says("the cancellation, and the crossing", (cancel, nothing, all_), (cancel, lot, rest))
    says("the crossing, and the cancellation", (lot, cancel, rest), (nothing, cancel, all_))
    # if it is not, the order of exit cancels only what is known to come after it
    says("a crossing by itself", (lot, rest), (nothing, all_))
    before = late.at - 2 * MINUTE
    acting(desk, other, before)
    says("a crossing after the exit of another position", (lot, rest), (nothing, all_))
    acting(desk, late.order, late.at - SECOND / 2)
    says("a crossing that competes with the exit", (lot, rest), (nothing, all_))
    acting(desk, late.order, late.at + 2 * MINUTE)
    says("a crossing before the exit", (lot, rest), (nothing, all_))
    acting(desk, late.order, before)
    says("a crossing after the exit", (nothing, all_), (lot, rest))


def test_what_a_decision_had_seen_goes_before_what_it_does(desk: Desk) -> None:
    """§7.2.12, point 10: a trade, a mark or a T_k released by the decision of the exit goes before
    the cancellation that it sends, and before its attempts."""
    late = Late(desk)
    all_, rest = late.due.paid(late.position, 3), late.due.paid(late.position, 2)
    cancel, order = late.cancel, late.order
    mark: Step = (f"mark:{stamp(late.at - SECOND)}", "sin_efecto", (late.at - SECOND, late.known))
    for what, steps, released in (
        ("a trade", (all_, cancel, late.crossing(0)), late.known),
        ("a T_k", (late.crossing(1), cancel, rest), late.due.released),
        ("a mark", (late.crossing(1), rest, cancel, mark), late.known),
    ):
        data = late.component(*steps)[0]
        deciding(desk, order, released)
        bad(desk, data, f"{what} seen by the decision, behind the cancellation", "rama")
        deciding(desk, order, released - TINY)
        with rehearsed(desk, data, f"{what} released after the decision"):
            pass
    # the attempts of the exit too, by the latency of its order
    acting(desk, order, late.due.released + SECOND)
    t = late.due.released + SECOND
    idle: Step = (f"{order}:1", "sin_efecto", (t, t))
    sold = late.crossing(3)
    whole = desk.component(late.position, t, sold, idle, late.due.nothing(), delta_us=29_000_000)[0]
    deciding(desk, order, late.due.released)
    with rehearsed(desk, whole, "a T_k without effect, whose release says nothing"):
        pass
    turned = desk.component(
        late.position, t, late.due.paid(late.position, 3), idle, sold, delta_us=29_000_000
    )[0]
    bad(desk, turned, "a trade seen by the attempt that goes before it", "rama")


def test_the_attempts_without_effect_count_and_go_after_the_cancellation(desk: Desk) -> None:
    """§7.2.12, point 10: in the branch where a liquidation goes before both attempts of an exit,
    neither sells, and the second one is still the second."""
    trace = Trace(desk)
    data, desk.libro.book = trace.zero.alone(trace.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    order, one = desk.closing(trace.position, "3"), trace.one
    first = trace.liquidation(one.at - SECOND)
    acting(desk, order, one.at)
    cancel = desk.cancelled(trace.position, order)

    def attempt(number: int, seconds: float) -> Step:
        at = one.at + seconds * SECOND
        return f"{order}:{number}", "sin_efecto", (at, at)

    def build(*steps: Step) -> dict[str, Any]:
        return desk.component(trace.position, trace.latest, first, *steps, one.nothing(), **CLOSE)[
            0
        ]

    for what, steps in (
        ("the second one first", (attempt(2, 0.5), attempt(1, 1))),
        ("only the second one", (attempt(2, 1),)),
        ("the third one after the first", (attempt(1, 0.5), attempt(3, 1))),
    ):
        bad(desk, build(*steps), f"attempts without effect: {what}", "suceso")
    late = attempt(1, 0.5), cancel, attempt(2, 1)
    bad(desk, build(*late), "the cancellation after an attempt later than it", "rama")
    data = build(cancel, attempt(1, 0.5), attempt(2, 1))
    accepted("R7", "both attempts, with nothing open", lambda: desk.send(COMPONENT, data))
    names = [name for name, *_ in known(desk, trace.position)]
    want = [first[0], cancel[0], f"{order}:1", f"{order}:2", one.name]
    check("R7", names == want, f"the base has {names}, and not {want}")


@pytest.mark.parametrize(("funds", "dust"), [("400", True), ("305", False)])
def test_a_target_of_dust_sells_nothing(desk: Desk, funds: str, dust: bool) -> None:
    # 3 units are 301.2 at the bid, which an order of dust closes, and 330 at the target
    symbol, number = spot_symbol(), next(desk.sequence)
    position, own = dust_of(desk, symbol, funds)
    target, _ = desk.order(f"objetivo:{position}", "objetivo")
    at = desk.now()
    came = desk.observed(symbol, [(number, at)])
    data, left = own(as_dust(position, symbol))
    last = datetime.fromisoformat(data["chronology"]["economic_at"])
    closed: Step = (f"{data['order_id']}:1", "lote", lambda _: (data, left))
    name = f"objetivo:op:{number}"
    nothing: Step = (name, "sin_efecto", (at, came))
    sold: Step = (name, "lote", lambda latest: desk.lot(
        target, f"op:{number}", "limitada", at, desk.sold(position, 3, "110"), position,
        released=came, latest=latest))  # fmt: skip
    idle: Step = (closed[0], "sin_efecto", (last, last))
    # the metadata of later do not count
    spot_metadata(desk, symbol, "0.01", "0.01", "300" if dust else "400")
    dusty = desk.component(position, last, nothing, closed)
    whole = desk.component(position, last, sold, idle)
    right, wrong = (dusty, whole) if dust else (whole, dusty)
    bad(desk, wrong[0], f"the other one, with {funds}", "efecto: objetivo")
    booked(desk, right, f"the right one, with {funds}")
    check("R7", desk.last(position)[1] == "cerrada", f"{desk.last(position)}")


def test_the_attempts_of_an_order_go_one_by_one(desk: Desk) -> None:
    symbol, position = aged(desk)
    order, foreign = desk.closing(position, "2"), desk.closing(desk.position(), "1")
    books = [desk.quote(symbol) for _ in range(2)]
    due = Due(desk, symbol, second(books[0][0]) - 3 * SECOND, announced=True)
    latest = max(due.released, books[1][0])

    def attempt(n: int, number: int, of: str = order, **parts: Any) -> Step:
        def build(known: datetime | None) -> tuple[dict[str, Any], Any]:
            return desk.exit(of, position, 1, symbol, book=books[n], latest=known, **parts)

        return f"{of}:{number}", "lote", build

    paid = due.paid(position, 3)

    def build(*steps: Step) -> tuple[dict[str, Any], Any]:
        return desk.component(position, latest, paid, *steps)

    for what, steps in (
        ("the second one before the first", (attempt(0, 2),)),
        ("both, turned", (attempt(0, 2), attempt(1, 1))),
        ("one of another position", (attempt(0, 1, foreign),)),
        ("one released later", (attempt(0, 1, released=books[0][0] + TINY),)),
    ):
        bad(desk, build(*steps)[0], f"attempts: {what}", "suceso")
    acts, (t, sequence) = desk.cancelled(position, order)[2][0], books[0]

    def early(known: datetime | None) -> tuple[dict[str, Any], Any]:
        return desk.lot(
            order, f"libro:{sequence}", "propia", t, desk.sold(position, 1), position,
            book=books[0], latest=known,
        )  # fmt: skip

    acting(desk, order, t + TINY)
    data = build((f"{order}:1", "lote", early))[0]
    bad(desk, data, "an attempt before its order acts", "suceso")
    acting(desk, order, acts)
    with rehearsed(desk, build(attempt(0, 1), attempt(1, 2))[0], "both"):
        pass
    # the first one by itself, and the second one with the cancellation of the target
    data, left = due.alone(position, 3)
    accepted("R7", "the funding by itself", lambda: desk.send(FUNDING, data))
    desk.libro.book = left
    desk.settle(attempt(0, 1)[2](None))
    cancel = desk.cancelled(position, order)
    wrong = desk.component(position, latest, cancel, attempt(1, 1))[0]
    bad(desk, wrong, "the first one again", "suceso")
    booked(desk, desk.component(position, books[1][0], cancel, attempt(1, 2)), "the second one")


def test_the_attempts_of_a_stop(desk: Desk) -> None:
    symbol, position = aged(desk)
    foreign = desk.closing(desk.position(), "1")
    order = accepted("R7", "a stop", lambda: desk.send(CROSSING, desk.crossing(position)))
    book = desk.quote(symbol)
    due = Due(desk, symbol, second(book[0]) - 3 * SECOND, announced=True)
    latest = max(due.released, book[0])

    def build(name: str, *others: Step) -> tuple[dict[str, Any], Any]:
        lot: Step = (name, "lote", lambda known: desk.exit(
            str(order), position, 3, symbol, book=book, latest=known))  # fmt: skip
        return desk.component(position, latest, lot, *others, due.nothing())

    for name in ("stop:2", "stop", f"{order}:1", "salida:1"):
        bad(desk, build(name)[0], f"the stop as {name}", "suceso")
    acting(desk, foreign, book[0])
    other: Step = (f"{foreign}:1", "sin_efecto", (book[0], book[0]))
    bad(desk, build("stop:1", other)[0], "the attempt of another position", "suceso")
    booked(desk, build("stop:1"), "the stop, and then T_k")
    check("R7", desk.last(position) == (2, "cerrada", 0), f"{desk.last(position)}")


def test_a_lot_goes_by_the_name_of_what_it_is(desk: Desk) -> None:
    # the target, by a trade; an exit; and the liquidation by the mark of T_k. There is also a
    # stop that acts, and a mark and the trade that has the number of the book of the exit are
    # of its very instant, and received before it: the clock of KuCoin was ahead
    late = Late(desk)
    stop = accepted("R7", "a stop", lambda: desk.send(CROSSING, desk.crossing(late.position)))
    acting(desk, str(stop), late.at)
    book = desk.quote(late.symbol)
    at = book[0] + 2 * SECOND
    came = desk.observed(late.symbol, [(book[1], at)], [at])
    check("R7", came < at, f"they were not received before the exit: {came}, {at}")
    acting(desk, late.order, at)
    after(at)
    desk.observed(late.symbol)  # the feed is written beyond it
    order, mark = str(uuid.uuid4()), f"mark:{stamp(late.due.at)}"

    def liquidation(known: datetime, key: str) -> list[Event]:
        return [Liquidacion(known, f"{late.position}:liquidacion", late.position)]

    lots = {
        f"objetivo:op:{late.number}": late.crossing(1)[2],
        f"{late.order}:1": lambda known: desk.exit(
            late.order, late.position, 1, late.symbol, book=book, latest=known),
        mark: lambda known: desk.lot(
            order, mark, "liquidacion", late.due.at, liquidation, late.position,
            released=late.known, latest=known,
            order={"class": "liquidacion", "position_id": late.position, "asset": None}),
    }  # fmt: skip
    again = f"objetivo:op:{book[1]}", f"mark:{stamp(at)}"
    names = (*lots, *again, "objetivo:", "stop:1", "x")
    for (right, lot), name in itertools.product(lots.items(), names):
        last = at if right.startswith(late.order) else late.due.released
        paid = late.due.paid(late.position, 3)
        built = desk.component(late.position, last, paid, (name, "lote", lot))
        if name != right:
            bad(desk, built[0], f"{right} as {name}", "suceso")
            continue
        with rehearsed(desk, built[0], f"{right} by its name"):
            pass
