"""The components of a position (02 §7.2.6, §7.5.7 and §7.5.15; F5-E5a, part 3), in the
PostgreSQL of the CI: events whose order nobody knows, booked whole and in the order of the
branch that the simulator chose.

F5E5A-13: the base keeps the whole component or nothing of it, also when one of its events is
refused, when the broker dies between two of them and when something is missing at the commit;
and nobody ever sees a part. F5E5A-14: a lot may go before every T_k that competes with it, and
never before one whose order is known. What is a branch is compared here with the order of the
simulator (``kbot.sim.orden``); what each event is, in ``tests/db/test_sucesos_db.py``.
"""

from __future__ import annotations

import itertools
import math
import random
import threading
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.ledger.events import Event, Liquidacion
from kbot.sim.orden import Suceso, componentes, ramas
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_alimento import second
from tests.db.test_asiento_db import (
    COMPONENT,
    CONFIRMATION,
    DELTA,
    FUNDING,
    SECOND,
    SETTLE,
    WRITTEN,
    C,
    D,
    Desk,
    Settled,
    Step,
    changed,
    deny,
    future_metadata,
    future_symbol,
    rows,
    stamp,
    untouched,
)
from tests.db.test_asiento_db import desk as desk
from tests.db.test_asiento_reglas_db import MINUTE, TINY, aged, minute
from tests.db.test_intenciones_db import Connect, moment
from tests.db.test_resultados import accepted, call, check, refused
from tests.db.test_riesgo_db import canonical, locked, sha, waiting

pytestmark = pytest.mark.db

# The rules of these tests, as "Rn | what failed": R7, the settlement; R2, the idempotency.

HALF = 500_000  # half a second, in microseconds
ORDERS = [
    "zero one exit",
    "zero exit one",
    "exit zero one",
    "one zero exit",
    "one exit zero",
    "exit one zero",
]


class Due(Settled):
    """A T_k with its rate and its mark recorded; the mark, perhaps with that of another."""

    def __init__(
        self,
        desk: Desk,
        symbol: str,
        at: datetime,
        announced: bool = False,
        mark: datetime | None = None,
        rate: str = "0.0001",
    ) -> None:
        super().__init__(desk, symbol, rate, at=at, announced=announced)
        self.inputs = self.write_rate(), mark or self.write_mark()
        self.released = max(at, *self.inputs)
        self.name = f"funding:{stamp(at)}"

    def alone(self, position: str, contracts: int) -> tuple[dict[str, Any], Any]:
        return self.request(position, self.amount(contracts), *self.inputs)

    def amount(self, contracts: int) -> str | None:
        paid = D(self.rate) * contracts * D(self.mark)
        return str(paid) if paid else None

    def paid(self, position: str, contracts: int) -> Step:
        def build(latest: datetime) -> tuple[dict[str, Any], Any]:
            return self.request(position, self.amount(contracts), *self.inputs, latest)

        return self.name, "funding", build

    def nothing(self) -> Step:
        return self.name, "funding_sin_efecto", (self.at, self.released)


class Trace:
    """A position of 3 contracts, open 20 s before T_0, and T_1 a minute after T_0. The trades
    that may cross its target, and the marks, are recorded at some instants, in seconds from T_0;
    there is a trade before the target acts, and two at once. After T_1, no other funding for
    hours."""

    TRADES = (-25, -5, -1.5, -1, -0.5, 1, 59, 60.5, 61, 61, 62)
    MARKS = (-1.5, -1, -0.5, 0, 1, 59, 60, 61, 62)

    def __init__(
        self, desk: Desk, at: datetime | None = None, rates: tuple[str, str] = ("0.0001",) * 2
    ) -> None:
        self.desk, self.symbol = desk, future_symbol()
        future_metadata(desk, self.symbol, desk.now() - timedelta(minutes=10))
        self.position = desk.position(self.symbol)
        opened = call(
            desk.conn,
            "SELECT opened_at FROM trading.paper_positions WHERE position_id = %s",
            self.position,
        )
        at = at or minute(desk.now()) - 2 * MINUTE
        desk.back(self.position, opened - (at - 20 * SECOND))
        # KuCoin says that it pays every minute and, before T_1, that it does in seven hours
        desk.announce(self.symbol, at, at - 30 * SECOND, MINUTE)
        desk.announce(self.symbol, at + timedelta(hours=7), at + 55 * SECOND)
        trades = [(next(desk.sequence), at + s * SECOND) for s in self.TRADES]
        self.known = desk.observed(self.symbol, trades, [at + s * SECOND for s in self.MARKS])
        self.trades: dict[datetime, list[int]] = defaultdict(list)
        for sequence, when in trades:
            self.trades[when].append(sequence)
        self.zero, self.one = (
            Due(desk, self.symbol, at + n * MINUTE, mark=self.known, rate=rate)
            for n, rate in enumerate(rates)
        )
        self.latest = max(self.zero.released, self.one.released)
        self.target, self.acts = desk.order(f"objetivo:{self.position}", "objetivo")

    def crossed(self, at: datetime, which: int = 0) -> str:
        """The name of the crossing of the target by the trade of an instant."""
        return f"objetivo:op:{self.trades[at][which]}"

    def sold(self, quantity: int, at: datetime, which: int = 0) -> Step:
        """A lot of the target, by the trade of that instant."""
        name = self.crossed(at, which)
        return name, "lote", self.lot(quantity, at, name.removeprefix("objetivo:"))

    def lot(
        self, quantity: int, at: datetime, trigger: str, released: datetime | None = None
    ) -> Any:
        """What gives the request of a lot of the target."""

        def build(latest: datetime | None) -> tuple[dict[str, Any], Any]:
            events = self.desk.sold(self.position, quantity, "110")
            return self.desk.lot(
                self.target, trigger, "limitada", at, events, self.position,
                released=released or self.known, latest=latest,
            )  # fmt: skip

        return build

    def mark(self, at: datetime, released: datetime | None = None) -> Step:
        """A mark that liquidates nothing."""
        return f"mark:{stamp(at)}", "sin_efecto", (at, released or self.known)

    def liquidation(self, at: datetime, of: str | None = None) -> Step:
        """The liquidation of the position (or of another) by the mark of an instant."""
        order, position = str(uuid.uuid4()), of or self.position

        def events(known: datetime, key: str) -> list[Event]:
            return [Liquidacion(known, f"{position}:liquidacion", position)]

        def build(latest: datetime) -> tuple[dict[str, Any], Any]:
            return self.desk.lot(
                order, f"mark:{stamp(at)}", "liquidacion", at, events, position,
                released=self.known, latest=latest,
                order={"class": "liquidacion", "position_id": position, "asset": None},
            )  # fmt: skip

        return f"mark:{stamp(at)}", "lote", build

    def branch(
        self, order: str, at: datetime, quantity: int = 3, **parts: Any
    ) -> tuple[dict[str, Any], Any]:
        """The component of T_0, T_1 and the execution at ``at``, in this order: a funding is of
        the contracts that are left, and with none it has no effect."""
        held, steps = 3, []
        for name in order.split():
            if name == "exit":
                steps.append(self.sold(quantity, at))
                held -= quantity
            else:
                due: Due = getattr(self, name)
                steps.append(due.paid(self.position, held) if held else due.nothing())
        return self.desk.component(self.position, max(self.latest, at), *steps, **parts)


def sent(desk: Desk, data: dict[str, Any], conn: psycopg.Connection | None = None) -> Any:
    return desk.send(COMPONENT, data, conn)


def booked(desk: Desk, built: tuple[dict[str, Any], Any], what: str = "a component") -> Any:
    view = accepted("R7", what, lambda: sent(desk, built[0]))
    desk.libro.book = built[1]
    return view


@contextmanager
def rehearsed(desk: Desk, data: dict[str, Any], what: str) -> Iterator[Any]:
    """The component with every check of its commit, without leaving it: what it answers."""

    def whole() -> Any:
        view = sent(desk, data)
        desk.conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        return view

    with desk.conn.transaction(force_rollback=True):
        yield accepted("R7", what, whole)


def bad(desk: Desk, data: dict[str, Any], what: str, why: str) -> None:
    untouched(desk, "R7", what, lambda: sent(desk, data), why)


def known(desk: Desk, position: str) -> list[tuple[Any, ...]]:
    """The events of the components of a position, in their order, and when each is known."""
    return desk.conn.execute(
        "SELECT e.name, e.outcome, coalesce(l.known_at, f.known_at), f.amount::text"
        " FROM trading.component_events e"
        " LEFT JOIN trading.lots l ON l.order_id = e.order_id AND l.trigger = e.trigger"
        " LEFT JOIN trading.funding_bookings f ON f.position_id = e.position_id"
        " AND f.funding_time = e.funding_time AND f.paper_account_id = e.paper_account_id"
        " WHERE e.paper_account_id = %s AND e.position_id = %s ORDER BY e.component_id, e.place",
        (desk.paper, position),
    ).fetchall()


def linked(desk: Desk, position: str) -> int:
    """How many events of the ledger its result has."""
    return int(
        call(
            desk.conn,
            "SELECT count(*) FROM trading.sim_result_events WHERE result_id = %s",
            desk.results[position],
        )
    )


# what is a branch -------------------------------------------------------------------------


IS_BRANCH = (
    "SELECT array_agg(trading.is_branch("
    " (SELECT array_agg((%(at)s::timestamptz[])[i::int] ORDER BY o)"
    "  FROM unnest(string_to_array(p, ',')) WITH ORDINALITY AS u (i, o)),"
    " (SELECT array_agg((%(chains)s::text[])[i::int] ORDER BY o)"
    "  FROM unnest(string_to_array(p, ',')) WITH ORDINALITY AS u (i, o)),"
    " %(delta)s) ORDER BY n) FROM unnest(%(orders)s::text[]) WITH ORDINALITY AS q (p, n)"
)


def branches(
    conn: psycopg.Connection, instants: list[datetime], chains: list[str | None], delta: int
) -> tuple[set[tuple[int, ...]], set[tuple[int, ...]]]:
    """The orders of these events that the base takes for branches, and those that the library
    enumerates: the ones of their component, if they are one."""
    events = []
    for n, (at, chain) in enumerate(zip(instants, chains, strict=True)):
        # causal: the T_k, and the attempts of an order, each after the one before
        earlier = [
            m for m, c in enumerate(chains) if chain is not None and c == chain
            and instants[m] < at
        ]  # fmt: skip
        last = max(earlier, key=lambda m: instants[m], default=None)
        events.append(Suceso(str(n), at, antes=frozenset(() if last is None else (str(last),))))
    widened = timedelta(microseconds=delta)
    found = componentes(events, widened)
    whole = [] if len(found) != 1 or len(found[0]) != len(events) else found[0]
    want = ramas(whole, events, widened, 10_000) if whole else []
    assert want is not None
    orders = list(itertools.permutations(range(len(events))))
    row = conn.execute(
        IS_BRANCH,
        {
            "at": instants,
            "chains": chains,
            "delta": delta,
            "orders": [",".join(str(n + 1) for n in order) for order in orders],
        },
    ).fetchone()
    assert row is not None
    got = {order for order, is_one in zip(orders, row[0], strict=True) if is_one}
    return got, {tuple(int(n) for n in branch) for branch in want}


def test_a_branch_is_one_of_the_simulator(admin: psycopg.Connection) -> None:
    rng = random.Random(20261223)
    seen: Counter[str] = Counter()
    base = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    for _ in range(400):
        delta = rng.choice((0, 1, 1_000_000, 2_000_000, DELTA, 29_999_999, 29_999_999))
        chains = rng.choices(
            (None, "a", "b", "funding", "funding"), k=rng.choice((2, 3, 3, 4, 4, 5))
        )
        # no two T_k at once, nor two attempts of an order
        minutes = rng.sample(range(max(3, chains.count("funding"))), k=chains.count("funding"))
        instants: list[datetime] = []
        for chain in chains:
            if chain == "funding":
                at = base + minutes.pop() * MINUTE
            while chain != "funding":
                near = rng.choice((0, 1, -1, delta, -delta, delta + 1, 1_000_000, 30_000_000))
                at = base + rng.randrange(2) * MINUTE + timedelta(microseconds=near)
                if chain is None or (chain, at) not in zip(chains, instants, strict=False):
                    break
            instants.append(at)
        got, want = branches(admin, instants, chains, delta)
        text = f"{[(str(t.time()), c) for t, c in zip(instants, chains, strict=True)]}, {delta} us"
        check("R7", got == want, f"{text}: {sorted(got)}, and the library {sorted(want)}")
        orders = math.factorial(len(chains))
        seen["none" if not want else "all" if len(want) == orders else "some"] += 1
        seen["causal"] += bool(want) and chains.count("funding") > 1
    check("R7", min(seen.values()) >= 40 and len(seen) == 4, f"what the cases reach: {seen}")


def test_three_events_are_the_branches_of_the_library(desk: Desk) -> None:
    # F5E5A-14: T_0 at 12:00:00, T_1 at 12:01:00 and an execution at 12:01:01. With 2 s, nothing
    # orders it with either of them, and with 1 s only with T_1
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    instants = {"zero": trace.zero.at, "one": trace.one.at, "exit": exit_at}
    names = list(instants)
    for delta, how_many in ((0, 0), (1_000_000, 0), (1_000_001, 3), (2_000_000, 3), (DELTA, 3)):
        _, want = branches(desk.conn, list(instants.values()), ["funding", "funding", "a"], delta)
        library = {" ".join(names[n] for n in order) for order in want}
        check("R7", len(library) == how_many, f"the library, with {delta} us: {library}")
        for order in ORDERS:
            built = trace.branch(order, exit_at, delta_us=delta)
            if order not in library:
                bad(desk, built[0], f"{order} with {delta} us", "rama")
                continue
            with rehearsed(desk, built[0], f"{order} with {delta} us"):
                pass


def test_each_branch_is_booked_in_its_order(desk: Desk) -> None:
    trace = Trace(desk)
    before = desk.balance("cash_free"), linked(desk, trace.position)
    for order, quantity in itertools.product(ORDERS[:3], (1, 3)):
        built = trace.branch(order, trace.one.at + SECOND, quantity, watermark=moment(trace.latest))
        with rehearsed(desk, built[0], f"{order}, of {quantity}") as view:
            check_branch(trace, order, quantity, view, *before)


def check_branch(
    trace: Trace, order: str, quantity: int, view: dict[str, Any], cash: Decimal, before: int
) -> None:
    """What a branch leaves, whose execution is of so many contracts."""
    desk = trace.desk
    last = trace.latest + C
    crossed = trace.crossed(trace.one.at + SECOND)
    names = {"zero": trace.zero.name, "one": trace.one.name, "exit": crossed}
    held, want, paid = 3, [], D(0)
    for name in order.split():
        if name == "exit":
            held -= quantity
            want.append((names[name], "lote", last, None))
        elif held:
            paid += D(trace.zero.amount(held))
            want.append((names[name], "funding", last, D(trace.zero.amount(held))))
        else:
            want.append((names[name], "funding_sin_efecto", None, None))
    got = [(*row[:3], None if row[3] is None else D(row[3])) for row in known(desk, trace.position)]
    check("R7", got == want, f"{order}: what is booked: {got}")
    status = "cerrada" if quantity == 3 else "abierta"
    states = 1 + sum(1 for row in want if row[1] != "funding_sin_efecto")
    check(
        "R7",
        desk.last(trace.position) == (states, status, 3 - quantity),
        f"{order}: the state after it: {desk.last(trace.position)}",
    )
    # its money is what each contract sold gained, 10, less what it paid of funding
    margin = call(
        desk.conn,
        "SELECT trading.position_balance(%s, 'futures_margin', %s)",
        desk.paper,
        trace.position,
    )
    gained = desk.balance("cash_free") - cash + margin - 300
    check("R7", gained == 10 * quantity - paid, f"{order}: what it gained: {gained}")
    kinds = ["lote" if e and "trigger" in e else e and "funding" for e in view["events"]]
    check(
        "R7",
        kinds == [None if row[1] == "funding_sin_efecto" else row[1] for row in want],
        f"{order}: what it answers: {view}",
    )
    done = call(
        desk.conn,
        "SELECT max(processed_until) FROM trading.stop_watermarks WHERE paper_account_id = %s",
        desk.paper,
    )
    check("R7", done == trace.latest, f"{order}: its watermark: {done}")
    more = linked(desk, trace.position) - before
    check("R7", more == states - 1, f"{order}: the events of its result: {more}")


def test_a_liquidation_competes_with_a_funding(desk: Desk) -> None:
    # half a second: with more, T_1 competes with the liquidation too, and it has to be in it
    trace = Trace(desk)
    lot = trace.liquidation(trace.zero.at - SECOND)
    last, paid = trace.zero.released, trace.zero.paid(trace.position, 3)
    first = desk.component(trace.position, last, lot, trace.zero.nothing(), delta_us=HALF)
    after_it = desk.component(trace.position, last, paid, lot, delta_us=HALF)
    with desk.conn.transaction(force_rollback=True):
        accepted("R7", "the liquidation, and then T_k", lambda: sent(desk, first[0]))
        check("R7", desk.last(trace.position)[1:] == ("cerrada", 0), "it is still open")
    booked(desk, after_it, "T_k, and then the liquidation")
    check("R7", desk.last(trace.position) == (3, "cerrada", 0), f"{desk.last(trace.position)}")


# the lots of own executions, with their books ----------------------------------------------


class Pair:
    """Two orders that close one contract each, both executed now, and a funding due a few
    seconds before, in a position open since five minutes ago."""

    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.symbol, self.position = aged(desk)
        self.orders = [desk.closing(self.position, "1", cause) for cause in ("a", "b")]
        self.books = [desk.quote(self.symbol) for _ in range(2)]
        self.due = Due(desk, self.symbol, second(self.books[0][0]) - 3 * SECOND, announced=True)

    def pays(self) -> None:
        """Books the funding by itself, before the lots."""
        data, left = self.due.alone(self.position, 3)
        accepted("R7", "a funding by itself", lambda: self.desk.send(FUNDING, data))
        self.desk.libro.book = left

    def own(self, n: int) -> Step:
        def build(latest: datetime | None) -> tuple[dict[str, Any], Any]:
            return self.desk.exit(
                self.orders[n], self.position, 1, self.symbol, book=self.books[n], latest=latest
            )

        return f"{self.orders[n]}:1", "lote", build

    def branch(self, order: str, **parts: Any) -> tuple[dict[str, Any], Any]:
        held, steps, latest = 3, [], self.books[1][0]
        for name in order:
            if name == "k":
                steps.append(self.due.paid(self.position, held))
                latest = max(latest, self.due.released)
            else:
                steps.append(self.own(int(name)))
                held -= 1
        return self.desk.component(self.position, latest, *steps, **parts)


@pytest.mark.parametrize("orders", ["01 10", "k0 0k 10k 1k0 k10"])
def test_the_lots_of_a_component_go_in_either_order(desk: Desk, orders: str) -> None:
    pair = Pair(desk)
    if "k" not in orders:
        pair.pays()
    for order in orders.split():
        with rehearsed(desk, pair.branch(order)[0], order):
            got = desk.last(pair.position)
            sold = 3 - (len(order) - ("k" in order))
            steps = 1 + len(order) + ("k" not in order)
            check("R7", got == (steps, "abierta", sold), f"{order}: the state after it: {got}")


# whole or nothing (F5E5A-13) --------------------------------------------------------------


def broken(data: dict[str, Any], n: int) -> dict[str, Any]:
    """The component with something that the base refuses in its event ``n``."""
    event = data["events"][n]
    if event["outcome"] == "funding":
        return changed(data, f"events.{n}.request.event.request.paid", "0.5")
    return changed(data, f"events.{n}.request.state.margin", "0.5")


@pytest.mark.parametrize("orders", ["01", "0k k0 10k"])
def test_nothing_is_left_of_a_component_that_fails(
    desk: Desk, connect: Connect, orders: str
) -> None:
    pair = Pair(desk)
    if "k" not in orders:
        pair.pays()
    good = pair.branch(orders.split()[-1])
    with connect("kbot_broker") as conn:
        for order in orders.split():
            fails(pair, order, conn)
        accepted("R7", "the last one, right", lambda: sent(desk, good[0], conn))


def fails(pair: Pair, order: str, conn: psycopg.Connection) -> None:
    """The component refused in each of its events after the first: nothing of it is left."""
    desk, good = pair.desk, pair.branch(order)
    for n in range(1, len(order)):
        why = "importe" if good[0]["events"][n]["outcome"] == "funding" else "estado"
        wrong = broken(good[0], n)
        untouched(desk, "R7", f"{order}, wrong in {n}", lambda d=wrong: sent(desk, d, conn), why)

        # also when the broker goes on with its transaction, and commits it
        before = rows(desk)
        with locked(conn, desk.paper, "broker"):

            def once(data: dict[str, Any] = wrong) -> None:
                with conn.transaction():
                    call(conn, COMPONENT, desk.paper, Jsonb(data))

            refused("R7", f"{order}, wrong in {n}, in a savepoint", once, because=why)
        check("R7", rows(desk) == before, f"{order}: something was left at the commit")


def seen_by(conn: psycopg.Connection, paper: int) -> list[int]:
    """What another service sees of an account, table by table, with its events."""
    return [
        call(conn, f"SELECT count(*) FROM {table} WHERE paper_account_id = %s", paper)
        for table in (*WRITTEN, "ops.events")
    ]


def writes(conn: psycopg.Connection, pid: int, table: str) -> bool:
    """Whether a session has written in a table in the transaction that it has open."""
    return bool(
        call(
            conn,
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = %s AND relation = %s::regclass"
            " AND mode = 'RowExclusiveLock' AND granted)",
            pid,
            table,
        )
    )


@pytest.mark.parametrize(
    ("order", "first"), [("0k", "trading.lots"), ("k0", "trading.funding_bookings")]
)
def test_nobody_sees_a_part_of_a_component(
    desk: Desk, connect: Connect, order: str, first: str
) -> None:
    # the broker is stopped between its two events, and dies there
    pair = Pair(desk)
    built = pair.branch(order)
    data = built[0]
    last = data["events"][1]["request"]
    event = last["events"][0] if "events" in last else last["event"]
    with connect("kbot_risk") as reader:
        before = seen_by(reader, desk.paper)
        with (
            connect("postgres", autocommit=False) as wall,
            connect("kbot_broker") as broker,
        ):
            # somebody is writing the event of the second one, and has not finished
            wall.execute("SET LOCAL session_replication_role = replica")
            wall.execute(
                "INSERT INTO ledger.events (event_id, paper_account_id, kind, dedupe_key,"
                " request, request_sha256, entry_count)"
                " VALUES (%s, %s, 'reserva', 'prueba', '{}', repeat('0', 64), 1)",
                (event["event_id"], desk.paper),
            )
            pid = broker.info.backend_pid
            ended: list[Any] = []

            def run() -> None:
                try:
                    ended.append(sent(desk, data, broker))
                except psycopg.Error as error:
                    ended.append(error)

            thread = threading.Thread(target=run)
            thread.start()
            stopped = waiting(desk.conn, pid)
            half = writes(desk.conn, pid, first)
            during = seen_by(reader, desk.paper)
            desk.conn.execute("SELECT pg_terminate_backend(%s)", (pid,))
            thread.join(10)
            wall.rollback()
        check("R7", stopped and half, f"{order}: it was not stopped in the middle: {ended}")
        check("R7", during == before, f"{order}: a part is seen: {before} and {during}")
        check(
            "R7",
            len(ended) == 1 and isinstance(ended[0], psycopg.OperationalError),
            f"{order}: the broker did not die: {ended}",
        )
        check("R7", seen_by(reader, desk.paper) == before, f"{order}: something was left")
        # and whoever takes its place books it, seen only at the commit
        with connect("kbot_broker") as conn:
            with locked(conn, desk.paper, "broker"):
                accepted("R7", f"{order} again", lambda: call(
                    conn, COMPONENT, desk.paper, Jsonb(data)))  # fmt: skip
                inside = seen_by(reader, desk.paper)
            check("R7", inside == before, f"{order}: it is seen before its commit")
            check("R7", seen_by(reader, desk.paper) != before, f"{order}: it is not seen")
    whole = [row[1] for row in known(desk, pair.position)]
    check("R7", sorted(whole) == ["funding", "lote"], f"{order}: what is left: {whole}")


def test_the_commit_refuses_a_component_with_something_missing(desk: Desk) -> None:
    # as a function with an error would write it: what it is made of, and not what it books
    trace = Trace(desk)
    at, bare = trace.zero.at, {"order_id": None, "trigger": None, "funding_time": None}
    whole: dict[str, dict[str, Any]] = {
        "lote": {"name": "objetivo:op:5", "order_id": trace.target, "trigger": "op:5"},
        "funding": {"name": trace.zero.name, "funding_time": at},
        "funding_sin_efecto": {"name": trace.one.name},
        "sin_efecto": {"name": trace.mark(at)[0]},
    }

    def write(*outcomes: str, book: bool = False) -> None:
        component = uuid.uuid4()
        with desk.conn.transaction():
            desk.conn.execute(
                "INSERT INTO trading.components (component_id, paper_account_id, position_id,"
                " name, delta_us, confirmation_us, request_sha256)"
                " VALUES (%(id)s, %(paper)s, %(position)s, %(id)s::text, 0, 0, repeat('0', 64))",
                {"id": component, "paper": desk.paper, "position": trace.position},
            )
            for n, outcome in enumerate(outcomes, 1):
                desk.conn.execute(
                    "INSERT INTO trading.component_events (component_id, place,"
                    " paper_account_id, position_id, name, outcome, economic_at, released_at,"
                    " order_id, trigger, funding_time) VALUES (%(component)s, %(n)s, %(paper)s,"
                    " %(position)s, %(name)s, %(outcome)s, %(at)s, %(at)s, %(order_id)s,"
                    " %(trigger)s, %(funding_time)s)",
                    bare | whole[outcome] | {
                        "component": component, "n": n, "paper": desk.paper, "at": at,
                        "position": trace.position, "outcome": outcome,
                    },
                )  # fmt: skip
            if book:  # one of the two, as it would be by itself
                call(desk.conn, "SELECT trading.lock_account(%s, 'broker')", desk.paper)
                data = trace.zero.alone(trace.position, 3)[0]
                call(desk.conn, FUNDING, desk.paper, Jsonb(data))

    for what, run in (
        ("without its lot", lambda: write("lote")),
        ("without its funding", lambda: write("funding")),
        ("with only one of the two", lambda: write("funding", "lote", book=True)),
    ):
        untouched(desk, "R7", f"a component {what}", run, "component_events")
    # nor is a row that does not say what it is of, nor one whose name says another thing
    # (F5E5A-15): the names of the T_k are only of its two outcomes, and these of no other name
    lot, class_ = {"order_id": trace.target, "trigger": "op:5"}, "component_events_clase"
    for outcome, wrong, why in (
        ("lote", {"trigger": None}, "component_events"),
        ("funding", {"funding_time": None}, "component_events"),
        ("sin_efecto", {"funding_time": at}, "component_events"),
        ("sin_efecto", lot, "component_events"),
        ("sin_efecto", {"name": ""}, "component_events_name_check"),
        ("sin_efecto", {"name": trace.zero.name}, class_),
        ("lote", {"name": trace.zero.name}, class_),
        ("funding", {"name": "objetivo:op:5"}, class_),
        ("funding_sin_efecto", {"name": trace.mark(at)[0]}, class_),
    ):
        kept = whole[outcome]
        whole[outcome] = kept | wrong
        untouched(desk, "R7", f"{outcome} with {wrong}", lambda o=outcome: write(o), why)
        whole[outcome] = kept
    accepted("R7", "one with nothing missing", lambda: write("sin_efecto", "funding_sin_efecto"))
    # and an event is of one component
    for outcome in ("sin_efecto", "funding_sin_efecto"):
        what = f"the same {outcome} in another component"
        untouched(desk, "R7", what, lambda o=outcome: write(o), "component_events_una_vez")


def test_what_the_simulator_resolved_together_is_not_booked_in_pieces(desk: Desk) -> None:
    pair = Pair(desk)
    pair.pays()

    def says(*names: str) -> dict[str, Any]:
        return {"evidence": desk.evidence(pair.position, componentes=list(names))}

    # two lots of which the simulator does not know the order: its evidence names their component
    first, second_ = names = [f"{order}:1" for order in pair.orders]
    name = "+".join(sorted(names))
    for n in range(2):
        lot = pair.own(n)[2](None)[0]
        deny(desk, lot | says(name), f"the lot {n} of a component", "componente")
    both = pair.branch("01")
    text = canonical({"sin_cota": False})
    silent = says()["evidence"] | {"evidence": text, "evidence_sha256": sha(text)}
    for what, said in (
        ("a component that its evidence does not name", says()),
        ("one by the names of its events", says(*names)),
        ("one by another name", says("+".join(sorted((first, f"{second_[:-1]}2"))))),
        ("one with another", says(name, "x")),
        ("one whose evidence says nothing", {"evidence": silent}),
    ):
        bad(desk, both[0] | said, what, "componente")
    booked(desk, both)
    # and from then on it is of the result: the evidence of what goes by itself names it
    order = desk.closing(pair.position, "1")
    data, left = desk.exit(order, pair.position, 1, pair.symbol)
    deny(desk, data | says(), "a lot whose evidence forgets a component", "componente")
    desk.settle((data | says(name), left))
    check("R7", desk.last(pair.position)[1:] == ("cerrada", 0), f"{desk.last(pair.position)}")


def test_a_lot_and_the_funding_after_it_are_not_booked_in_pieces(desk: Desk) -> None:
    # the target is executed a second before T_0: they compete, and nothing is due yet. With
    # half a second T_1, a minute later, follows them
    trace = Trace(desk)
    sale = trace.sold(1, trace.zero.at - SECOND)
    data = sale[2](None)[0]
    name = "+".join(sorted((trace.zero.name, sale[0])))
    named = desk.evidence(trace.position, componentes=[name])
    deny(desk, data | {"evidence": named}, "a lot that its component leaves behind", "componente")
    whole = desk.component(
        trace.position, trace.zero.released, sale, trace.zero.paid(trace.position, 2),
        delta_us=HALF,
    )  # fmt: skip
    booked(desk, whole)
    between = trace.sold(1, trace.zero.at - SECOND / 2)[2](None)[0]
    deny(desk, between, "a lot before the funding of a component", "before what is booked")
    paid = trace.one.alone(trace.position, 2)[0]
    forgets = paid | {"evidence": desk.evidence(trace.position, componentes=[])}
    untouched(
        desk, "R7", "a funding whose evidence forgets a component",
        lambda: desk.send(FUNDING, forgets), "componente",
    )  # fmt: skip
    accepted("R7", "a funding by itself after it", lambda: desk.send(FUNDING, paid))


# R2: the same component again ---------------------------------------------------------------


def test_a_component_is_booked_once(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    data, left = trace.branch("zero exit one", exit_at, 1)
    other_branch = trace.branch("exit zero one", exit_at, 1)[0]
    view = booked(desk, (data, left))
    before = rows(desk)
    # the answer was lost: it is sent again, when the simulator already knows more
    later = data | {"evidence": desk.evidence(trace.position), "watermark": moment(desk.now())}
    for what, same in (("the same component", data), ("it, with more evidence", later)):
        again = accepted("R2", what, lambda d=same: sent(desk, d))
        check("R2", (again, rows(desk)) == (view, before), f"{what}: it writes: {again}")
    # each of its events is the one booked, and not another
    for n, sql in ((0, FUNDING), (1, SETTLE), (2, FUNDING)):
        alone = data["events"][n]["request"] | {"evidence": desk.evidence(trace.position)}
        again = accepted("R2", f"its event {n}", lambda s=sql, d=alone: desk.send(s, d))
        check("R2", (again, rows(desk)) == (view["events"][n], before), f"its event {n}: {again}")
    lot = data["events"][1]["request"] | {"evidence": desk.evidence(trace.position)}
    for what, sql, wrong in (
        ("another branch of the same events", COMPONENT, other_branch),
        ("it with another delta", COMPONENT, data | {"delta_us": DELTA + 1}),
        ("one of its lots with other tiers", SETTLE, lot | {"risk_tiers": "{}"}),
    ):
        refused("R2", what, lambda s=sql, d=wrong: desk.send(s, d), conflict=True)
        check("R2", rows(desk) == before, f"{what}: it writes")
    # a component does not take what is already booked by itself or in another
    fewer = changed(data, "events", data["events"][1:])
    untouched(desk, "R2", "a part of it", lambda: sent(desk, fewer), "component_events")


def test_a_component_does_not_take_what_is_booked_by_itself(desk: Desk) -> None:
    trace = Trace(desk)
    at = trace.zero.at - SECOND
    sale, paid = trace.sold(1, at), trace.zero.paid(trace.position, 2)
    late = desk.component(trace.position, trace.zero.released, sale, paid, delta_us=HALF)[0]
    # known when the lot is by itself: its event in the ledger would be the same one. Without a
    # delta, T_0 follows it
    soon = desk.component(trace.position, trace.known, sale, trace.mark(at), delta_us=0)[0]
    desk.settle(sale[2](None))
    before = rows(desk)
    for what, wrong in (("a component with a lot booked", late), ("one known with it", soon)):
        refused("R2", what, lambda d=wrong: sent(desk, d), conflict=True)
        check("R2", rows(desk) == before, f"{what}: something was left")
    data, left = trace.zero.alone(trace.position, 2)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    desk.libro.book = left
    again = trace.sold(1, trace.zero.at + SECOND), trace.zero.paid(trace.position, 1)
    data = desk.component(trace.position, trace.zero.released, *again, delta_us=0)[0]
    untouched(desk, "R2", "one with a funding booked", lambda: sent(desk, data), "orden_del")


# what a component must be -------------------------------------------------------------------


def test_what_is_not_a_component(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    data = trace.branch("zero exit one", exit_at, 1)[0]
    zero, lot, one = data["events"]
    far = {"name": "x", "outcome": "sin_efecto", "economic_at": moment(trace.zero.at - 30 * MINUTE),
           "released_at": moment(trace.zero.at)}  # fmt: skip
    near = {"name": f"mark:{stamp(exit_at)}", "outcome": "sin_efecto",
            "economic_at": moment(exit_at), "released_at": moment(trace.known)}  # fmt: skip
    twice = {"events": [near, zero, lot, one, near]}
    for what, wrong, why in (
        ("without events", data | {"events": []}, "null value"),
        ("of one event", data | {"events": [lot]}, "rama"),
        ("of the two T_k, whose order is causal", data | {"events": [zero, one]}, "rama"),
        ("with a far event", data | {"events": [far, zero, lot, one]}, "rama"),
        ("without delta", data | {"delta_us": None}, "null value"),
        ("with a negative delta", data | {"delta_us": -1}, "delta_us_check"),
        ("with a delta of half a minute", data | {"delta_us": 30_000_000}, "delta_us_check"),
        ("without its confirmation", data | {"confirmation_us": None}, "null value"),
        ("with another confirmation", data | {"confirmation_us": CONFIRMATION + 1}, "cronologia"),
        ("with an event twice", data | twice, "component_events_una_vez"),
        ("with a funding by another name", changed(data, "events.0.name", "x"),
         "component_events_clase"),
        ("with an event without a name", data | {"events": [near | {"name": ""}, lot]},
         "component_events"),
        ("with another outcome", changed(data, "events.0.outcome", "otro"), "component_events"),
        ("that books nothing", data | {"events": [near, near | {"name": "y"}]}, "books nothing"),
        ("of nobody", data | {"position_id": "nadie"}, "components"),
        ("released before it happens",
         changed(data, "events", [near | {"released_at": moment(exit_at - TINY)}, lot]),
         "component_events"),
    ):  # fmt: skip
        bad(desk, wrong, f"a component {what}", why)
    booked(desk, trace.branch("zero exit one", exit_at, 1), "the right one")


def test_every_event_is_known_when_the_last_one_is(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    good = trace.branch("zero exit one", exit_at, 1)
    # each of them, by itself, would be known before
    for n, request in (
        (0, trace.zero.alone(trace.position, 3)[0]),
        (1, trace.sold(1, exit_at)[2](None)[0]),
    ):
        wrong = changed(good[0], f"events.{n}.request", request)
        bad(desk, wrong, f"a component whose event {n} is known by itself", "cronologia")
    # what happened without effect also counts: it says when the component is known
    late = trace.latest + 5 * C
    nothing = trace.mark(exit_at, late)
    steps = (trace.zero.paid(trace.position, 3), nothing, trace.sold(1, exit_at),
             trace.one.paid(trace.position, 2))  # fmt: skip
    soon = desk.component(trace.position, trace.latest, *steps)[0]
    bad(desk, soon, "a component known before an event without effect", "cronologia")
    booked(desk, desk.component(trace.position, late, *steps), "one known after all of them")
    when = {row[2] for row in known(desk, trace.position) if row[2] is not None}
    check("R7", when == {late + C}, f"when its events are known: {when}")


# the funding that a component may not leave behind --------------------------------------------


def test_a_funding_whose_order_is_known_is_not_skipped(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    second_ = {"delta_us": 1_000_000}  # with 1 s, T_0 goes before the execution
    lot = trace.sold(1, exit_at)
    deny(desk, trace.sold(1, exit_at)[2](None)[0], "a lot by itself", "funding_pendiente")

    def pair(contracts: int) -> tuple[dict[str, Any], Any]:
        return desk.component(
            trace.position, trace.latest, lot, trace.one.paid(trace.position, contracts), **second_
        )

    bad(desk, pair(2)[0], "a component that skips T_0", "funding_pendiente")
    turned = desk.component(
        trace.position, trace.latest, trace.one.paid(trace.position, 3), lot, **second_
    )
    bad(desk, turned[0], "T_1, without T_0", "funding_pendiente")
    # named otherwise, T_0 is not a funding of the component
    disguised = desk.component(
        trace.position, trace.latest, lot, trace.mark(trace.zero.at),
        trace.one.paid(trace.position, 2),
    )  # fmt: skip
    bad(desk, disguised[0], "a component with T_0 under another name", "funding_pendiente")
    data, left = trace.zero.alone(trace.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    desk.libro.book = left
    wrong = pair(3)[0]
    bad(desk, wrong, "a funding of the contracts before the lot", "importe")
    booked(desk, pair(2), "the rest of it")
    check("R7", desk.last(trace.position) == (4, "abierta", 2), f"{desk.last(trace.position)}")


def test_the_mark_of_its_instant_does_not_stand_for_a_funding(desk: Desk) -> None:
    # of a rate of 0: a component may leave it out, and none of its lots goes past it
    trace = Trace(desk, rates=("0", "0.0001"))
    exit_at = trace.one.at + SECOND

    def build() -> tuple[dict[str, Any], Any]:
        near = trace.mark(trace.zero.at), trace.mark(trace.one.at - SECOND)
        steps = *near, trace.sold(3, exit_at), trace.one.nothing()
        return desk.component(trace.position, trace.latest, *steps, delta_us=1_000_000)

    bad(desk, build()[0], "a component with a mark in the place of T_0", "funding_pendiente")
    data, left = trace.zero.alone(trace.position, 3)
    accepted("R7", "T_0 by itself", lambda: desk.send(FUNDING, data))
    desk.libro.book = left
    booked(desk, build(), "the same one, with T_0 booked")


def test_a_funding_has_no_effect_only_when_its_branch_closed_the_position(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    paid, nothing = trace.zero.paid(trace.position, 3), trace.one.nothing()

    def build(*steps: Step) -> tuple[dict[str, Any], Any]:
        return desk.component(trace.position, max(trace.latest, exit_at), *steps)

    part, whole = trace.sold(1, exit_at), trace.sold(3, exit_at)
    bad(desk, build(paid, part, nothing)[0], "T_1 without effect, still open", "efecto: funding")
    bad(desk, build(paid, nothing, whole)[0], "T_1 without effect, before it", "efecto: funding")
    # nor is it any other event without effect, nor booked with nothing open
    generic: Step = (trace.one.name, "sin_efecto", (trace.one.at, trace.one.released))
    data = build(paid, whole, generic)[0]
    bad(desk, data, "T_1 with a generic outcome", "component_events_clase")
    charge = build(paid, trace.one.paid(trace.position, 3))[0]["events"][1]
    charged = changed(build(paid, whole, nothing)[0], "events.2", charge)
    bad(desk, charged, "T_1 booked with nothing open", "efecto: funding")
    # nobody announced it
    at = exit_at + SECOND
    other: Step = (f"funding:{stamp(at)}", "funding_sin_efecto", (at, trace.latest))
    bad(desk, build(paid, whole, nothing, other)[0], "a T_k nobody announced", "suceso")
    closed = desk.libro.book
    view = booked(desk, build(paid, whole, nothing), "the branch that closes before T_1")
    check("R7", view["events"][2] is None, f"what it answers of T_1: {view}")
    # and it is not booked later
    desk.libro.book = closed
    late = trace.one.alone(trace.position, 3)[0]
    untouched(desk, "R7", "T_1, later", lambda: desk.send(FUNDING, late), "posicion_cerrada")


def test_each_component_is_of_its_position(desk: Desk) -> None:
    trace = Trace(desk)
    other = Trace(desk, trace.zero.at)
    exit_at = trace.one.at + SECOND

    # a mark without effect is the last one released, so that both are known at once
    def build(of: Trace) -> tuple[dict[str, Any], Any]:
        steps = of.zero.paid(of.position, 3), of.sold(1, exit_at), of.one.paid(of.position, 2)
        return desk.component(of.position, other.latest, *steps, of.mark(exit_at, other.latest))

    good, foreign = build(trace), build(other)[0]
    lot = changed(good[0], "events.1.request", foreign["events"][1]["request"])
    bad(desk, lot, "a component with the lot of another", "suceso")
    # the order of a liquidation is born with its lot, and says of whom it is
    at = trace.zero.at - SECOND
    stranger = trace.liquidation(at, of=other.position)
    steps = stranger, trace.zero.paid(trace.position, 3)
    # with half a second of delta, the liquidation does not compete with T_1
    wrong = desk.component(trace.position, trace.zero.released, *steps, delta_us=HALF)[0]
    bad(desk, wrong, "a component with the liquidation of another", "is not of its position")
    first = changed(good[0], "events.0.request", foreign["events"][0]["request"])
    bad(desk, first, "a component with the funding of another", "is not of its position")
    # an entry has nothing before it to compete with
    entry, _, position = desk.entered(future_symbol())
    at = datetime.fromisoformat(entry[0]["chronology"]["economic_at"])
    nothing: Step = (f"mark:{stamp(at)}", "sin_efecto", (at, at))
    born = desk.component(position, at, ("entrada", "lote", lambda _: entry), nothing)
    bad(desk, born[0], "a component with an entry", "components")
    booked(desk, good, "the right one")
    # what a component settles does not open the way to what is not of it
    early = trace.sold(1, trace.zero.at - 5 * SECOND)[2](None)[0]
    deny(desk, early, "a lot by itself, before what is booked", "before what is booked")
    sale = other.sold(1, exit_at)[2](None)[0]
    deny(desk, sale, "a lot with a T_k that another component booked", "funding_pendiente")
    booked(desk, build(other), "the one of the other position")


def test_a_component_goes_after_what_is_booked(desk: Desk) -> None:
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    booked(desk, trace.branch("zero one exit", exit_at, 1))
    nothing = trace.mark(exit_at)
    early = trace.sold(1, exit_at - SECOND / 2)  # after T_1, and before that execution
    before = desk.component(trace.position, trace.known, early, nothing)
    bad(desk, before[0], "a component before what is booked", "before what is booked")
    # two operations of the target, a second apart: they compete, and one follows the other. The
    # first is of the instant of that execution, which is not before it
    first, last = trace.sold(1, exit_at, 1), trace.sold(1, exit_at + SECOND)
    turned = desk.component(trace.position, trace.known, last, nothing, first)
    bad(desk, turned[0], "two operations of an order, turned", "rama")
    right = desk.component(trace.position, trace.known, first, nothing, last)
    booked(desk, right, "two operations of an order")
    check("R7", desk.last(trace.position)[1:] == ("cerrada", 0), f"{desk.last(trace.position)}")


def test_a_late_funding_is_not_booked_after_a_component(desk: Desk) -> None:
    # nobody announced it, and its rate comes when a component already sold after its instant
    trace = Trace(desk)
    exit_at = trace.one.at + SECOND
    booked(desk, trace.branch("zero one exit", exit_at, 1))
    late = Due(desk, trace.symbol, exit_at)
    data = late.alone(trace.position, 2)[0]
    untouched(desk, "R7", "a late one", lambda: desk.send(FUNDING, data), "orden_del_funding")
