"""The feed of the simulator in PostgreSQL (02 §7.3; F5-E3b), in the PostgreSQL of the CI.

The recorder writes as kbot_ingest; the three functions of the interest and the holds run as
the administrator here, because nobody has EXECUTE on them in F5-E3. The batches are one chain
shared by every test: each one appends after the last, with its mark now.
"""

from __future__ import annotations

import hashlib
import random
import threading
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
#   A6 insert-only, and who writes and executes what;
#   A7 the check of a covered minute against its REST candle (F5E3C2-02, 10 to 12).

Connect = Callable[..., psycopg.Connection]
VOLUME = ("feed_trades", "feed_marks", "feed_books", "feed_proofs")
CONTROL = (
    "feed_batches",
    "feed_disconnections",
    "feed_interest",
    "feed_coverage",
    "feed_holds",
    "feed_rest_checks",
)
HOLDS = 240  # random feeds of the hold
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
        # an abierta promises no depth 50 unless the row says it (F5E3C2-01)
        l50 = r[7] if len(r) > 7 else (False if r[2] == "abierta" else None)
        conn.execute(
            "INSERT INTO market.feed_coverage (batch_id, market, symbol, kind, interest_id,"
            " desde, hasta, cause, l50) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (batch_id, *r[:7], l50),
        )


def publish(
    conn: psycopg.Connection,
    batch_id: int,
    b: Batch,
    previous: int | None,
    extra: dict[str, int] | None = None,
) -> None:
    """The row of the batch ``b``: it counts its rows (plus ``extra``, to count wrong)."""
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
    conn.execute(
        "INSERT INTO market.feed_batches (batch_id, previous, hasta, lost_from, lost_to,"
        " trades, marks, books, proofs, disconnections, coverage, sha256)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            batch_id,
            previous,
            b.hasta,
            *(b.lost or (None, None)),
            *counts.values(),
            hashlib.sha256(f"lote {batch_id}".encode()).hexdigest(),
        ),
    )


def write(
    conn: psycopg.Connection,
    b: Batch,
    extra: dict[str, int] | None = None,
    previous: int | str | None = "last",
    batch_id: int | None = None,
) -> int:
    """Writes ``b`` as the next batch (or as ``batch_id``), in one transaction: its rows, then
    its row, which counts them and names the previous one."""
    with conn.transaction():
        last, _ = last_batch(conn)
        batch_id = batch_id or last + 1
        insert_rows(conn, batch_id, b)
        named = (last or None) if previous == "last" else previous
        publish(conn, batch_id, b, named, extra)  # type: ignore[arg-type]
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


def after(moment: datetime) -> None:
    """Waits until the clock passes ``moment``: rows are never received after the database
    records an alta that follows them."""
    while datetime.now(UTC) <= moment:
        time.sleep(0.02)


def batch_after(conn: psycopg.Connection, moment: datetime) -> Batch:
    """A batch whose rows just before its mark were received after ``moment``."""
    while True:
        b = now_batch(conn)
        if just_before(b) > moment:
            return b
        time.sleep(0.05)


def in_thread(run: Callable[[], Any]) -> tuple[threading.Thread, dict[str, Any]]:
    """``run`` in another session's thread; its value or its error, once joined."""
    out: dict[str, Any] = {}

    def target() -> None:
        try:
            out["value"] = run()
        except BaseException as error:  # what the other session ends with
            out["error"] = error

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, out


def waits(observer: psycopg.Connection, conn: psycopg.Connection, thread: threading.Thread) -> bool:
    """Whether the session of ``conn`` waits for a lock (up to 4 s), or has already ended."""
    pid = conn.info.backend_pid
    for _ in range(200):
        if not thread.is_alive():
            return False
        row = observer.execute(
            "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone()
        if row is not None and row[0] == "Lock":
            return True
        time.sleep(0.02)
    return False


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


def _row_of(table: str, b: Batch, late: bool, alta: int, symbol: str) -> Batch:
    at = b.hasta + timedelta(milliseconds=200) if late else just_before(b)
    rows = Batch(hasta=b.hasta)
    if table == "trades":
        rows.trades = [trade(at, 990_000 + int(late), symbol=symbol)]
    elif table == "marks":
        rows.marks = [mark(at, symbol=symbol)]
    elif table == "books":
        rows.books = [book(at, symbol=symbol)]
    elif table == "proofs":
        rows.proofs = [proof(at)]
    elif table == "disconnections":
        rows.disconnections = [("FUTURES", at - timedelta(seconds=1), at, "sin_pong")]
    else:
        start = at if late else None
        kind, cause = ("abierta", None) if late else ("imposible", "sin_datos_validos")
        rows.coverage = [("FUTURES", symbol, kind, alta, start, None, cause)]
    return rows


@pytest.mark.parametrize("late", [False, True], ids=["before", "after_the_mark"])
@pytest.mark.parametrize(
    "table", ["trades", "marks", "books", "proofs", "disconnections", "coverage"]
)
def test_a_row_of_another_transaction_never_enters_a_published_batch(
    connect: Connect, admin: psycopg.Connection, table: str, late: bool
) -> None:
    """F5E3B-01: A writes a row of N and does not commit; B publishes N. B waits for A, and A,
    without the row of its batch, never commits: N is published whole, and never changes."""
    symbol = f"W{uuid.uuid4().hex[:8].upper()}USDTM"
    alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol)
    with connect("kbot_ingest", autocommit=False) as a, connect("kbot_ingest") as b_conn:
        b = now_batch(b_conn)
        n = last_batch(a)[0] + 1
        insert_rows(a, n, _row_of(table, b, late, alta, symbol))
        thread, out = in_thread(lambda: write(b_conn, Batch(hasta=b.hasta)))
        waited = waits(admin, b_conn, thread)
        try:
            a.commit()
            committed = True
        except psycopg.errors.ForeignKeyViolation:
            committed = False
        thread.join(10)
        check("A1", waited, "the publication of N did not wait for the rows of another session")
        check("A1", not committed, "rows of a batch without its row committed")
        check("A1", out.get("value") == n, f"the publication of N: {out}")
        check("A1", count(admin, f"feed_{table}", n) == 0, "the published batch changed")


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


def test_an_abierta_says_the_depth_50_it_promises_and_counts_before_a_moment(
    admin: psycopg.Connection, ingest: psycopg.Connection
) -> None:
    """F5E3C2-01: an abierta says whether it promises depth 50, and only an abierta says it;
    the promises open at a moment are those of batches before it, closed by none before it."""
    from kbot.ingest import alimento_db

    key = ("FUTURES", "XBTUSDTM")
    owner = f"senal-{uuid.uuid4()}"
    promised, plain = interest(admin, owner, True), interest(admin, f"senal-{uuid.uuid4()}", True)
    b = now_batch(ingest)
    b.coverage = [(*key, "abierta", promised, just_before(b), None, None, None)]
    refused("A3", "an abierta that does not say its depth", lambda: write(ingest, b))
    b = now_batch(ingest)
    b.coverage = [
        (*key, "abierta", promised, just_before(b), None, None, True),
        (*key, "abierta", plain, just_before(b), None, None, False),
    ]
    accepted("A3", "two abiertas, one promising depth 50", lambda: write(ingest, b))
    opened = b.hasta
    with ingest.transaction():
        start = alimento_db.leer_inicio(ingest)
        at_mark = alimento_db.prometidas(ingest, opened)
        after_it = alimento_db.prometidas(ingest, opened + timedelta(microseconds=1))
    check("A3", promised in start.prometen and plain not in start.prometen, f"{start.prometen}")
    check("A3", key not in at_mark, "a promise of the batch at that very moment counts")
    check("A3", key in after_it, "the promise of a batch before the moment")
    interest(admin, owner, False)
    b = now_batch(ingest)
    b.coverage = [(*key, "cerrada", promised, None, b.hasta, None, True)]
    refused("A3", "a cerrada that says a depth", lambda: write(ingest, b))
    b = now_batch(ingest)
    b.coverage = [(*key, "cerrada", promised, None, b.hasta, None)]
    accepted("A3", "the close of the promise", lambda: write(ingest, b))
    with ingest.transaction():
        at_close = alimento_db.prometidas(ingest, b.hasta)
        closed = alimento_db.prometidas(ingest, b.hasta + timedelta(microseconds=1))
        start = alimento_db.leer_inicio(ingest)
    check("A3", key in at_close, "a close of the batch at that very moment counts")
    check("A3", key not in closed, "a promise closed before the moment")
    check("A3", promised not in start.prometen, "the promise of a closed alta at the start")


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


def _answers(alta: int, symbol: str, first: str) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    opened = ("FUTURES", symbol, "abierta", alta, datetime.now(UTC) - timedelta(seconds=30), None,
              None)  # fmt: skip
    impossible = ("FUTURES", symbol, "imposible", alta, None, None, "sin_datos_validos")
    return (opened, impossible) if first == "abierta" else (impossible, opened)


@pytest.mark.parametrize("first", ["abierta", "imposible"])
def test_two_answers_at_once_leave_one(
    connect: Connect, admin: psycopg.Connection, first: str
) -> None:
    """F5E3B-04: A writes an answer in N and does not commit; B writes the other one in N + 1,
    after N. B waits for A and is refused whole: one answer, and no batch N + 1."""
    symbol = f"R{uuid.uuid4().hex[:8].upper()}USDTM"
    alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol)
    one, two = _answers(alta, symbol, first)
    with connect("kbot_ingest", autocommit=False) as a, connect("kbot_ingest") as b_conn:
        b = now_batch(b_conn)
        n = last_batch(a)[0] + 1
        mine = Batch(hasta=b.hasta, coverage=[one])
        insert_rows(a, n, mine)
        other = Batch(hasta=b.hasta, coverage=[two])
        thread, out = in_thread(lambda: write(b_conn, other, previous=n, batch_id=n + 1))
        waited = waits(admin, b_conn, thread)
        publish(a, n, mine, n - 1 or None)
        a.commit()
        thread.join(10)
    error = out.get("error")
    check("A3", waited, "the second answer did not wait for the first one")
    primary = getattr(getattr(error, "diag", None), "message_primary", "") or ""
    check("A3", "its answer" in primary, f"the second answer: {out}")
    answers = admin.execute(
        "SELECT count(*) FROM market.feed_coverage WHERE interest_id = %s", (alta,)
    ).fetchone()
    check("A3", answers is not None and answers[0] == 1, "two answers to one alta")
    check("A3", last_batch(admin)[0] == n, "a batch of the refused answer")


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
    after(b.hasta)  # every row of b before the cut of the alta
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


def test_a_hold_takes_its_dependencies_at_the_cut_of_its_alta(
    admin: psycopg.Connection, ingest: psycopg.Connection
) -> None:
    """F5E3B-03: what arrives after the alta never replaces what it found, however late the
    hold is opened or retried: a book of the day before at midnight, a proof and a mark."""
    today = datetime.now(UTC).date()
    midnight = datetime(today.year, today.month, today.day, tzinfo=UTC)
    cases = [
        ("FUTURES", f"B{uuid.uuid4().hex[:8].upper()}USDTM", "book"),
        ("SPOT", f"P{uuid.uuid4().hex[:8].upper()}-USDT", "proof"),
        ("FUTURES", f"K{uuid.uuid4().hex[:8].upper()}USDTM", "mark"),
    ]
    for market, symbol, what in cases:
        b = now_batch(ingest)
        if what == "book":
            old = midnight - timedelta(seconds=1)  # the day before, out of any ring
            b.books = [book(old, symbol=symbol, market=market)]
        elif what == "proof":
            old = just_before(b, 900)  # a second after any proof: now_batch keeps one between
            b.proofs = [proof(old, market="SPOT")]
        else:
            old = just_before(b, 20_000)
            b.marks = [mark(old, symbol=symbol)]
            b.proofs = [proof(just_before(b))]
        write(ingest, b)
        after(b.hasta)
        alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol, market)
        row = admin.execute(
            "SELECT recorded_at FROM market.feed_interest WHERE interest_id = %s", (alta,)
        ).fetchone()
        assert row is not None
        later = batch_after(ingest, row[0])
        if what == "book":
            later.books = [book(just_before(later), symbol=symbol, market=market)]
        elif what == "proof":
            later.proofs = [proof(just_before(later), market="SPOT")]
        else:
            later.marks = [mark(just_before(later), symbol=symbol)]
            later.proofs = [proof(just_before(later))]
        write(ingest, later)
        answer = now_batch(ingest)
        start = just_before(answer, 100)
        answer.coverage = [(market, symbol, "abierta", alta, start, None, None)]
        write(ingest, answer)
        hold = uuid.uuid4()
        try:
            desde = hold_open(admin, hold, alta)
            check("A4", desde == old, f"the {what} found at the alta, replaced: {desde}")
            check("A4", hold_open(admin, hold, alta) == old, f"the {what}, retried")
        finally:
            admin.execute("SELECT market.feed_hold_close(%s)", (hold,))


def test_a_hold_reads_the_same_as_over_the_whole_retention(
    admin: psycopg.Connection, feed_partitions: None
) -> None:
    """F5-E5b: the last book of each depth and the last proof are looked for by their second,
    from the cut backwards, and not over the 14 days: in any feed, across a midnight and with
    several rows of a second, the hold is the one that the whole retention gives."""
    today = datetime.now(UTC).date()
    midnight = datetime(today.year, today.month, today.day, tzinfo=UTC) + timedelta(days=5)
    decided = {"book 5": 0, "book 50": 0, "proof": 0, "mark": 0, "coverage": 0}
    for case in range(HOLDS):
        rng = random.Random(case)
        market = rng.choice(("FUTURES", "SPOT"))
        symbol = f"R{case}-{market}"

        def moment(rng: random.Random = rng) -> datetime:
            return midnight + timedelta(
                seconds=rng.randint(-4, 4), microseconds=rng.choice((0, 1, 250_000, 999_999))
            )

        rows: list[tuple[str, datetime]] = []
        books = [
            (depth, moment(), orden)
            for depth in (5, 50)
            if rng.random() < 0.85
            for orden in range(rng.randint(1, 5))
        ]
        marks = [moment() for _ in range(rng.randint(0, 4))] if market == "FUTURES" else []
        proofs = {second(at): at for at in (moment() for _ in range(rng.randint(1, 5)))}
        rows += [(f"book {depth}", at) for depth, at, _ in books]
        rows += [("mark", at) for at in marks] + [("proof", at) for at in proofs.values()]
        edge = rng.choice(rows)[1]
        cut = rng.choice((edge, edge - timedelta(microseconds=1), moment()))
        starts = cut + timedelta(seconds=rng.choice((-3, 0, 5, 5, 5)))
        alta, hold = 10**12 + case, uuid.uuid4()
        with admin.transaction(force_rollback=True):
            admin.execute("SET LOCAL session_replication_role = replica")  # no batch, no triggers
            for depth, at, orden in books:
                admin.execute(
                    "INSERT INTO market.feed_books (segundo, recibido, batch_id, market, symbol,"
                    " depth, valid, reason, orden)"
                    " VALUES (%s, %s, 0, %s, %s, %s, false, 'prueba', %s)",
                    (second(at), at, market, symbol, depth, orden),
                )
            for orden, at in enumerate(marks):
                admin.execute(
                    "INSERT INTO market.feed_marks (recibido, batch_id, symbol, kucoin_time,"
                    " value, orden) VALUES (%s, 0, %s, %s, '1', %s)",
                    (at, symbol, str(int(at.timestamp())), orden),
                )
            for at in proofs.values():
                admin.execute(
                    "INSERT INTO market.feed_proofs (segundo, recibido, batch_id, market)"
                    " VALUES (%s, %s, 0, %s)",
                    (second(at), at, market),
                )
            admin.execute(
                "INSERT INTO market.feed_interest (interest_id, market, symbol, reason, owner,"
                " kind, recorded_at) VALUES (%s, %s, %s, 'senal', 'prueba', 'alta', %s)",
                (alta, market, symbol, cut),
            )
            admin.execute(
                "INSERT INTO market.feed_coverage (batch_id, market, symbol, kind, interest_id,"
                " desde, l50) VALUES (0, %s, %s, 'abierta', %s, %s, false)",
                (market, symbol, alta, starts),
            )
            whole = admin.execute(
                "SELECT (SELECT max(b.recibido) FROM market.feed_books b WHERE b.market = %(m)s"
                "   AND b.symbol = %(s)s AND b.depth = 5 AND b.recibido <= %(cut)s),"
                " (SELECT max(b.recibido) FROM market.feed_books b WHERE b.market = %(m)s"
                "   AND b.symbol = %(s)s AND b.depth = 50 AND b.recibido <= %(cut)s),"
                " (SELECT max(p.recibido) FROM market.feed_proofs p WHERE p.market = %(m)s"
                "   AND p.recibido <= %(cut)s),"
                " (SELECT max(k.recibido) FROM market.feed_marks k WHERE k.symbol = %(s)s"
                "   AND k.recibido <= %(cut)s)",
                {"m": market, "s": symbol, "cut": cut},
            ).fetchone()
            assert whole is not None
            what = f"the hold of {case}"
            found = accepted("A4", what, lambda h=hold, a=alta: hold_open(admin, h, a))
        needs = dict(zip(("book 5", "book 50", "proof", "mark"), whole, strict=True))
        needs["coverage"] = starts
        oldest = min(at for at in needs.values() if at is not None)
        check("A4", found == oldest, f"{what}: {found}, and the feed gives {needs}")
        for name, at in needs.items():
            decided[name] += at == oldest
    check("A4", min(decided.values()) >= 10, f"every dependency decides some hold: {decided}")


def test_two_closes_at_once_leave_one(
    connect: Connect, admin: psycopg.Connection, ingest: psycopg.Connection
) -> None:
    """F5E3B-05: two sessions close the same hold at once: both end well, with one close."""
    symbol = f"Z{uuid.uuid4().hex[:8].upper()}USDTM"
    b = now_batch(ingest)
    b.books = [book(just_before(b), symbol=symbol)]
    write(ingest, b)
    after(b.hasta)
    alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol)
    answer = now_batch(ingest)
    answer.coverage = [("FUTURES", symbol, "abierta", alta, just_before(answer), None, None)]
    write(ingest, answer)
    hold = uuid.uuid4()
    hold_open(admin, hold, alta)
    with connect("postgres", autocommit=False) as one, connect("postgres") as two:
        one.execute("SELECT market.feed_hold_close(%s)", (hold,))
        thread, out = in_thread(
            lambda: two.execute("SELECT market.feed_hold_close(%s)", (hold,)).fetchone()
        )
        waits(admin, two, thread)
        one.commit()
        thread.join(10)
    check("A4", "error" not in out, f"the second close at once: {out.get('error')}")
    rows = admin.execute(
        "SELECT count(*) FROM market.feed_holds WHERE hold_id = %s AND kind = 'cerrada'", (hold,)
    ).fetchone()
    check("A4", rows is not None and rows[0] == 1, "two closes")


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
    after(b.hasta)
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
    row = conn.execute("SELECT market.feed_prune_day(%s)", (day,)).fetchone()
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


def test_the_last_of_a_contract_is_read_by_its_index(admin: psycopg.Connection) -> None:
    """The snapshot of the risk reads the last trade and the last mark at every evaluation
    (§7.5.9): each day has the index of 0009 that takes it straight to them."""
    for table, columns in (
        ("feed_trades", "(market, symbol, recibido)"),
        ("feed_marks", "(symbol, recibido)"),
    ):
        days = admin.execute(
            "SELECT i.inhrelid::regclass::text, coalesce(string_agg(pg_get_indexdef(x.indexrelid),"
            " ' '), '') FROM pg_catalog.pg_inherits i LEFT JOIN pg_catalog.pg_index x"
            " ON x.indrelid = i.inhrelid AND x.indisvalid"
            " WHERE i.inhparent = ('market.' || %s)::regclass GROUP BY 1",
            (table,),
        ).fetchall()
        check("A5", bool(days), f"{table} has no days")
        for day, found in days:
            check("A5", columns in found, f"{day} has no index of {columns}")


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


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
def test_a_snapshot_older_than_a_hold_never_drops_its_day(
    admin: psycopg.Connection, ingest: psycopg.Connection, connect: Connect, level: str
) -> None:
    """F5E3B-02: the pruning fixes its snapshot, then a hold of its day is opened: in
    REPEATABLE READ or SERIALIZABLE it is refused; in READ COMMITTED it sees the hold."""
    day = datetime.now(UTC).date() - timedelta(days=23 if level == "SERIALIZABLE" else 22)
    old_partitions(admin, day)
    symbol = f"Q{uuid.uuid4().hex[:8].upper()}USDTM"
    when = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    b = now_batch(ingest)
    b.books = [book(when, symbol=symbol)]
    write(ingest, b)
    after(b.hasta)
    alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", symbol, "abierta", alta, just_before(b, 60_000), None, None)]
    write(ingest, b)
    holds: list[uuid.UUID] = []
    try:
        for isolation, because in (
            (level, "feed_prune_day runs only"),
            ("READ COMMITTED", "open hold"),
        ):
            with connect("kbot_archive", autocommit=False) as conn:
                conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
                conn.execute("SELECT 1").fetchone()  # its snapshot, in RR and SERIALIZABLE
                holds.append(uuid.uuid4())
                hold_open(admin, holds[-1], alta)  # after the snapshot of the pruning
                refused("A5", f"a held day, in {isolation}", lambda: drop_day(conn, day), because)
                conn.rollback()
    finally:
        for hold in holds:
            admin.execute("SELECT market.feed_hold_close(%s)", (hold,))
    with connect("kbot_archive") as conn:
        accepted("A5", "its day, the hold closed", lambda: drop_day(conn, day))


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
def test_the_feed_is_written_only_in_read_committed(
    admin: psycopg.Connection, connect: Connect, level: str
) -> None:
    """F5E3B-02: every check that reads after its lock refuses an older snapshot."""
    symbol = f"I{uuid.uuid4().hex[:8].upper()}USDTM"

    def in_level(conn: psycopg.Connection, sql: str, args: tuple[Any, ...]) -> None:
        with conn.transaction():
            conn.execute(f"SET TRANSACTION ISOLATION LEVEL {level}")
            conn.execute(sql, args)

    refused(
        "A3",
        f"an alta in {level}",
        lambda: in_level(
            admin,
            "SELECT market.feed_interest_set('FUTURES', %s, 'senal', %s, true)",
            (symbol, f"senal-{uuid.uuid4()}"),
        ),
        "READ COMMITTED",
    )
    refused(
        "A4",
        f"a hold in {level}",
        lambda: in_level(admin, "SELECT market.feed_hold_open(%s, 1)", (uuid.uuid4(),)),
        "READ COMMITTED",
    )
    refused(
        "A4",
        f"a close in {level}",
        lambda: in_level(admin, "SELECT market.feed_hold_close(%s)", (uuid.uuid4(),)),
        "READ COMMITTED",
    )
    with connect("kbot_ingest") as ingest:
        b = now_batch(ingest)
        b.proofs = [proof(just_before(b))]

        def batch() -> None:
            with ingest.transaction():
                ingest.execute(f"SET TRANSACTION ISOLATION LEVEL {level}")
                insert_rows(ingest, last_batch(ingest)[0] + 1, b)

        refused("A1", f"a row of a batch in {level}", batch, "READ COMMITTED")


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
        for function in ("market.feed_prepare_partitions()", "market.feed_prune_day(date)"):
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


# A7: the check against the REST candle --------------------------------------------------------


def fresh_symbol() -> str:
    return "C" + uuid.uuid4().hex[:10].upper()


def ns_of(moment: datetime) -> str:
    delta = moment - datetime(1970, 1, 1, tzinfo=UTC)
    return str((delta.days * 86_400 + delta.seconds) * 10**9 + delta.microseconds * 1_000)


def feed_trade(recibido: datetime, symbol: str, m: datetime, sequence: int, price: str):
    """A trade of ``symbol`` with its ``M`` at ``m``, received at ``recibido``, of size 1."""
    return (recibido, "FUTURES", symbol, ns_of(m), str(sequence), price, "1", "buy")


def rest_candle(conn: psycopg.Connection, symbol: str, minute: datetime, volume: str = "8") -> None:
    """The REST candle of last of ``minute``: 100, 101, 99, 100.5 and ``volume``, recorded
    after the last mark, so the first batch marked after it is one still to be written. A UTA
    candle counts each trade twice: 8 for four of size 1."""
    _, last = last_batch(conn)
    if last is not None:
        after(last)
    with conn.transaction():
        conn.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES ('FUTURES', %s, 'trade', %s, 'S1', 60, 0, 0, 0)",
            (symbol, minute),
        )
        conn.execute(
            "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low,"
            " close, volume, turnover, ws_volume, ws_turnover, state, evidence, flow_channel,"
            " flow_state) VALUES ('last', 'FUTURES', %s, %s, 100, 101, 99, 100.5, %s, 400, %s,"
            " 400, 'cerrada_cruzada', 'vela_cruzada_consistente', 'trade', 'S1')",
            (symbol, minute, volume, volume),
        )


def covered(admin: psycopg.Connection, ingest: psycopg.Connection, symbol: str, desde: datetime,
            trades: list[tuple[Any, ...]] | None = None) -> int:  # fmt: skip
    """An alta of ``symbol`` and its abierta from ``desde``, with ``trades`` (its ring) in
    the same batch: the batch_id."""
    alta = interest(admin, f"senal-{uuid.uuid4()}", True, symbol=symbol)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", symbol, "abierta", alta, desde, None, None)]
    b.trades = [(just_before(b), *row[1:]) for row in trades or []]
    return write(ingest, b)


def minute_trades(b: Batch, symbol: str, m: datetime, first: int = 1) -> list[tuple[Any, ...]]:
    """Four trades of ``m`` as its REST candle says: 100, 101, 99 and 100.5, of size 1."""
    t = just_before(b)
    return [
        feed_trade(t, symbol, m + timedelta(seconds=s), first + n, price)
        for n, (s, price) in enumerate(((1, "100"), (20, "101"), (30, "99"), (59.9, "100.5")))
    ]


def candidate(ingest: psycopg.Connection, symbol: str, m: datetime) -> Any:
    from kbot.ingest import alimento_db

    found = [v for v in alimento_db.por_contrastar(ingest, m, frozenset(), 1000)
             if v.symbol == symbol]  # fmt: skip
    check("A7", len(found) <= 1, f"one candle a minute: {found}")
    return found[0] if found else None


def test_a7_a_covered_minute_is_checked_once_with_the_rows_up_to_its_cut(
    admin: psycopg.Connection, ingest: psycopg.Connection, free_day: Callable[[], datetime]
) -> None:
    from kbot.ingest import alimento_db

    symbol, m = fresh_symbol(), free_day() + timedelta(minutes=10)
    cover = covered(admin, ingest, symbol, m - timedelta(seconds=10))
    b = now_batch(ingest)
    b.trades = minute_trades(b, symbol, m)
    write(ingest, b)
    check("A7", candidate(ingest, symbol, m) is None, "a minute without its REST candle")
    rest_candle(ingest, symbol, m)
    check("A7", candidate(ingest, symbol, m) is None, "no batch marked after the candle yet")
    cut = write(ingest, now_batch(ingest))
    late = now_batch(ingest)  # a trade of the minute in a batch after the cut
    late.trades = [feed_trade(just_before(late), symbol, m + timedelta(seconds=10), 9, "200")]
    write(ingest, late)
    vela = candidate(ingest, symbol, m)
    check("A7", vela is not None, "the covered minute with its candle is a candidate")
    hecha = alimento_db.leer_comprobacion(ingest, vela)
    check("A7", hecha is not None and hecha.resultado is not None, f"its check: {hecha}")
    assert hecha is not None and hecha.resultado is not None
    corte = hecha.corte
    check("A7", (corte.corte_vela, corte.corte_cobertura) == (cut, cover), f"the cut: {corte}")
    check("A7", hecha.resultado.motivos == () and hecha.resultado.operaciones == 4,
          f"the rows up to the cut, compatible: {hecha.resultado}")  # fmt: skip
    again = now_batch(ingest)  # a commit between two readings changes nothing
    again.trades = [feed_trade(just_before(again), symbol, m + timedelta(seconds=11), 10, "300")]
    write(ingest, again)
    check("A7", alimento_db.leer_comprobacion(ingest, vela) == hecha, "the same check again")
    check("A7", alimento_db.escribir_comprobacion(ingest, hecha) == "escrita", "written")
    check("A7", alimento_db.escribir_comprobacion(ingest, hecha) == "igual", "a restart")
    check("A7", candidate(ingest, symbol, m) is None, "a minute checked is not a candidate")
    row = ingest.execute(
        "SELECT resultado, motivos, trades, feed_volume, corte_sha256 FROM market.feed_rest_checks"
        " WHERE market = 'FUTURES' AND symbol = %s AND minute = %s",
        (symbol, m),
    ).fetchone()
    check("A7", row is not None and row[:4] == ("compatible", "", 4, 4), f"its row: {row}")
    refused("A7", "a change of a check", lambda: admin.execute(
        "UPDATE market.feed_rest_checks SET motivos = 'volumen' WHERE symbol = %s", (symbol,)
    ), "insert-only")  # fmt: skip


def test_a7_the_base_refuses_a_check_of_another_candle_or_cut(
    admin: psycopg.Connection, ingest: psycopg.Connection, free_day: Callable[[], datetime]
) -> None:
    from dataclasses import replace

    from kbot.ingest import alimento_db

    symbol, m = fresh_symbol(), free_day() + timedelta(minutes=20)
    covered(admin, ingest, symbol, m - timedelta(seconds=10))
    b = now_batch(ingest)
    b.trades = minute_trades(b, symbol, m)
    write(ingest, b)
    rest_candle(ingest, symbol, m, volume="10")  # one trade short: it discrepa
    write(ingest, now_batch(ingest))
    hecha = alimento_db.leer_comprobacion(ingest, candidate(ingest, symbol, m))
    assert hecha is not None and hecha.resultado is not None
    check("A7", hecha.resultado.motivos == ("volumen",), f"{hecha.resultado}")
    wrong = {
        "another open": replace(hecha, vela=replace(hecha.vela, open=hecha.vela.open + 1)),
        "another volume": replace(hecha, vela=replace(hecha.vela, volume=hecha.vela.volume - 1)),
        "another recorded_at": replace(hecha, vela=replace(
            hecha.vela, recorded_at=hecha.vela.recorded_at + timedelta(microseconds=1))),
        "another minute": replace(hecha, vela=replace(
            hecha.vela, minute=hecha.vela.minute + timedelta(minutes=1))),
    }  # fmt: skip
    for what, bad in wrong.items():
        refused("A7", what, lambda b=bad: alimento_db.escribir_comprobacion(ingest, b),
                "is not of its REST candle")  # fmt: skip
    cut = hecha.corte
    wrong = {
        "a later candle anchor": replace(cut, corte_vela=cut.corte_vela + 1),
        "an earlier candle anchor": replace(cut, corte_vela=cut.corte_vela - 1),
        "another coverage anchor": replace(cut, corte_cobertura=cut.corte_cobertura + 1),
        "another hash": replace(cut, sha256="0" * 64),
    }
    for what, bad in wrong.items():
        refused("A7", what, lambda c=bad: alimento_db.escribir_comprobacion(
            ingest, replace(hecha, corte=c)), "is not that of the base")  # fmt: skip
    check("A7", alimento_db.escribir_comprobacion(ingest, hecha) == "escrita", "the right one")
    other = replace(hecha, resultado=replace(hecha.resultado, motivos=()))
    check("A7", alimento_db.escribir_comprobacion(ingest, other) == "distinta", "another row")


def test_a7_a_ring_after_the_candle_brings_the_cut_to_its_batch(
    admin: psycopg.Connection, ingest: psycopg.Connection, free_day: Callable[[], datetime]
) -> None:
    from kbot.ingest import alimento_db

    symbol, m = fresh_symbol(), free_day() + timedelta(minutes=30)
    rest_candle(ingest, symbol, m)
    first = write(ingest, now_batch(ingest))  # marked after the candle, before the alta
    check("A7", candidate(ingest, symbol, m) is None, "not covered yet")
    b = now_batch(ingest)
    cover = covered(admin, ingest, symbol, m - timedelta(seconds=5), minute_trades(b, symbol, m))
    hecha = alimento_db.leer_comprobacion(ingest, candidate(ingest, symbol, m))
    assert hecha is not None and hecha.resultado is not None
    check("A7", (hecha.corte.corte_vela, hecha.corte.lote) == (first, cover),
          f"the cut reaches the batch of the ring: {hecha.corte}")  # fmt: skip
    check("A7", hecha.resultado.resultado == "compatible", f"its ring counts: {hecha.resultado}")
    check("A7", alimento_db.escribir_comprobacion(ingest, hecha) == "escrita", "written")


def test_a7_the_base_reads_the_trades_before_the_window_and_every_version_of_a_sequence(
    ingest: psycopg.Connection,
) -> None:
    """F5E3C2-14 and 15: a trade whose M is more than VENTANA after its reading is adelantada,
    and the check reads it although it was received before its minute's window; and it reads
    every version of the minute's sequences, also of another minute and from a later batch."""
    from kbot.ingest import alimento_db

    symbol = fresh_symbol()
    b = now_batch(ingest)
    t = just_before(b)
    edge = int(ns_of(t + timedelta(minutes=5)))
    f = second(t).replace(second=0) + timedelta(minutes=10)  # its window starts after t
    b.trades = [
        (t, "FUTURES", symbol, str(edge), "1", "100", "1", "buy"),  # exactly 5 min: not
        (t, "FUTURES", symbol, str(edge + 1), "2", "100", "1", "buy"),  # a nanosecond more
        feed_trade(t, symbol, f + timedelta(seconds=10), 3, "99"),
        feed_trade(t, symbol, f + timedelta(seconds=20), 4, "100"),
    ]
    first = write(ingest, b)
    flags = dict(
        ingest.execute(
            "SELECT sequence, adelantada FROM market.feed_trades WHERE symbol = %s", (symbol,)
        ).fetchall()
    )
    check("A7", flags == {"1": False, "2": True, "3": True, "4": True}, f"adelantada: {flags}")
    late = now_batch(ingest)  # another version of 4, of another minute, received later
    late.trades = [feed_trade(just_before(late), symbol, f - timedelta(hours=1), 4, "100")]
    cut = write(ingest, late)

    def read(upto: int) -> list[tuple[str, str]]:
        found = alimento_db.operaciones_del_minuto(ingest, "FUTURES", symbol, f, upto)
        return sorted((o.sequence, o.kucoin_time) for _, o in found)

    both = read(cut)
    versions = [s for s, _ in both if s == "4"]
    check("A7", {"3", "4"} <= {s for s, _ in both}, f"before the window: {both}")
    check("A7", len(versions) == 2, f"every version of a sequence of the minute: {both}")
    check("A7", read(cut) == both, "the same rows again")
    check("A7", [s for s, _ in read(first) if s == "4"] == ["4"], "not after the cut")


def test_a7_a_disconnection_or_a_close_inside_the_minute_leaves_it_out(
    admin: psycopg.Connection, ingest: psycopg.Connection, free_day: Callable[[], datetime]
) -> None:
    from kbot.ingest import alimento_db

    day = free_day()
    gap, closed = fresh_symbol(), fresh_symbol()
    m = day + timedelta(minutes=40)
    covered(admin, ingest, gap, m - timedelta(seconds=10))
    b = now_batch(ingest)
    # a start of its own: the day may be that of an earlier run, and the key is the start
    own = timedelta(seconds=61, microseconds=uuid.uuid4().int % 999_999)
    b.disconnections = [("FUTURES", m + own, m + timedelta(seconds=90), "desconexion")]
    write(ingest, b)  # its a - L is in the minute
    rest_candle(ingest, gap, m)
    write(ingest, now_batch(ingest))
    hecha = alimento_db.leer_comprobacion(ingest, candidate(ingest, gap, m))
    check("A7", hecha is not None and hecha.resultado is None, f"left out (S29): {hecha}")
    skip = frozenset({("FUTURES", gap, m)})
    found = [v for v in alimento_db.por_contrastar(ingest, m, skip, 1000) if v.symbol == gap]
    check("A7", found == [], "a minute left out is not read again")
    owner = f"senal-{uuid.uuid4()}"
    alta = interest(admin, owner, True, symbol=closed)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", closed, "abierta", alta, m - timedelta(seconds=10), None, None)]
    write(ingest, b)
    interest(admin, owner, False, symbol=closed)
    b = now_batch(ingest)
    b.coverage = [("FUTURES", closed, "cerrada", alta, None, m + timedelta(seconds=59), None)]
    write(ingest, b)  # closed inside the minute
    rest_candle(ingest, closed, m)
    write(ingest, now_batch(ingest))
    check("A7", candidate(ingest, closed, m) is None, "a minute not covered whole")


def test_a7_the_checks_and_the_promises_go_in_the_hot_copy_and_the_volume_does_not(
    connect: Connect,
) -> None:
    """F5E3C2-01 and 11: the context of the feed after a restore. The answers with the depth
    they promise and the checks are control, in the hot copy; the volume never is."""
    from kbot.backup import local

    with connect("kbot_backup") as conn, conn.transaction():
        tables = local.table_fingerprints(conn, set(), {})
    for table in ("market.feed_coverage", "market.feed_rest_checks", "market.feed_batches"):
        check("A7", tables[table]["modo"] == "incluido", f"{table}: {tables[table]}")
    volume = {k: v["modo"] for k, v in tables.items() if k.startswith("market.feed_trades_p")}
    check("A7", volume != {} and set(volume.values()) == {"fuera"}, f"the volume: {volume}")
