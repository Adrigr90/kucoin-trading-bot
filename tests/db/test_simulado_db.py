"""What the simulated account needs to be installed (02 §7.8, migration 0013), in the PostgreSQL
of the CI.

Rules, as "SI n | what failed":
  SI1 the account opened is the one that the library would open, whole, in one transaction;
  SI2 it is born paused, and asked again it does nothing, also when it is running;
  SI3 two at once open one account; with another capital it is a conflict, and nothing changes;
  SI4 only the owner opens an account, holds the feed or lets it go;
  SI5 a hold of the owner keeps every day from its instant until it ends, and those of the lives
      are not its business;
  SI6 it is of the last 14 days, and it is the same one when it is asked again;
  SI7 the approved versions are the ones that the code works out.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from kbot.core import jcs
from kbot.ledger.book import Book, aplicar
from kbot.ledger.db import as_stored
from kbot.ledger.events import Apertura
from kbot.ledger.reconcile import comprobar, stored
from kbot.strategies.breakout import Breakout
from kbot.strategies.mean_reversion import MeanReversion
from kbot.strategies.trend import Trend
from tests.db.test_alimento import VOLUME, drop_day, in_thread, interest, old_partitions, waits
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_ledger import post
from tests.db.test_resultados import call, check, refused

pytestmark = pytest.mark.db

OPEN = "SELECT trading.open_account(%s, %s)"
KEEP = "SELECT market.feed_keep(%s, %s)"
END = "SELECT market.feed_keep_end(%s)"
NOBODY = (
    "kbot_ingest",
    "kbot_strategy",
    "kbot_risk",
    "kbot_broker",
    "kbot_watchdog",
    "kbot_archive",
)
CAPITALS = ("10000", "10000.00", "0.01", "12345.678901234567890123")
# What an opening writes, by table.
PARTS = (
    ("trading", "paper_accounts"),
    ("ledger", "events"),
    ("ledger", "journal"),
    ("ledger", "postings"),
    ("ops", "halt_flags"),
    ("trading", "account_turns"),
)

Connect = Callable[..., psycopg.Connection]


def name() -> str:
    return f"prueba-{uuid.uuid4().hex}"


def rows_of(conn: psycopg.Connection, paper: int) -> dict[str, int]:
    return {
        table: int(
            call(conn, f"SELECT count(*) FROM {schema}.{table} WHERE paper_account_id = %s", paper)
        )
        for schema, table in PARTS
    }


def paused(conn: psycopg.Connection, paper: int) -> list[bool]:
    """Each thing said of the pause of the owner, in order."""
    rows = conn.execute(
        "SELECT raised FROM ops.halt_flags WHERE paper_account_id = %s"
        " AND kind = 'pausa_propietario' ORDER BY seq",
        (paper,),
    )
    return [row[0] for row in rows.fetchall()]


@pytest.fixture
def owner(connect: Connect) -> Iterator[psycopg.Connection]:
    """As the tool of the owner: the administrator with the role of the owner."""
    with connect("postgres") as conn:
        conn.execute("SET ROLE kbot_owner")
        yield conn


@pytest.mark.parametrize("capital", CAPITALS)
def test_the_opening_is_the_one_of_the_library(
    owner: psycopg.Connection, admin: psycopg.Connection, capital: str
) -> None:
    before = datetime.now(UTC) - timedelta(seconds=2)
    called = name()
    paper = call(owner, OPEN, called, Decimal(capital))
    row = admin.execute(
        "SELECT name, capital FROM trading.paper_accounts WHERE paper_account_id = %s", (paper,)
    ).fetchone()
    check("SI1", row == (called, Decimal(capital)), f"the account: {row}")
    said = admin.execute(
        "SELECT event_id, request, request_sha256 FROM ledger.events WHERE paper_account_id = %s",
        (paper,),
    ).fetchall()
    check("SI1", len(said) == 1, f"its events: {said}")
    event_id, request, sha = said[0]
    at = datetime.fromisoformat(request["at"])
    check("SI1", before < at < datetime.now(UTC) + timedelta(seconds=2), f"its instant: {at}")
    record, book = aplicar(Book(), Apertura(at, "apertura", Decimal(capital), event_id=event_id))
    check("SI1", sha == record.request_sha256, "the hash of its request")
    # the one of the library, said again: the same group, and nothing new
    group = as_stored(post(admin, paper, record))
    check("SI1", group == stored(record, record.request), f"another group: {group}")
    check("SI1", rows_of(admin, paper)["events"] == 1, "it was another event")
    result, after = comprobar(Book(), group)
    check("SI1", result.consistente and after == book, f"repeated: {result}")
    turns = admin.execute(
        "SELECT DISTINCT turn FROM ledger.events WHERE paper_account_id = %s"
        " UNION SELECT turn FROM ops.halt_flags WHERE paper_account_id = %s",
        (paper, paper),
    ).fetchall()
    check("SI1", turns == [(1,)], f"the turns of an opening: {turns}")


def test_an_account_is_born_paused_and_is_opened_once(
    owner: psycopg.Connection, admin: psycopg.Connection
) -> None:
    called = name()
    paper = call(owner, OPEN, called, 10000)
    check("SI2", paused(admin, paper) == [True], "born without the pause of the owner")
    whole = rows_of(admin, paper)
    check("SI2", call(owner, OPEN, called, 10000) == paper, "asked again: another account")
    check("SI2", call(owner, OPEN, called, Decimal("10000.0")) == paper, "the same capital")
    check("SI2", rows_of(admin, paper) == whole, "asked again, and it wrote")
    with owner.transaction():
        call(owner, "SELECT trading.lock_account(%s, 'propietario')", paper)
        call(owner, "SELECT ops.owner_halt(%s, false, 'en marcha')", paper)
    check("SI2", call(owner, OPEN, called, 10000) == paper, "asked again, running")
    check("SI2", paused(admin, paper) == [True, False], "it paused one that is running")


def test_another_capital_is_a_conflict(
    owner: psycopg.Connection, admin: psycopg.Connection
) -> None:
    called = name()
    paper = call(owner, OPEN, called, 10000)
    whole = rows_of(admin, paper)
    refused("SI3", "another capital", lambda: call(owner, OPEN, called, 10001), conflict=True)
    check("SI3", rows_of(admin, paper) == whole, "a refused opening wrote")
    for what, wrong in (("none", None), ("zero", 0), ("negative", -1)):
        other = name()
        refused("SI3", f"a capital of {what}", lambda w=wrong, o=other: call(owner, OPEN, o, w))
        left = call(admin, "SELECT count(*) FROM trading.paper_accounts WHERE name = %s", other)
        check("SI3", left == 0, f"an account with a capital of {what}")
    refused("SI3", "no name", lambda: call(owner, OPEN, None, 10000))


@pytest.mark.parametrize("ends", ["commit", "rollback"])
def test_two_at_once_open_one_account(
    connect: Connect, admin: psycopg.Connection, ends: str
) -> None:
    called = name()
    with ExitStack() as stack:
        one = stack.enter_context(connect("postgres", autocommit=False))
        two = stack.enter_context(connect("postgres"))
        for conn in (one, two):
            conn.execute("SET ROLE kbot_owner")
        first = call(one, OPEN, called, 10000)
        thread, out = in_thread(lambda: call(two, OPEN, called, 10000))
        check("SI3", waits(admin, two, thread), "the second one did not wait for the first")
        getattr(one, ends)()
        thread.join(10)
    check("SI3", "error" not in out, f"the second one: {out}")
    same = out["value"] == first
    check("SI3", same == (ends == "commit"), f"{ends}: {first} and {out['value']}")
    names = call(admin, "SELECT count(*) FROM trading.paper_accounts WHERE name = %s", called)
    check("SI3", names == 1, f"{names} accounts of one name")
    check("SI3", rows_of(admin, out["value"])["events"] == 1, "opened twice")


def test_only_the_owner(connect: Connect) -> None:
    now = datetime.now(UTC)
    for role in NOBODY:
        with connect(role) as conn:
            for what, sql, args in (
                ("opens an account", OPEN, (name(), 10000)),
                ("holds the feed", KEEP, (uuid.uuid4(), now)),
                ("lets the feed go", END, (uuid.uuid4(),)),
            ):
                refused(
                    "SI4", f"{role} {what}", lambda s=sql, a=args, c=conn: call(c, s, *a),
                    because="permission denied",
                )  # fmt: skip


def held(conn: psycopg.Connection, hold: uuid.UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT kind, desde, interest_id FROM market.feed_holds WHERE hold_id = %s ORDER BY kind",
        (hold,),
    ).fetchall()


def asked_long_ago(conn: psycopg.Connection, since: datetime) -> uuid.UUID:
    """A hold of the owner that was asked when its days were recent."""
    hold = uuid.uuid4()
    conn.execute(
        "INSERT INTO market.feed_holds (hold_id, kind, desde) VALUES (%s, 'abierta', %s)",
        (hold, since),
    )
    return hold


def midnight(days: int) -> datetime:
    """The beginning of the UTC day of that many days ago."""
    day = datetime.now(UTC).date() - timedelta(days=days)
    return datetime.combine(day, datetime.min.time(), UTC)


def test_a_hold_of_the_owner_keeps_the_days_from_its_instant(
    owner: psycopg.Connection, admin: psycopg.Connection, connect: Connect
) -> None:
    since = midnight(20)
    before, first, later = ((since + timedelta(days=n)).date() for n in (-1, 0, 3))
    for day in (before, first, later):
        old_partitions(admin, day)
    hold = asked_long_ago(admin, since)
    with connect("kbot_archive") as archive:
        for day in (first, later):
            refused("SI5", f"{day}, held", lambda d=day: drop_day(archive, d), because="open hold")
        check("SI5", drop_day(archive, before) == len(VOLUME), "a day of before the hold")
        check("SI5", call(owner, END, hold) is True, "the end of the hold")
        check("SI5", call(owner, END, hold) is False, "ended twice")
        for day in (first, later):
            check("SI5", drop_day(archive, day) == len(VOLUME), f"{day}, that nobody holds")
    rows = held(admin, hold)
    check("SI5", rows == [("abierta", since, None), ("cerrada", None, None)], f"{rows}")


@pytest.mark.parametrize("ends", ["COMMIT", "ROLLBACK"])
def test_a_hold_that_ends_while_a_day_is_pruned(
    connect: Connect, admin: psycopg.Connection, ends: str
) -> None:
    """The pruning waits, and it sees the hold as it was left."""
    since = midnight(18)
    old_partitions(admin, since.date())
    hold = asked_long_ago(admin, since)
    with connect("postgres") as one, connect("kbot_archive") as two:
        one.execute("SET ROLE kbot_owner")
        one.execute("BEGIN")
        call(one, END, hold)
        thread, out = in_thread(lambda: drop_day(two, since.date()))
        check("SI5", waits(admin, two, thread), "a pruning in the middle of the end of a hold")
        one.execute(ends)
        thread.join(10)
        if ends == "COMMIT":
            check("SI5", out.get("value") == len(VOLUME), f"let go, and it stays: {out}")
            return
        check("SI5", "open hold" in str(out.get("error")), f"pruned under a hold: {out}")
        call(one, END, hold)
        check("SI5", drop_day(two, since.date()) == len(VOLUME), "nobody holds it")


def test_a_hold_that_is_asked_while_a_day_is_pruned_waits(
    connect: Connect, admin: psycopg.Connection
) -> None:
    """What is given is not decided on days that another one is taking away."""
    day = midnight(17).date()
    old_partitions(admin, day)
    hold = uuid.uuid4()
    with connect("postgres") as one, connect("kbot_archive", autocommit=False) as two:
        one.execute("SET ROLE kbot_owner")
        drop_day(two, day)
        thread, out = in_thread(lambda: call(one, KEEP, hold, datetime.now(UTC)))
        check("SI5", waits(admin, one, thread), "a hold in the middle of a pruning")
        two.commit()
        thread.join(10)
        check("SI5", out.get("value") is True, f"the hold after the pruning: {out}")
        call(one, END, hold)


def test_a_hold_is_of_the_last_days_and_the_same_one(
    owner: psycopg.Connection, admin: psycopg.Connection
) -> None:
    now = datetime.now(UTC)
    for what, since in (
        ("of 15 days ago", now - timedelta(days=14, minutes=1)),
        ("of the future", now + timedelta(minutes=5)),
        ("without an instant", None),
    ):
        refused("SI6", f"a hold {what}", lambda s=since: call(owner, KEEP, uuid.uuid4(), s),
                because="last 14 days")  # fmt: skip
    refused("SI6", "a hold without a name", lambda: call(owner, KEEP, None, now),
            because="last 14 days")  # fmt: skip
    hold, since = uuid.uuid4(), now - timedelta(days=14) + timedelta(minutes=1)
    check("SI6", call(owner, KEEP, hold, since) is True, "a hold of the last 14 days")
    check("SI6", call(owner, KEEP, hold, since) is False, "the same one, asked again")
    later = since + timedelta(seconds=1)
    refused("SI6", "the same one, of later", lambda: call(owner, KEEP, hold, later), conflict=True)
    check("SI6", held(admin, hold) == [("abierta", since, None)], "one row for one hold")
    call(owner, END, hold)
    check("SI6", call(owner, KEEP, hold, since) is False, "one that has ended is not opened again")
    refused("SI6", "the end of another", lambda: call(owner, END, uuid.uuid4()),
            because="no hold of the owner")  # fmt: skip


def test_the_hold_of_a_life_is_not_of_the_owner(
    owner: psycopg.Connection, admin: psycopg.Connection
) -> None:
    hold, since = uuid.uuid4(), datetime.now(UTC)
    raised = interest(admin, f"senal-{hold}", True, f"P{hold.hex[:8].upper()}USDTM")
    admin.execute(
        "INSERT INTO market.feed_holds (hold_id, kind, interest_id, desde)"
        " VALUES (%s, 'abierta', %s, %s)",
        (hold, raised, since),
    )
    refused("SI5", "the end of the hold of a life", lambda: call(owner, END, hold),
            because="no hold of the owner")  # fmt: skip
    refused("SI6", "the hold of a life, asked as his", lambda: call(owner, KEEP, hold, since),
            conflict=True)  # fmt: skip
    admin.execute("SELECT market.feed_hold_close(%s)", (hold,))


def test_only_in_read_committed(owner: psycopg.Connection) -> None:
    """The three read after their lock what the others have written before it. Each one says it
    itself: what it calls later may say it too, and not on every way."""
    now = datetime.now(UTC)
    for sql, args, said in (
        (OPEN, (name(), 10000), "trading.open_account: only in READ COMMITTED"),
        (KEEP, (uuid.uuid4(), now), "market: feed_keep runs only in READ COMMITTED"),
        (END, (uuid.uuid4(),), "market: feed_keep_end runs only in READ COMMITTED"),
    ):
        for level in ("REPEATABLE READ", "SERIALIZABLE"):
            with owner.transaction(force_rollback=True):
                owner.execute(f"SET TRANSACTION ISOLATION LEVEL {level}")
                refused("SI3", f"{sql} in {level}", lambda s=sql, a=args: call(owner, s, *a),
                        because=said)  # fmt: skip


def test_the_approved_versions_are_the_ones_of_the_code(admin: psycopg.Connection) -> None:
    rows = admin.execute(
        "SELECT family, params_hash, params, ficha FROM config.strategy_versions"
        " WHERE approval = 'propietario, 20 nov 2026' ORDER BY family"
    ).fetchall()
    code = sorted(
        (ficha.family, ficha.params_hash(), jcs.canonicalize(ficha.params.as_json()).decode())
        for ficha in (Trend(), Breakout(), MeanReversion())
    )
    check("SI7", [row[:3] for row in rows] == code, f"{rows}\n{code}")
    check("SI7", [row[3] for row in rows] == ["§12.3.5", "§12.3.6", "§12.3.4"], "their fichas")
