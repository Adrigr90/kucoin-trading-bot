"""The feed of the simulator in PostgreSQL (02 §7.3; F5-E3b), in the PostgreSQL of the CI.

The recorder writes as kbot_ingest; the three functions of the interest and the holds run as
the administrator here, because nobody has EXECUTE on them in F5-E3. The batches are one chain
shared by every test: each one appends after the last, with its mark now.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

pytestmark = pytest.mark.db

# The rules of these tests, as "An | what failed":
#   A1 the batch: one transaction, a chain without jumps, its counts and its mark (§7.3.4);
#   A2 the selection: one valid book and one proof a second, every invalid book (F5E3-01);
#   A3 the interest and the answer of the coverage to each alta (§7.3.3);
#   A4 the hold and its desde, the oldest dependency (F5E3-04);
#   A5 the partitions and the pruning, never of a held day (§7.3.7);
#   A6 insert-only, and who writes and executes what.

Connect = Callable[..., psycopg.Connection]
VOLUME = ("feed_trades", "feed_marks", "feed_books", "feed_proofs")
CONTROL = ("feed_batches", "feed_disconnections", "feed_interest", "feed_coverage", "feed_holds")
OWNED = (
    "market.feed_interest_set(text,text,text,text,boolean)",
    "market.feed_hold_open(uuid,bigint)",
    "market.feed_hold_close(uuid)",
)


def check(rule: str, condition: bool, what: str) -> None:
    if not condition:
        raise AssertionError(f"{rule} | {what}")


def refused(rule: str, what: str, run: Callable[[], Any], because: str = "") -> None:
    """``run`` fails; with ``because``, by the check that says it, not by another one."""
    try:
        run()
    except psycopg.Error as error:
        primary = error.diag.message_primary or ""
        check(rule, because in primary, f"{what}: refused otherwise: {primary}")
        return
    raise AssertionError(f"{rule} | {what}: accepted")


def accepted(rule: str, what: str, run: Callable[[], Any]) -> Any:
    try:
        return run()
    except psycopg.Error as error:
        raise AssertionError(f"{rule} | {what}: refused: {error.diag.message_primary}") from error


def second(t: datetime) -> datetime:
    return t.replace(microsecond=0)


@dataclass
class Batch:
    """The rows of one batch, as the recorder would write them, and its mark."""

    hasta: datetime
    trades: list[tuple[Any, ...]] = field(default_factory=list)
    marks: list[tuple[Any, ...]] = field(default_factory=list)
    books: list[tuple[Any, ...]] = field(default_factory=list)
    proofs: list[tuple[Any, ...]] = field(default_factory=list)
    disconnections: list[tuple[Any, ...]] = field(default_factory=list)
    coverage: list[tuple[Any, ...]] = field(default_factory=list)
    lost: tuple[datetime, datetime] | None = None


def trade(recibido: datetime, sequence: int, price: str = "100.5", symbol: str = "XBTUSDTM"):
    return (recibido, "FUTURES", symbol, str(int(recibido.timestamp() * 1000)), str(sequence),
            price, "2", "buy")  # fmt: skip


def mark(recibido: datetime, symbol: str = "XBTUSDTM", value: str = "100.4"):
    return (recibido, symbol, str(int(recibido.timestamp() * 1000)), value)


def book(
    recibido: datetime,
    valid: bool = True,
    symbol: str = "XBTUSDTM",
    depth: int = 50,
    market: str = "FUTURES",
):
    if valid:
        return (second(recibido), recibido, market, symbol, depth, True, 7, recibido,
                Jsonb([["100.4", "3"]]), Jsonb([["100.6", "2"]]), None)  # fmt: skip
    return (second(recibido), recibido, market, symbol, depth, False, None, None, None, None,
            "secuencia_retrocede")  # fmt: skip


def proof(recibido: datetime, market: str = "FUTURES"):
    return (second(recibido), recibido, market)


def last_batch(conn: psycopg.Connection) -> tuple[int, datetime | None]:
    row = conn.execute(
        "SELECT batch_id, hasta FROM market.feed_batches ORDER BY batch_id DESC LIMIT 1"
    ).fetchone()
    return (0, None) if row is None else (int(row[0]), row[1])


def insert_rows(conn: psycopg.Connection, batch_id: int, b: Batch) -> None:
    for r in b.trades:
        conn.execute(
            "INSERT INTO market.feed_trades (recibido, batch_id, market, symbol, kucoin_time,"
            " sequence, price, size, side) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (r[0], batch_id, *r[1:]),
        )
    for r in b.marks:
        conn.execute(
            "INSERT INTO market.feed_marks (recibido, batch_id, symbol, kucoin_time, value)"
            " VALUES (%s, %s, %s, %s, %s)",
            (r[0], batch_id, *r[1:]),
        )
    for r in b.books:
        conn.execute(
            "INSERT INTO market.feed_books (segundo, recibido, batch_id, market, symbol, depth,"
            " valid, sequence, published_at, bids, asks, reason)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (r[0], r[1], batch_id, *r[2:]),
        )
    for r in b.proofs:
        conn.execute(
            "INSERT INTO market.feed_proofs (segundo, recibido, batch_id, market)"
            " VALUES (%s, %s, %s, %s)",
            (r[0], r[1], batch_id, r[2]),
        )
    for r in b.disconnections:
        conn.execute(
            "INSERT INTO market.feed_disconnections (market, started_at, recibido, batch_id,"
            " cause) VALUES (%s, %s, %s, %s, %s)",
            (r[0], r[1], r[2], batch_id, r[3]),
        )
    for r in b.coverage:
        conn.execute(
            "INSERT INTO market.feed_coverage (batch_id, market, symbol, kind, interest_id,"
            " desde, hasta, cause) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (batch_id, *r),
        )


def write(
    conn: psycopg.Connection,
    b: Batch,
    extra: dict[str, int] | None = None,
    previous: int | str | None = "last",
) -> int:
    """Writes ``b`` as the next batch, in one transaction: its rows, then its row, which
    counts them (plus ``extra``, to count wrong) and names the previous one."""
    with conn.transaction():
        last, _ = last_batch(conn)
        batch_id = last + 1
        insert_rows(conn, batch_id, b)
        counts = {
            "trades": len(b.trades),
            "marks": len(b.marks),
            "books": len(b.books),
            "proofs": len(b.proofs),
            "disconnections": len(b.disconnections),
            "coverage": len(b.coverage),
        }
        for name, delta in (extra or {}).items():
            counts[name] += delta
        named = (last or None) if previous == "last" else previous
        conn.execute(
            "INSERT INTO market.feed_batches (batch_id, previous, hasta, lost_from, lost_to,"
            " trades, marks, books, proofs, disconnections, coverage, sha256)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                batch_id,
                named,
                b.hasta,
                *(b.lost or (None, None)),
                *counts.values(),
                hashlib.sha256(f"lote {batch_id}".encode()).hexdigest(),
            ),
        )
    return batch_id


def now_batch(conn: psycopg.Connection, **rows: Any) -> Batch:
    """A batch whose mark is the next whole second, and a second after the last mark: the rows
    received just before it are of a second no other batch of these tests has. It waits for
    that second rather than run ahead of the clock, which the desde of a hold reads."""
    _, last = last_batch(conn)
    while True:
        hasta = second(datetime.now(UTC)) + timedelta(seconds=1)
        if last is None or hasta >= last + timedelta(seconds=1):
            return Batch(hasta=hasta, **rows)
        time.sleep(0.05)


def just_before(b: Batch, ms: int = 300) -> datetime:
    return b.hasta - timedelta(milliseconds=ms)


@pytest.fixture(scope="module", autouse=True)
def feed_partitions(connect: Connect) -> None:
    with connect("kbot_archive") as conn:
        conn.execute("SELECT market.feed_prepare_partitions()")


@pytest.fixture
def ingest(connect: Connect) -> Iterator[psycopg.Connection]:
    with connect("kbot_ingest") as conn:
        yield conn


def count(conn: psycopg.Connection, table: str, batch_id: int) -> int:
    row = conn.execute(f"SELECT count(*) FROM market.{table} WHERE batch_id = %s", (batch_id,))
    found = row.fetchone()
    return int(found[0]) if found else -1


# A1: the batch --------------------------------------------------------------------------------


def test_a_batch_writes_its_rows_and_names_the_previous(ingest: psycopg.Connection) -> None:
    b = now_batch(ingest)
    t = just_before(b)
    b.trades = [trade(t, 1), trade(t, 2)]
    b.marks = [mark(t)]
    b.books = [book(t), book(t + timedelta(milliseconds=50), valid=False)]
    b.proofs = [proof(t)]
    before, _ = last_batch(ingest)
    batch_id = accepted("A1", "a whole batch", lambda: write(ingest, b))
    check("A1", batch_id == before + 1, "the next of the chain")
    row = ingest.execute(
        "SELECT previous FROM market.feed_batches WHERE batch_id = %s", (batch_id,)
    ).fetchone()
    check("A1", row is not None and row[0] == (before or None), "it names the previous one")
    check("A1", count(ingest, "feed_trades", batch_id) == 2, "its trades")
    check("A1", count(ingest, "feed_books", batch_id) == 2, "its books")


def test_a_batch_that_does_not_count_its_rows_is_refused(ingest: psycopg.Connection) -> None:
    for name in ("trades", "marks", "books", "proofs"):
        b = now_batch(ingest)
        t = just_before(b)
        b.trades, b.marks, b.books, b.proofs = [trade(t, 3)], [mark(t)], [book(t)], [proof(t)]
        refused(
            "A1",
            f"one {name} too many in the count",
            lambda b=b, name=name: write(ingest, b, {name: 1}),
            "does not count its rows",
        )


def test_a_row_at_or_after_the_mark_is_refused(ingest: psycopg.Connection) -> None:
    b = now_batch(ingest)
    b.trades = [trade(b.hasta, 4)]
    refused("A1", "a trade received at the mark", lambda: write(ingest, b), "at or after its mark")
    b = now_batch(ingest)
    b.proofs = [proof(b.hasta + timedelta(milliseconds=10))]
    refused("A1", "a proof after the mark", lambda: write(ingest, b), "at or after its mark")


def test_nothing_enters_a_written_batch(ingest: psycopg.Connection) -> None:
    b = now_batch(ingest)
    b.trades = [trade(just_before(b), 5)]
    batch_id = write(ingest, b)
    late = Batch(hasta=b.hasta, trades=[trade(just_before(b), 6)])
    refused(
        "A1",
        "a row of a batch already written",
        lambda: insert_rows(ingest, batch_id, late),
        "is already written",
    )
    check("A1", count(ingest, "feed_trades", batch_id) == 1, "the batch keeps its rows")


def test_rows_without_their_batch_never_commit(ingest: psycopg.Connection) -> None:
    last, _ = last_batch(ingest)
    b = now_batch(ingest)
    b.trades = [trade(just_before(b), 7)]

    def orphan() -> None:
        with ingest.transaction():
            insert_rows(ingest, last + 1, b)

    refused("A1", "rows whose batch is never written", orphan, "violates foreign key")
    check("A1", count(ingest, "feed_trades", last + 1) == 0, "nothing of it stays")


def test_a_failed_batch_leaves_nothing(ingest: psycopg.Connection) -> None:
    last, _ = last_batch(ingest)
    b = now_batch(ingest)
    t = just_before(b)
    b.trades = [trade(t, 8)]
    b.books = [book(t), book(t + timedelta(milliseconds=1))]  # two valid in one second
    refused("A1", "a batch with a broken row", lambda: write(ingest, b), "duplicate key")
    for table in ("feed_trades", "feed_books"):
        check("A1", count(ingest, table, last + 1) == 0, f"no {table} of the failed batch")
    check("A1", last_batch(ingest)[0] == last, "the chain does not move")


def test_the_chain_never_goes_back_nor_jumps(ingest: psycopg.Connection) -> None:
    write(ingest, now_batch(ingest))
    last, hasta = last_batch(ingest)
    assert hasta is not None
    refused(
        "A1",
        "a mark before the previous one",
        lambda: write(ingest, Batch(hasta=hasta - timedelta(seconds=1))),
        "goes back from its previous one",
    )
    refused(
        "A1",
        "a previous that is not the last",
        lambda: write(ingest, now_batch(ingest), previous=max(last - 1, 1) if last > 1 else None),
        "violates check constraint",
    )
    refused(
        "A1",
        "a mark inside a second",
        lambda: write(ingest, Batch(hasta=hasta + timedelta(milliseconds=500))),
        "violates check constraint",
    )
    check("A1", write(ingest, Batch(hasta=hasta)) == last + 1, "the same mark again, empty")


def test_the_lost_interval_comes_after_the_previous_mark(ingest: psycopg.Connection) -> None:
    write(ingest, now_batch(ingest))
    _, hasta = last_batch(ingest)
    assert hasta is not None
    b = now_batch(ingest)
    b.lost = (hasta - timedelta(seconds=5), b.hasta - timedelta(seconds=1))
    refused("A1", "lost before the previous mark", lambda: write(ingest, b), "previous mark")
    b = now_batch(ingest)
    b.lost = (hasta, b.hasta)
    accepted("A1", "lost from the previous mark to its own", lambda: write(ingest, b))


# A2: the selection ----------------------------------------------------------------------------


def test_one_valid_book_a_second_and_every_invalid_one(ingest: psycopg.Connection) -> None:
    b = now_batch(ingest)
    t = second(just_before(b, 900))
    b.books = [
        book(t + timedelta(milliseconds=100), valid=False),
        book(t + timedelta(milliseconds=200), valid=False),
        book(t + timedelta(milliseconds=300)),
        book(t + timedelta(milliseconds=300), depth=5),
    ]
    accepted("A2", "two invalid and one valid a second, by depth", lambda: write(ingest, b))
    b = now_batch(ingest)
    t = second(just_before(b, 900))
    b.books = [book(t + timedelta(milliseconds=100)), book(t + timedelta(milliseconds=200))]
    refused("A2", "two valid books in one second", lambda: write(ingest, b), "duplicate key")


def test_an_invalid_book_has_no_levels_and_a_valid_one_all(ingest: psycopg.Connection) -> None:
    b = now_batch(ingest)
    t = just_before(b)
    bad = list(book(t, valid=False))
    bad[8] = Jsonb([["100.4", "3"]])  # bids
    b.books = [tuple(bad)]
    refused("A2", "an invalid book with its levels", lambda: write(ingest, b), "check constraint")
    b = now_batch(ingest)
    good = list(book(just_before(b)))
    good[6] = None  # its sequence C
    b.books = [tuple(good)]
    refused("A2", "a valid book without C", lambda: write(ingest, b), "check constraint")
    b = now_batch(ingest)
    wrong = list(book(just_before(b)))
    wrong[0] = wrong[0] - timedelta(seconds=1)
    b.books = [tuple(wrong)]
    refused("A2", "a book in the wrong second", lambda: write(ingest, b), "check constraint")


def test_one_proof_a_second(ingest: psycopg.Connection) -> None:
    b = now_batch(ingest)
    t = second(just_before(b, 900))
    b.proofs = [proof(t + timedelta(milliseconds=100)), proof(t + timedelta(milliseconds=800))]
    refused("A2", "two proofs of one second", lambda: write(ingest, b), "duplicate key")
    b = now_batch(ingest)
    t = second(just_before(b, 900))
    b.proofs = [proof(t + timedelta(milliseconds=800)), proof(t, market="SPOT")]
    accepted("A2", "one a second for each connection", lambda: write(ingest, b))


# A3: the interest and the coverage ------------------------------------------------------------


def interest(
    admin: psycopg.Connection,
    owner: str,
    on: bool,
    symbol: str = "XBTUSDTM",
    market: str = "FUTURES",
) -> int:
    row = admin.execute(
        "SELECT market.feed_interest_set(%s, %s, 'senal', %s, %s)", (market, symbol, owner, on)
    ).fetchone()
    check("A3", row is not None and row[0] is not None, "the interest gives its row")
    assert row is not None
    return int(row[0])


def test_an_owner_has_one_alta_at_a_time_and_its_baja(admin: psycopg.Connection) -> None:
    owner = f"senal-{uuid.uuid4()}"
    alta = interest(admin, owner, True)
    check("A3", interest(admin, owner, True) == alta, "the same alta twice gives the first")
    baja = interest(admin, owner, False)
    check("A3", baja != alta, "the baja is its own row")
    check("A3", interest(admin, owner, False) == baja, "the same baja twice gives the first")
    row = admin.execute(
        "SELECT alta FROM market.feed_interest WHERE interest_id = %s", (baja,)
    ).fetchone()
    check("A3", row is not None and row[0] == alta, "the baja names its alta")
    again = interest(admin, owner, True)
    check("A3", again not in (alta, baja), "a new alta after the baja")
    refused(
        "A3",
        "a baja without an alta",
        lambda: interest(admin, f"nadie-{uuid.uuid4()}", False),
        "to lower",
    )


def test_each_alta_has_one_answer(admin: psycopg.Connection, ingest: psycopg.Connection) -> None:
    owner = f"senal-{uuid.uuid4()}"
    alta = interest(admin, owner, True)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "abierta", alta, just_before(b, 120_000), None, None)]
    accepted("A3", "the answer of an alta", lambda: write(ingest, b))
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "abierta", alta, just_before(b), None, None)]
    refused("A3", "a second answer to the alta", lambda: write(ingest, b), "its answer")
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "imposible", alta, None, None, "grabador_parado")]
    refused("A3", "an impossible one after the open one", lambda: write(ingest, b), "its answer")
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "cerrada", alta, None, b.hasta, None)]
    refused("A3", "a close before the baja", lambda: write(ingest, b), "open and lowered")
    interest(admin, owner, False)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "cerrada", alta, None, b.hasta + timedelta(seconds=1),
                   None)]  # fmt: skip
    refused("A3", "a close after the mark", lambda: write(ingest, b), "at or after its mark")
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "cerrada", alta, None, b.hasta, None)]
    accepted("A3", "its close at the mark, once lowered", lambda: write(ingest, b))


def test_an_answer_is_of_its_alta(admin: psycopg.Connection, ingest: psycopg.Connection) -> None:
    owner = f"senal-{uuid.uuid4()}"
    alta = interest(admin, owner, True)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "ETHUSDTM", "abierta", alta, just_before(b), None, None)]
    refused("A3", "the answer of another instrument", lambda: write(ingest, b), "not of an alta")
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "imposible", alta, just_before(b), None,
                   "grabador_parado")]  # fmt: skip
    refused("A3", "an impossible one with its desde", lambda: write(ingest, b), "check constraint")
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "abierta", alta, b.hasta, None, None)]
    refused("A3", "an open one from its mark", lambda: write(ingest, b), "at or after its mark")
    baja = interest(admin, owner, False)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "imposible", baja, None, None, "grabador_parado")]
    refused("A3", "the answer of a baja", lambda: write(ingest, b), "not of an alta")
    b = now_batch(ingest)
    b.coverage = [("FUTURES", "XBTUSDTM", "imposible", alta, None, None, "sin_datos_validos")]
    accepted("A3", "an impossible answer, its only one", lambda: write(ingest, b))


# A4: the hold ---------------------------------------------------------------------------------


def hold_open(admin: psycopg.Connection, hold: uuid.UUID, alta: int) -> datetime:
    row = admin.execute("SELECT market.feed_hold_open(%s, %s)", (hold, alta)).fetchone()
    assert row is not None
    return row[0]


def test_a_hold_takes_the_oldest_dependency(
    admin: psycopg.Connection, ingest: psycopg.Connection
) -> None:
    symbol = f"H{uuid.uuid4().hex[:8].upper()}USDTM"
    b = now_batch(ingest)
    old = just_before(b, 40_000)
    b.books = [book(old, symbol=symbol), book(just_before(b), symbol=symbol, depth=5)]
    b.marks = [mark(just_before(b, 20_000), symbol=symbol)]
    b.proofs = [proof(just_before(b))]
    write(ingest, b)
    alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol)
    hold = uuid.uuid4()
    refused("A4", "a hold before the answer", lambda: hold_open(admin, hold, alta), "coverage")
    b = now_batch(ingest)
    start = just_before(b, 10_000)
    b.coverage = [("FUTURES", symbol, "abierta", alta, start, None, None)]
    write(ingest, b)
    try:
        desde = hold_open(admin, hold, alta)
        check("A4", desde == old, "the last book of depth 50, the oldest of the last ones")
        check("A4", hold_open(admin, hold, alta) == desde, "the same hold twice gives its desde")
        other = interest(admin, f"senal-{uuid.uuid4()}", True, symbol)
        refused(
            "A4", "the hold with another alta", lambda: hold_open(admin, hold, other), "another"
        )
    finally:
        admin.execute("SELECT market.feed_hold_close(%s)", (hold,))
    admin.execute("SELECT market.feed_hold_close(%s)", (hold,))
    rows = admin.execute(
        "SELECT count(*) FROM market.feed_holds WHERE hold_id = %s AND kind = 'cerrada'", (hold,)
    ).fetchone()
    check("A4", rows is not None and rows[0] == 1, "closed once")
    refused(
        "A4",
        "a close without its opening",
        lambda: admin.execute("SELECT market.feed_hold_close(%s)", (uuid.uuid4(),)),
        "no hold",
    )


def opened(
    admin: psycopg.Connection,
    ingest: psycopg.Connection,
    market: str,
    symbol: str,
    b: Batch,
    start: datetime,
) -> datetime:
    """The desde of a hold of a new alta of ``symbol``, whose rows ``b`` writes, answered open
    from ``start``; the hold is closed again."""
    write(ingest, b)
    alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol, market)
    answer = now_batch(ingest)
    answer.coverage = [(market, symbol, "abierta", alta, start, None, None)]
    write(ingest, answer)
    hold = uuid.uuid4()
    try:
        return hold_open(admin, hold, alta)
    finally:
        admin.execute("SELECT market.feed_hold_close(%s)", (hold,))


def test_a_hold_waits_for_each_of_its_dependencies(
    admin: psycopg.Connection, ingest: psycopg.Connection
) -> None:
    symbol = f"M{uuid.uuid4().hex[:8].upper()}USDTM"
    b = now_batch(ingest)
    old = just_before(b, 30_000)
    b.books = [book(just_before(b), symbol=symbol)]
    b.marks = [mark(old, symbol=symbol)]
    b.proofs = [proof(just_before(b))]
    desde = opened(admin, ingest, "FUTURES", symbol, b, just_before(b, 100))
    check("A4", desde == old, "the last mark, the oldest")
    # The proofs are of the connection: the last one of Spot, a second after any other.
    symbol = f"S{uuid.uuid4().hex[:8].upper()}-USDT"
    b = now_batch(ingest)
    row = ingest.execute(
        "SELECT max(segundo) FROM market.feed_proofs WHERE market = 'SPOT'"
    ).fetchone()
    old = just_before(b, 30_000)
    if row is not None and row[0] is not None:
        old = max(old, row[0] + timedelta(milliseconds=1100))
    b.books = [book(just_before(b), symbol=symbol, market="SPOT")]
    b.proofs = [proof(old, market="SPOT")]
    desde = opened(admin, ingest, "SPOT", symbol, b, just_before(b, 100))
    check("A4", desde == old, "the last proof, the oldest")
    symbol = f"C{uuid.uuid4().hex[:8].upper()}USDTM"
    b = now_batch(ingest)
    b.books = [book(just_before(b), symbol=symbol)]
    b.marks = [mark(just_before(b), symbol=symbol)]
    b.proofs = [proof(just_before(b))]
    start = b.hasta - timedelta(seconds=90)
    desde = opened(admin, ingest, "FUTURES", symbol, b, start)
    check("A4", desde == start, "the coverage, the oldest")


# A5: the partitions and the pruning -----------------------------------------------------------


def old_partitions(admin: psycopg.Connection, day: date) -> None:
    """The four partitions of an old day, owned by kbot_owner as feed_prepare_partitions would
    have made them."""
    admin.execute("SET ROLE kbot_owner")
    try:
        for table in VOLUME:
            name = f"{table}_p{day:%Y%m%d}"
            if admin.execute("SELECT to_regclass(%s)", (f"market.{name}",)).fetchone()[0]:
                continue
            start = datetime(day.year, day.month, day.day, tzinfo=UTC)
            admin.execute(
                f"CREATE TABLE market.{name} PARTITION OF market.{table}"
                f" FOR VALUES FROM ('{start.isoformat()}') TO"
                f" ('{(start + timedelta(days=1)).isoformat()}')"
            )
    finally:
        admin.execute("RESET ROLE")


def drop_day(conn: psycopg.Connection, day: date) -> int:
    row = conn.execute("SELECT market.feed_drop_day(%s)", (day,)).fetchone()
    assert row is not None
    return int(row[0])


def test_the_partitions_of_the_feed_are_prepared_once(connect: Connect) -> None:
    with connect("kbot_archive") as conn:
        again = conn.execute("SELECT market.feed_prepare_partitions()").fetchone()
        check("A5", again is not None and again[0] == 0, "prepared again, nothing new")
        names = conn.execute(
            "SELECT count(*) FROM pg_catalog.pg_inherits i"
            " JOIN pg_catalog.pg_class p ON p.oid = i.inhparent"
            " WHERE p.relname = ANY(%s)"
            " AND p.relnamespace = 'market'::regnamespace",
            (list(VOLUME),),
        ).fetchone()
        check("A5", names is not None and names[0] >= 16 * 4, "sixteen days of four tables")


def test_a_day_of_the_last_14_is_never_dropped(connect: Connect) -> None:
    today = datetime.now(UTC).date()
    with connect("kbot_archive") as conn:
        for day in (today, today - timedelta(days=14)):
            refused("A5", f"dropping {day}", lambda day=day: drop_day(conn, day), "14 days")


def test_a_table_that_is_not_the_partition_of_a_day_is_never_dropped(
    admin: psycopg.Connection, connect: Connect
) -> None:
    day = datetime.now(UTC).date() - timedelta(days=30)
    name = f"market.feed_marks_p{day:%Y%m%d}"
    admin.execute(f"DROP TABLE IF EXISTS {name}")
    admin.execute("SET ROLE kbot_owner")
    try:
        admin.execute(f"CREATE TABLE {name} (x int)")
    finally:
        admin.execute("RESET ROLE")
    try:
        with connect("kbot_archive") as conn:
            refused("A5", "a table of that name", lambda: drop_day(conn, day), "expected partition")
        found = admin.execute("SELECT to_regclass(%s)", (name,)).fetchone()
        check("A5", found is not None and found[0] is not None, "the table stays")
    finally:
        admin.execute(f"DROP TABLE IF EXISTS {name}")


def test_an_open_hold_keeps_its_days(
    admin: psycopg.Connection, ingest: psycopg.Connection, connect: Connect
) -> None:
    today = datetime.now(UTC).date()
    day = today - timedelta(days=20)
    old_partitions(admin, day)
    old_partitions(admin, day - timedelta(days=1))
    symbol = f"K{uuid.uuid4().hex[:8].upper()}USDTM"
    when = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    b = now_batch(ingest)
    b.books = [book(when, symbol=symbol)]
    write(ingest, b)
    alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", symbol, "abierta", alta, just_before(b, 60_000), None, None)]
    write(ingest, b)
    hold = uuid.uuid4()
    desde = hold_open(admin, hold, alta)
    check("A4", desde == when, "the desde is the old book")
    with connect("kbot_archive") as conn:
        try:
            refused("A5", "a day an open hold keeps", lambda: drop_day(conn, day), "open hold")
            dropped = accepted(
                "A5", "the day before its desde", lambda: drop_day(conn, day - timedelta(days=1))
            )
            check("A5", dropped == 4, "the day before its desde goes, its four partitions")
        finally:
            admin.execute("SELECT market.feed_hold_close(%s)", (hold,))
        dropped = accepted("A5", "its day, the hold closed", lambda: drop_day(conn, day))
        check("A5", dropped == 4, "closed the hold, its day goes")
        check("A5", drop_day(conn, day) == 0, "dropped again, nothing")


# A6: insert-only, and who does what -----------------------------------------------------------


def test_the_feed_is_insert_only(admin: psycopg.Connection, ingest: psycopg.Connection) -> None:
    b = now_batch(ingest)
    b.trades = [trade(just_before(b), 9)]
    batch_id = write(ingest, b)
    for statement in (
        "UPDATE market.feed_trades SET price = '1' WHERE batch_id = %s",
        "DELETE FROM market.feed_trades WHERE batch_id = %s",
        "UPDATE market.feed_batches SET sha256 = sha256 WHERE batch_id = %s",
        "DELETE FROM market.feed_batches WHERE batch_id = %s",
    ):
        refused("A6", statement, lambda s=statement: admin.execute(s, (batch_id,)), "insert-only")
    # CASCADE: a table referenced by a foreign key is refused before its triggers otherwise;
    # the trigger of the table named fires first, and says its name.
    for table in (*VOLUME, *CONTROL):
        refused(
            "A6",
            f"TRUNCATE {table}",
            lambda t=table: admin.execute(f"TRUNCATE market.{t} CASCADE"),
            f"market.{table}: insert-only",  # its own trigger, the first to fire
        )


def test_who_writes_and_executes(connect: Connect) -> None:
    with connect("kbot_ingest") as conn:
        for table in ("feed_interest", "feed_holds"):
            refused(
                "A6",
                f"kbot_ingest inserts into {table}",
                lambda t=table: conn.execute(f"INSERT INTO market.{t} DEFAULT VALUES"),
                "permission denied",
            )
    for role in ("kbot_strategy", "kbot_archive", "kbot_backup", "kbot_retire", "kbot_upload"):
        with connect(role) as conn:
            for table in (*VOLUME, *CONTROL):
                row = conn.execute(
                    "SELECT has_table_privilege(%s, %s, 'INSERT')", (role, f"market.{table}")
                ).fetchone()
                check("A6", row is not None and not row[0], f"{role} inserts into {table}")
    with connect("postgres") as conn:
        for function in OWNED:
            rows = conn.execute(
                "SELECT r.rolname FROM pg_catalog.pg_roles r"
                " WHERE has_function_privilege(r.oid, %s, 'EXECUTE')"
                " AND r.rolname LIKE 'kbot%%' AND r.rolname <> 'kbot_fn_owner'"
                " AND NOT r.rolsuper",
                (function,),
            ).fetchall()
            check("A6", rows == [], f"nobody executes {function} in F5-E3: {rows}")
        for function in ("market.feed_prepare_partitions()", "market.feed_drop_day(date)"):
            rows = conn.execute(
                "SELECT r.rolname FROM pg_catalog.pg_roles r"
                " WHERE has_function_privilege(r.oid, %s, 'EXECUTE')"
                " AND r.rolname LIKE 'kbot%%' AND NOT r.rolsuper ORDER BY 1",
                (function,),
            ).fetchall()
            check(
                "A6",
                [r[0] for r in rows] == ["kbot_archive", "kbot_owner"],
                f"only the archive executes {function}: {rows}",
            )
