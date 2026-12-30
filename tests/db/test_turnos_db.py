"""The turns of an account (02 §7.8.6, migration 0013), in the PostgreSQL of the CI.

Rules, as "Tn | what failed":
  T1 the number of a turn is the order in which the account was taken, and nothing else;
  T2 a transaction has one, with its savepoints; one that goes back leaves it to the next;
  T3 every row of an account says its turn, or its table is in the closed list;
  T4 each step of a life and each supervision leaves its row, with what it was given;
  T5 what is written without the account has none.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import STEP, SUPERVISE, Desk, future_symbol
from tests.db.test_ledger import new_paper
from tests.db.test_resultados import call, check
from tests.db.test_riesgo_db import LOCK, locked

pytestmark = pytest.mark.db

DAY = timedelta(days=1)

# With its reason, each table of trading, ledger and ops that has no turn.
WITHOUT = {
    "trading.paper_accounts": "the account itself, written before anybody can take it",
    "trading.account_turns": "the last number of each account",
    "trading.life_steps": "only the last step: each one is in market.feed_turns",
    "trading.signals": "of no account: svc-strategy",
    "trading.fee_observations": "of no account: the daily capture",
    "trading.fee_observation_pairs": "of no account: the daily capture",
    "trading.step_confirmations": "a measure, written when the step is already committed",
    "ledger.template_rules": "of the migrations",
    "ops.event_claims": "the delivery of an event, without the account",
    "ops.event_results": "the delivery of an event, without the account",
    "ops.event_resolutions": "the delivery of an event, without the account",
    "ops.heartbeats": "only the last beat: who looks at one keeps it",
    "ops.telegram_outbox": "the delivery of an event, without the account",
}
FLAG = (
    "INSERT INTO ops.halt_flags (paper_account_id, kind, raised, scope, cause, recorded_by,"
    " recorded_at) VALUES (%s, 'pausa_propietario', true, 'entradas', %s, 'prueba',"
    " clock_timestamp()) RETURNING turn"
)
# What a booking does with the step of its life: it is no other step.
BOOKED = "UPDATE trading.life_steps SET settled = false WHERE reservation_id = %s"
TOLD = (
    "SELECT kind, turn, reservation_id::text, batch_id, exhausted, complete"
    " FROM market.feed_turns WHERE paper_account_id = %s ORDER BY turn, place"
)


def flag(conn: psycopg.Connection, paper: int, name: str) -> int | None:
    """A row of the account, whatever it says: its turn."""
    given: int | None = call(conn, FLAG, paper, name)
    return given


def flags(conn: psycopg.Connection, paper: int) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT cause, turn FROM ops.halt_flags WHERE paper_account_id = %s ORDER BY turn, seq",
        (paper,),
    )
    return [(row[0], row[1]) for row in rows.fetchall()]


@pytest.fixture
def three(connect: Callable[..., psycopg.Connection]) -> Iterator[list[psycopg.Connection]]:
    with ExitStack() as stack:
        yield [stack.enter_context(connect("postgres")) for _ in range(3)]


def test_the_order_is_of_the_lock(
    admin: psycopg.Connection, three: list[psycopg.Connection]
) -> None:
    """F5E7-05: A has its transaction number before B, and takes the account after B."""
    paper = new_paper(admin)
    a, b, _ = three
    with a.transaction():
        first = int(call(a, "SELECT pg_current_xact_id()::text"))
        with b.transaction():
            second = int(call(b, "SELECT pg_current_xact_id()::text"))
            call(b, LOCK, paper, "broker")
            flag(b, paper, "B")
        call(a, LOCK, paper, "broker")
        flag(a, paper, "A")
    check("T1", first < second, "the case: the number of A is the smaller one")
    check("T1", flags(admin, paper) == [("B", 1), ("A", 2)], f"{flags(admin, paper)}")


@pytest.mark.parametrize("seed", range(40))
def test_any_history(admin: psycopg.Connection, three: list[psycopg.Connection], seed: int) -> None:
    """Transactions that get their number whenever they like, with savepoints that go back, and
    that commit or not. What is left says who took the account after whom, and misses nobody."""
    chance = random.Random(seed)
    paper = new_paper(admin)
    waiting = list(three)
    for conn in waiting:
        conn.execute("BEGIN")
        if chance.random() < 0.5:
            conn.execute("SELECT pg_current_xact_id()")
    chance.shuffle(waiting)
    expected: list[tuple[str, int]] = []
    turns = 0
    for n in range(9):
        conn = waiting.pop(0)
        call(conn, LOCK, paper, "broker")
        kept: list[str] = []
        for m in range(chance.randint(0, 3)):
            name, inside = f"{n}.{m}", chance.random()
            if inside < 0.5:
                flag(conn, paper, name)
                kept.append(name)
                continue
            conn.execute("SAVEPOINT s")
            flag(conn, paper, name)
            if inside < 0.75:
                conn.execute("RELEASE s")
                kept.append(name)
            else:
                conn.execute("ROLLBACK TO s")
        if chance.random() < 0.7:
            conn.execute("COMMIT")
            turns += bool(kept)
            expected += [(name, turns) for name in kept]
        else:
            conn.execute("ROLLBACK")
        conn.execute("BEGIN")
        if chance.random() < 0.5:
            conn.execute("SELECT pg_current_xact_id()")
        waiting.append(conn)
    for conn in waiting:
        conn.execute("ROLLBACK")
    found = flags(admin, paper)
    check("T1", sorted(found) == sorted(expected), f"{found} and not {expected}")
    told = [(kind, turn) for kind, turn, *_ in admin.execute(TOLD, (paper,)).fetchall()]
    check("T2", told == [("turno", n + 1) for n in range(turns)], f"{told} and not {turns}")


def test_each_attempt_is_a_step(admin: psycopg.Connection, feed_partitions: None) -> None:
    """F5E7-06: two attempts at a batch, the first one without work left; and what the owner asks
    between two silent steps is between them."""
    desk = Desk(admin)
    _, life, _ = desk.consumed(future_symbol())
    (n, end), paper = desk.batch(), desk.paper
    before = call(
        admin, "SELECT last FROM trading.account_turns WHERE paper_account_id = %s", paper
    )

    def step(batch: int, until: Any, exhausted: bool) -> None:
        with locked(admin, paper, "broker"):
            call(admin, STEP, paper, life, batch, until, exhausted)

    step(n, None, True)
    step(n, end, False)
    with locked(admin, paper, "broker"):
        flag(admin, paper, "between")
    m, later = desk.batch()
    step(m, later, False)
    with admin.transaction(force_rollback=True):
        call(admin, LOCK, paper, "broker")
        admin.execute(BOOKED, (life,))
        rows = admin.execute(TOLD, (paper,)).fetchall()
        check("T4", rows[-1][0] == "paso" and rows[-1][1] == before + 4, f"it was one: {rows[-1]}")
    with locked(admin, paper, "broker"):
        whole = call(admin, SUPERVISE, paper, m, later)
    rows = [row for row in admin.execute(TOLD, (paper,)).fetchall() if row[1] > before]
    steps = [
        ("paso", 1, life, n, True, None),
        ("paso", 2, life, n, False, None),
        ("turno", 3, None, None, None, None),
        ("paso", 4, life, m, False, None),
        ("marca", 5, None, m, None, True),
    ]
    given = [(kind, turn - before, *rest) for kind, turn, *rest in rows if kind != "turno"]
    check("T4", whole is True, "the case: the round is whole")
    check("T4", given == [s for s in steps if s[0] != "turno"], f"{given}")
    check("T1", dict(flags(admin, paper))["between"] == before + 3, "between the two steps")


def test_the_turn_says_when_and_whose(admin: psycopg.Connection, feed_partitions: None) -> None:
    """The hour is the one of its lock, and not that of its rows; and the session, if any."""
    desk = Desk(admin)
    query = (
        "SELECT kind, at, class, run_id, complete FROM market.feed_turns"
        " WHERE paper_account_id = %s ORDER BY turn DESC, place DESC LIMIT 1"
    )
    for run in (None, "una-sesion"):
        with admin.transaction():
            at = call(admin, LOCK, desk.paper, "broker")
            call(admin, "SELECT set_config('kbot.session.broker', %s, true)", run or "")
            flag(admin, desk.paper, "x")
        row = admin.execute(query, (desk.paper,)).fetchone()
        check("T2", row == ("turno", at, "broker", run, None), f"{row}, taken at {at} by {run}")
    desk = Desk(admin)  # the other one is halted by its flags
    _, life, _ = desk.consumed(future_symbol())
    n, end = desk.batch()
    for exhausted in (True, False):
        with admin.transaction():
            at = call(admin, LOCK, desk.paper, "broker")
            call(admin, STEP, desk.paper, life, n, end, exhausted)
            whole = call(admin, SUPERVISE, desk.paper, n, desk.now() - DAY)
        row = admin.execute(query, (desk.paper,)).fetchone()
        want = ("marca", at, "broker", None, not exhausted)
        check("T4", whole is not exhausted and row == want, f"{row}, and not {want}")


def test_without_the_account_there_is_no_turn(admin: psycopg.Connection) -> None:
    paper = new_paper(admin)
    check("T5", flag(admin, paper, "alone") is None, "nobody took the account")
    row = admin.execute(TOLD, (paper,)).fetchone()
    check("T5", row is None, f"{row}")


def test_every_table_says_whose_turn_it_is(admin: psycopg.Connection) -> None:
    rows = admin.execute(
        "SELECT n.nspname || '.' || c.relname, pg_get_expr(d.adbin, d.adrelid)"
        " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'turn'"
        " LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum"
        " WHERE n.nspname IN ('trading', 'ledger', 'ops') AND c.relkind IN ('r', 'p')"
    ).fetchall()
    without = {name for name, given in rows if given is None}
    check("T3", without == set(WITHOUT), f"{sorted(without ^ set(WITHOUT))}")
    other = {name for name, given in rows if given not in (None, "trading.this_turn()")}
    check("T3", other == {"trading.stop_watermarks"}, f"{sorted(other)}")
