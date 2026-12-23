"""The rules of the settlement that depend on the market (02 §7.5.7 and §7.5.15; F5-E5a, part 3),
in the PostgreSQL of the CI: the book in force, when an execution is released, the funding that
it may not leave behind and the components of events whose order is not known.

Three functions of the base repeat rules that live elsewhere: the book in force, of the
simulator; what competes, of its order of events; and the funding expected of a contract, of the
announcements of KuCoin. Each one is compared here with that code, or with an oracle that reads
the announcements instant by instant. The rest goes through the functions that the broker calls.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.ledger.events import Event, Liquidacion
from kbot.sim.libros import Desconexion, LibroRecibido, libro_admisible
from kbot.sim.lote import Libro, Nivel
from kbot.sim.orden import Suceso, orden_directo
from tests.db.test_alimento import after, batch_after, just_before, last_batch, second, write
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import (
    FUNDING,
    SECOND,
    SETTLE,
    C,
    D,
    Desk,
    Settled,
    changed,
    deny,
    future_metadata,
    future_symbol,
    rows,
    untouched,
)
from tests.db.test_asiento_db import desk as desk
from tests.db.test_intenciones_db import moment
from tests.db.test_resultados import accepted, call, check, refused

pytestmark = pytest.mark.db

# The rule of these tests, as "R7 | what failed", is the settlement of 02 §7.5.13.

MINUTE = timedelta(minutes=1)
TINY = timedelta(microseconds=1)
DELTA = 10_000_000  # the δ, in microseconds: 20 s apart, two events compete in any minute


def minute(t: datetime) -> datetime:
    return t.replace(second=0, microsecond=0)


def tried(desk: Desk, data: dict[str, Any]) -> Any:
    """What the base answers to a good lot, which is not left."""
    with desk.conn.transaction(force_rollback=True):
        return desk.send(SETTLE, data)


@contextmanager
def scratch(conn: psycopg.Connection) -> Iterator[None]:
    """A transaction that is taken back, where the rows need neither triggers nor references."""
    with conn.transaction(force_rollback=True):
        conn.execute("SET LOCAL session_replication_role = replica")
        yield


# the funding expected, against the announcements ------------------------------------------

Said = tuple[datetime, datetime, timedelta | None]  # when it is read, the next T_k and the step
DAY = datetime(2026, 11, 7, tzinfo=UTC)
GRID = timedelta(seconds=30)


def announced(conn: psycopg.Connection, symbol: str, said: list[Said], kind: str) -> None:
    conn.cursor().executemany(
        "INSERT INTO market.funding_rates (market, symbol, kind, funding_time, observed_at, rate,"
        " granularity_ms) VALUES ('FUTURES', %s, %s, %s, %s, 0.0001, %s)",
        [(symbol, kind, t, at, step and step // timedelta(milliseconds=1))
         for at, t, step in said],
    )  # fmt: skip


def instants(conn: psycopg.Connection, symbol: str, since: datetime, until: datetime) -> Any:
    return call(conn, "SELECT trading.funding_instants(%s, %s, %s)", symbol, since, until)


def by_instants(
    said: list[Said], settled: list[Said], since: datetime, until: datetime
) -> list[datetime]:
    """The oracle: instant by instant, whether it is recorded as settled or some announcement
    that holds then names it, in its sequence or, in its first minute, in the one before."""
    said = sorted(said)  # type: ignore[type-var]
    ends = [at + MINUTE for at, _, _ in said[1:]] + [until]
    due = []
    t = since + GRID
    while t <= until:
        if any(t == s for _, s, _ in settled) or any(
            at < t <= end
            and (t - following) % step == timedelta()  # type: ignore[operator]
            and (t >= following or t <= at + MINUTE)
            for (at, following, step), end in zip(said, ends, strict=True)
        ):
            due.append(t)
        t += GRID
    return due


def calendar(conn: psycopg.Connection, case: int) -> bool:
    """One calendar at random: whether the base knows it, and then says what the oracle does."""
    rng = random.Random(case)
    at = DAY + rng.randrange(6) * timedelta(seconds=10)
    said: list[Said] = []
    for _ in range(rng.randint(1, 6)):
        following = DAY + GRID * ((at - DAY) // GRID + rng.randint(0, 12))
        said.append((at, following, GRID * rng.choice((2, 3, 4, 8, 16))))
        at += rng.choice((1, 3, 6, 7, 12, 30)) * timedelta(seconds=10)
    paid = sorted({DAY + GRID * rng.randrange(40) for _ in range(rng.choice((0, 0, 1, 2)))})
    settled: list[Said] = [(t, t, None) for t in paid]
    since = DAY + GRID * rng.randrange(14)
    until = since + GRID * rng.randrange(1, 30)
    text = f"{case}: {said}, settled {paid}, from {since} to {until}"
    with scratch(conn):
        announced(conn, "ORACULO", said, "previsto")
        announced(conn, "OTRO", [(a, t + GRID, s) for a, t, s in said], "previsto")
        announced(conn, "ORACULO", settled, "liquidado")
        if said[0][0] > since:
            refused("R7", text, lambda: instants(conn, "ORACULO", since, until),
                    because="calendario_desconocido")  # fmt: skip
            return False
        got = accepted("R7", text, lambda: instants(conn, "ORACULO", since, until))
    want = by_instants(said, settled, since, until)
    check("R7", got == want, f"{text}: {got}, not {want}")
    return True


def test_the_funding_expected_is_the_one_announced(admin: psycopg.Connection) -> None:
    # F5E5A-09: also what has no rate yet, whatever the announcements that come one after another
    known = sum(calendar(admin, case) for case in range(250))
    check("R7", 100 < known < 250, f"{known} of the 250 calendars are known")


def t(text: str) -> datetime:
    return datetime.fromisoformat(f"2026-11-07T{text}Z")


def said(*lines: tuple[str, str, int]) -> list[Said]:
    return [(t(at), t(following), timedelta(hours=step)) for at, following, step in lines]


# one read a second before T_k names the following one: T_k is due all the same
EARLY = said(("03:49:59", "04:00:00", 4), ("03:59:59", "08:00:00", 4))


@pytest.mark.parametrize(
    ("lines", "since", "until", "want"),
    [
        (EARLY, "03:50:00", "08:00:00", ["04:00:00", "08:00:00"]),
        (EARLY, "03:59:59.5", "08:00:00", ["04:00:00", "08:00:00"]),
        (EARLY, "04:00:00", "07:59:59", []),
        # from each hour to each four, and back
        (
            said(("08:57:38", "09:00:00", 1), ("09:07:39", "12:00:00", 4)),
            "08:58:00",
            "16:30:00",
            ["09:00:00", "12:00:00", "16:00:00"],
        ),
        (
            said(
                ("07:50:00", "08:00:00", 4),
                ("08:00:14", "12:00:00", 4),
                ("08:10:14", "09:00:00", 1),
            ),
            "07:55:00",
            "12:30:00",
            ["08:00:00", "09:00:00", "10:00:00", "11:00:00", "12:00:00"],
        ),
        # one that is taken back: that of 19:00
        (
            said(
                ("16:55:00", "17:00:00", 1),
                ("17:05:00", "18:00:00", 1),
                ("18:04:28", "19:00:00", 1),
                ("18:14:28", "20:00:00", 4),
            ),
            "17:00:00",
            "20:30:00",
            ["18:00:00", "20:00:00"],
        ),
        # nobody has read anything since: its sequence goes on
        (said(("00:10:00", "01:00:00", 1)), "00:10:00", "02:59:59", ["01:00:00", "02:00:00"]),
    ],
)
def test_the_announcements_that_kucoin_has_made(
    admin: psycopg.Connection, lines: list[Said], since: str, until: str, want: list[str]
) -> None:
    with scratch(admin):
        announced(admin, "ORACULO", lines, "previsto")
        got = accepted("R7", "its funding", lambda: instants(admin, "ORACULO", t(since), t(until)))
    check("R7", got == [t(x) for x in want], f"{lines} from {since} to {until}: {got}")


@pytest.mark.parametrize(
    "lines",
    [
        [],
        said(("05:00:01", "08:00:00", 4)),
        # without the time between two, now or later, and with less than a minute
        [(t("04:50:00"), t("08:00:00"), None)],
        [*EARLY, (t("05:10:00"), t("08:00:00"), None)],
        [(t("04:50:00"), t("08:00:00"), timedelta(milliseconds=59_999))],
        # the last one of a contract that KuCoin does not announce any more
        [(t("04:50:00"), t("05:00:00") - timedelta(days=2, seconds=1), timedelta(hours=8))],
        # nor do the ones after it say what there was until them
        [
            (t("04:50:00"), t("05:00:00") - timedelta(days=2, seconds=1), timedelta(hours=8)),
            (t("05:10:00"), t("08:00:00"), timedelta(hours=4)),
        ],
    ],
)
def test_without_announcements_the_funding_is_not_known(
    admin: psycopg.Connection, lines: list[Said]
) -> None:
    since, until = t("05:00:00"), t("09:00:00")
    with scratch(admin):
        announced(admin, "ORACULO", lines, "previsto")
        refused("R7", f"with {lines}", lambda: instants(admin, "ORACULO", since, until),
                because="calendario_desconocido")  # fmt: skip


# what competes, against the order of the simulator ----------------------------------------


def test_what_competes_is_what_the_simulator_does_not_order(admin: psycopg.Connection) -> None:
    rng = random.Random(7)
    pairs = []
    for _ in range(3000):
        delta = timedelta(
            microseconds=rng.choice((0, 1, DELTA, 29_999_999, rng.randrange(30_000_000)))
        )
        edges = [
            k * MINUTE + s * delta + x * TINY
            for k in range(4)
            for s in (-1, 0, 1)
            for x in (-1, 0, 1)
        ]
        one, other = (
            DAY + (rng.choice(edges) if rng.random() < 0.6 else rng.randrange(240_000_000) * TINY)
            for _ in range(2)
        )
        pairs.append((min(one, other), max(one, other), delta))
    got = admin.execute(
        "SELECT trading.compete(u.a, u.b, u.d) FROM unnest(%s::timestamptz[], %s::timestamptz[],"
        " %s::int8[]) WITH ORDINALITY AS u (a, b, d, n) ORDER BY u.n",
        ([a for a, _, _ in pairs], [b for _, b, _ in pairs], [d // TINY for _, _, d in pairs]),
    ).fetchall()
    seen = set()
    for (a, b, delta), (says,) in zip(pairs, got, strict=True):
        want = orden_directo(Suceso("a", a), Suceso("b", b), delta) is None
        seen.add(want)
        check("R7", says is want, f"{a} and {b}, with {delta}: {says}")
    check("R7", seen == {True, False}, "every pair says the same")
    nobody = call(admin, "SELECT trading.compete(%s, %s, NULL)", DAY, DAY)
    check("R7", nobody is None, "without its delta it says something")


# the book in force, against that of the simulator -----------------------------------------


FEEDS = 160
FAR = 10**12  # the batches and the interests of these feeds, which are not those of others


@dataclass(frozen=True)
class Received:
    """A row of feed_books."""

    market: str
    symbol: str
    depth: int
    at: datetime
    orden: int
    valid: bool
    sequence: int

    @property
    def bid(self) -> Decimal:
        return Decimal(self.sequence) / 10


def feed_of(conn: psycopg.Connection, books: list[Received], proofs: list[tuple[str, datetime]],
            falls: list[tuple[str, datetime, datetime]], batches: list[tuple[Any, ...]],
            coverage: list[tuple[Any, ...]]) -> None:  # fmt: skip
    """The feed of a case, with batches of its own far from those of the other tests."""
    cur, first = conn.cursor(), FAR
    cur.executemany(
        "INSERT INTO market.feed_batches (batch_id, previous, hasta, lost_from, lost_to, trades,"
        " marks, books, proofs, disconnections, coverage, sha256)"
        " VALUES (%s, %s, %s, %s, %s, 0, 0, 0, 0, 0, 0, repeat('a', 64))",
        [(first + n, first + n - 1, *b) for n, b in enumerate(batches)],
    )
    cur.executemany(
        "INSERT INTO market.feed_books (segundo, recibido, batch_id, market, symbol, depth, valid,"
        " sequence, published_at, bids, asks, reason, orden)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        [
            (second(b.at), b.at, first, b.market, b.symbol, b.depth, b.valid, b.sequence, b.at,
             *((Jsonb([[str(b.bid), "1"]]), Jsonb([]), None) if b.valid
               else (None, None, "secuencia_retrocede")), b.orden)
            for b in books
        ],
    )  # fmt: skip
    cur.executemany(
        "INSERT INTO market.feed_proofs (segundo, recibido, batch_id, market)"
        " VALUES (%s, %s, %s, %s)",
        [(second(at), at, first, market) for market, at in proofs],
    )
    cur.executemany(
        "INSERT INTO market.feed_disconnections (market, started_at, recibido, batch_id, cause)"
        " VALUES (%s, %s, %s, %s, 'desconexion')",
        [(*fall, first) for fall in falls],
    )
    cur.executemany(
        "INSERT INTO market.feed_coverage (batch_id, market, symbol, kind, interest_id, desde,"
        " hasta, l50) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        [(first, *row) for row in coverage],
    )


def test_the_book_in_force_is_the_admissible_one(
    admin: psycopg.Connection, feed_partitions: None
) -> None:
    # F5E5A-08: in any feed, the only book that is taken is the one of libro_admisible
    admin.execute(
        "CREATE FUNCTION pg_temp.bid(text, text, int8, timestamptz, int8, timestamptz, int8)"
        " RETURNS numeric LANGUAGE plpgsql AS $$ BEGIN"
        "  RETURN trading.book_in_force($1, $2, $3, $4, $5, $6, $7);"
        " EXCEPTION WHEN raise_exception THEN RETURN NULL; END $$"
    )
    start = minute(datetime.now(UTC)) + timedelta(days=3)
    quarter = timedelta(milliseconds=250)
    taken = 0
    for case in range(FEEDS):
        rng = random.Random(case)
        market, symbol = rng.choice((("FUTURES", "ORACULOUSDTM"), ("SPOT", "ORACULO-USDT")))
        pairs = ((market, symbol, 50), (market, symbol, 5), (market, "OTRO", 50),
                 ("SPOT" if market == "FUTURES" else "FUTURES", symbol, 50))  # fmt: skip
        books: list[Received] = []
        for pair in pairs:
            for s in range(4):
                several = rng.choice((0, 1, 1, 1, 2))
                # one good a second at most, as the recorder keeps them
                good = rng.randrange(several) if several and rng.random() < 0.9 else None
                for orden in range(several):
                    at = start + s * SECOND + rng.randrange(4) * quarter
                    books.append(Received(*pair, at, orden, orden == good, len(books) + 1))
        proofs = [(m, start + s * SECOND + rng.randrange(4) * quarter)
                  for m in ("SPOT", "FUTURES") for s in range(5) if rng.random() < 0.8]  # fmt: skip
        falls = {}
        for _ in range(rng.choice((0, 0, 0, 1, 2))):
            fell = start + rng.randrange(20) * quarter
            falls[rng.choice(("SPOT", "FUTURES")), fell] = fell + rng.randrange(8) * quarter
        lost = []
        for _ in range(rng.choice((0, 0, 0, 1))):
            gone = start + rng.randrange(16) * quarter
            lost.append((gone, gone + rng.randint(1, 6) * quarter))
        batches = [(start + rng.choice((3, 5, 6)) * SECOND, None, None)]
        batches += [(second(back) + SECOND, gone, back) for gone, back in lost]
        # its life has an interest; a sale of dust has none, and takes the open ones of its pair
        since = [start + rng.choice((0, 0, 0, 3, 6)) * quarter for _ in range(2)]
        deep = [rng.random() < 0.7 for _ in range(2)]
        coverage = [(market, symbol, "abierta", FAR + n, since[n], None, deep[n]) for n in range(2)]
        if ends := rng.choice((None, None, start + rng.randrange(20) * quarter)):
            coverage.append((market, symbol, "cerrada", FAR + 1, None, ends, None))
        interest = rng.choice((FAR, FAR + 1, None))
        at = start + rng.randrange(3, 20) * quarter
        silence = rng.choice((0, 1, 4, 6, 12)) * quarter

        opened = [
            n for n in range(2)
            if interest == FAR + n
            or (interest is None and since[n] <= at and not (n == 1 and ends and ends <= at))
        ]  # fmt: skip
        depth = 50 if any(deep[n] for n in opened) else 5
        channel = sorted(
            (b for b in books if (b.market, b.symbol, b.depth) == (market, symbol, depth)
             and opened and b.at >= min(since[n] for n in opened)),
            key=lambda b: (b.at, b.orden),
        )  # fmt: skip
        cuts = [Desconexion(fell, seen) for (m, fell), seen in falls.items() if m == market]
        book = libro_admisible(
            [LibroRecibido(Libro(str(b.sequence), (Nivel(b.bid, D(1)),), ()), b.at, b.valid)
             for b in channel],
            [*cuts, *(Desconexion(gone, back) for gone, back in lost)],
            sorted(t for m, t in proofs if m == market),
            at,
            silence,
        )  # fmt: skip
        if at >= max(b[0] for b in batches):
            book = None  # by its instant the feed is not written: a book could be missing
        taken += book is not None
        with scratch(admin):
            feed_of(
                admin, books, proofs, [(m, a, b) for (m, a), b in falls.items()], batches, coverage
            )
            got = admin.execute(
                "SELECT b.n, pg_temp.bid(%s, %s, %s, %s, %s, b.at, b.n)"
                " FROM unnest(%s::timestamptz[], %s::int8[]) AS b (at, n)",
                (
                    market,
                    symbol,
                    interest,
                    at,
                    silence // TINY,
                    [b.at for b in books],
                    [b.sequence for b in books],
                ),
            ).fetchall()
        for sequence, bid in got:
            want = Decimal(sequence) / 10 if book and book.book_id == str(sequence) else None
            check("R7", bid == want, f"{case}: the book {sequence} at {at} gives {bid}, not {want}")
    check("R7", 0.3 < taken / FEEDS < 0.7, f"{taken} of the {FEEDS} feeds have a book in force")


def test_what_is_not_of_a_book_does_not_touch_it(
    admin: psycopg.Connection, feed_partitions: None
) -> None:
    # a coverage that has not begun promises nothing yet, and the other market has its own cuts
    start = minute(datetime.now(UTC)) + timedelta(days=3)
    pair, at = ("FUTURES", "ORACULOUSDTM"), start + 3 * SECOND
    five, fifty = (Received(*pair, depth, start + SECOND, 0, True, depth) for depth in (5, 50))
    begins = {FAR: (start, False), FAR + 1: (at + SECOND, True)}
    coverage = [(*pair, "abierta", n, since, None, deep) for n, (since, deep) in begins.items()]
    with scratch(admin):
        feed_of(
            admin,
            [five, fifty],
            [("FUTURES", start + 2 * SECOND)],
            [("SPOT", start + 2 * SECOND, at)],
            [(at + SECOND, None, None)],
            coverage,
        )

        def bid(book: Received, interest: int | None = None) -> Any:
            given = (*pair, interest, at, 10_000_000, book.at, book.sequence)
            with admin.transaction():
                return call(
                    admin,
                    "SELECT trading.book_in_force(%s, %s, %s, %s, %s, %s, %s)",
                    *given,
                )

        got = accepted("R7", "the book of the coverage that is open", lambda: bid(five))
        check("R7", got == five.bid, f"its bid is {got}")
        refused("R7", "the one of a coverage to come", lambda: bid(fifty), because="libro")
        refused("R7", "a life covered later", lambda: bid(fifty, FAR + 1), because="libro")


def exits(desk: Desk) -> tuple[str, str, str]:
    """A position of Futures, open since five minutes ago, with an order that closes it."""
    symbol = future_symbol()
    position = desk.position(symbol)
    desk.back(position)
    return symbol, position, desk.closing(position, "3")


def test_an_own_execution_uses_the_book_in_force(desk: Desk) -> None:
    # F5E5A-08: the last one of its channel by its instant, chosen first and judged after
    symbol, position, order = exits(desk)

    def lot(book: tuple[datetime, Any], at: datetime, **times: Any) -> dict[str, Any]:
        data = desk.lot(order, f"libro:{book[1]}", "propia", at, desk.sold(position, 3), position,
                        book=book)[0]  # fmt: skip
        return data | {"chronology": data["chronology"] | times}

    def good(what: str, book: tuple[datetime, Any], at: datetime, **times: Any) -> None:
        accepted("R7", what, lambda: tried(desk, lot(book, at, **times)))

    def bad(
        what: str, book: tuple[datetime, Any], at: datetime, why: str = "in force", **times: Any
    ) -> None:
        deny(desk, lot(book, at, **times), what, why)

    first = desk.quote(symbol)
    good("the book of its instant", first, first[0])
    broken = desk.quote(symbol, valid=False)
    bad("a good book with a bad one after it", first, broken[0])
    bad("a bad book", (broken[0], None), broken[0])
    good("the same good book before the bad one", first, broken[0] - TINY)
    last = desk.quote(symbol)
    bad("a good book with another good one after it", first, last[0])
    good("the last one", last, last[0])
    bad("the last one with another reception", (last[0] - TINY, last[1]), last[0])
    shallow = desk.quote(symbol, "99", depth=5)
    bad("a book of a channel that its life does not have", shallow, shallow[0])
    good("the last one of its channel", last, shallow[0])
    # at an instant whose feed is not written, another book could still come
    _, written = last_batch(desk.conn)
    assert written is not None
    bad("a book before the feed is written", last, written, "is not written up to")
    good("a book when the feed is written", last, written - TINY)

    # a disconnection is a cut since it is known; the book that follows it is good
    b = batch_after(desk.conn, desk.now())
    known = just_before(b)
    after(known)
    b.disconnections = [("FUTURES", last[0] + C, known, "desconexion")]
    write(desk.conn, b)
    good("a cut that is not known yet", last, known - TINY)
    bad("a cut known by its instant", last, known, "was cut")
    last = desk.quote(symbol)
    good("the first book after the cut", last, last[0])
    # so is an interval that the recorder lost, known when it was back
    _, written = last_batch(desk.conn)
    assert written is not None
    b = batch_after(desk.conn, desk.now())
    known = just_before(b)
    after(known)
    b.lost = (written, known)
    write(desk.conn, b)
    good("before the recorder is back", last, known - TINY)
    bad("after an interval that it lost", last, known, "was cut")

    # and its market has to give signs of life
    last = desk.quote(symbol)
    then = last[0] + 200 * C
    good("a proof of life within V", last, then, max_silence_us=200_000)
    bad("a proof of life before V", last, then, "no proof of life", max_silence_us=199_999)
    bad("without its V", last, then, "no proof of life", max_silence_us=None)


# when an execution is released ------------------------------------------------------------


def test_nothing_is_released_before_it_can_be(desk: Desk) -> None:
    # F5E5A-12: an operation or a liquidation, when it happens; a candle, when its minute ends
    position = desk.position()
    _, acts = desk.order(f"objetivo:{position}", "objetivo")
    start = minute(desk.now()) - 3 * MINUTE
    desk.back(position, acts - start - timedelta(seconds=10))  # it acts within the minute start

    def stamp(t: datetime) -> str:
        return f"vela:{t:%Y%m%dT%H%M%S%fZ}"

    def liquidation(known: datetime, key: str) -> list[Event]:
        return [Liquidacion(known, f"{position}:liquidacion", position)]

    def lot(what: str, at: datetime, released: datetime) -> dict[str, Any]:
        if what != "mark:1":
            return desk.hit(position, what, economic=at, released=released)[0]
        return desk.lot(
            str(uuid.uuid4()), what, "liquidacion", at, liquidation, position, released=released,
            order={"class": "liquidacion", "position_id": position, "asset": None},
        )[0]  # fmt: skip

    half = start + MINUTE + timedelta(seconds=30)  # what a candle has as its instant
    for what, at, first in (
        ("op:5", half, half),
        ("mark:1", half, half),
        (stamp(start + MINUTE), half, start + 2 * MINUTE),
    ):
        soon = lot(what, at, first - TINY)
        deny(desk, soon, f"{what} released too soon", "before it can be")
        # a later confirmation does not mend it
        known = max(at, first - TINY) + SECOND
        times = {"known_at": moment(known), "confirmation_us": 1_000_000}
        late = soon | {"chronology": soon["chronology"] | times}
        deny(desk, late, f"{what} released too soon, known later", "before it can be")
        for released in (first, first + SECOND):
            good = lot(what, at, released)
            accepted("R7", f"{what} released at {released}", lambda d=good: tried(desk, d))
    # a candle does not execute what was placed within its minute, and names it
    within = lot(stamp(start), start + timedelta(seconds=30), start + MINUTE)
    deny(desk, within, "the candle in which the order starts to act", "before the order acts")
    other = lot(stamp(start), half, start + 2 * MINUTE)
    deny(desk, other, "a candle with the name of another", "disparador")


# the funding that a lot may not leave behind ----------------------------------------------


def aged(desk: Desk) -> tuple[str, str]:
    """A position of Futures of 3, open since five minutes ago."""
    symbol = future_symbol()
    future_metadata(desk, symbol, desk.now() - timedelta(minutes=10))
    position = desk.position(symbol)
    desk.back(position)
    return symbol, position


@pytest.mark.parametrize(
    ("written", "rate", "quantity"),
    [("nothing", "0.0001", 1), ("rate", "0.0001", 3), ("mark", "0.0001", 1), ("both", "0", 3)],
)
def test_a_lot_waits_for_the_funding_due(
    desk: Desk, written: str, rate: str, quantity: int
) -> None:
    # F5E5A-09: its funding is of the contracts of T_k, which a lot changes; and that a row is
    # missing does not say that there is no funding
    symbol, position = aged(desk)
    due = Settled(desk, symbol, rate, at=minute(desk.now()) - 2 * MINUTE)
    rate_at = due.write_rate() if written in ("rate", "both") else None
    mark_at = due.write_mark() if written in ("mark", "both") else None
    order = desk.closing(position, str(quantity))
    book = desk.quote(symbol)

    def lot(**parts: Any) -> dict[str, Any]:
        return desk.exit(order, position, quantity, symbol, book=book, **parts)[0]

    deny(desk, lot(), "a lot with a funding due", "funding_pendiente")
    # minutes apart, their order is known: no branch may turn it
    named = {"delta_us": DELTA, "latest_at": moment(desk.now()), "funding_after": moment(due.at)}
    deny(desk, lot(branch=named), "a lot that goes before what it follows", "funding_pendiente")
    rate_at, mark_at = rate_at or due.write_rate(), mark_at or due.write_mark()
    paid = None if rate == "0" else "0.03012"  # of the 3 contracts of T_k
    data, left = due.request(position, paid, rate_at, mark_at)
    view = accepted("R7", "the funding due", lambda: desk.send(FUNDING, data))
    desk.libro.book = left
    built = desk.exit(order, position, quantity, symbol, book=book)
    booked = desk.settle(built)
    state = (3, "cerrada" if quantity == 3 else "abierta", 3 - quantity)
    check("R7", desk.last(position) == state, f"the state after both: {desk.last(position)}")
    before = rows(desk)
    again = accepted("R7", "the same funding", lambda: desk.send(FUNDING, data))
    check("R7", (again, rows(desk)) == (view, before), "a repeated funding writes")
    again = accepted("R7", "the same lot", lambda: desk.send(SETTLE, built[0]))
    check("R7", (again, rows(desk)) == (booked, before), "a repeated lot writes")


# the components ---------------------------------------------------------------------------


@pytest.mark.parametrize("quantity", [1, 3])
def test_a_lot_goes_before_the_funding_of_its_component(desk: Desk, quantity: int) -> None:
    # nothing says which came first, and the branch chosen puts the execution before T_k
    # (§7.2.6): the funding, after it, is of the contracts that it leaves
    symbol, position = aged(desk)
    order = desk.closing(position, str(quantity), "a")
    book = desk.quote(symbol)
    due = Settled(desk, symbol, at=second(book[0]) - 3 * SECOND)
    rate_at, mark_at = due.write_rate(), due.write_mark()
    latest = max(rate_at, mark_at)
    branch = {"delta_us": DELTA, "latest_at": moment(latest), "funding_after": moment(due.at)}

    def lot(branch: dict[str, Any] | None) -> dict[str, Any]:
        return desk.exit(order, position, quantity, symbol, book=book, branch=branch)[0]

    for what, given, why in (
        ("without its branch", None, "funding_pendiente"),
        ("that does not name it", branch | {"funding_after": None}, "funding_pendiente"),
        ("with another T_k", branch | {"funding_after": moment(due.at - SECOND)}, "funding_pend"),
        ("without its delta", branch | {"delta_us": None}, "rama"),
        ("with a negative delta", branch | {"delta_us": -1}, "rama"),
        ("with a delta of half a minute", branch | {"delta_us": 30_000_000}, "rama"),
        ("known before its own release", branch | {"latest_at": moment(book[0] - TINY)}, "rama"),
    ):
        deny(desk, lot(given), f"a lot {what}", why)
    soon = changed(lot(branch), "chronology.known_at", moment(book[0] + C))
    deny(desk, soon, "a lot known before the rest of its component", "cronologia")
    whole = desk.libro.book
    desk.settle(desk.exit(order, position, quantity, symbol, book=book, branch=branch))

    def fund(paid: str, latest: datetime | None) -> tuple[dict[str, Any], Any]:
        return due.request(position, paid, rate_at, mark_at, latest)

    def refuse(what: str, data: dict[str, Any], why: str) -> None:
        untouched(desk, "R7", what, lambda: desk.send(FUNDING, data), why)

    if quantity == 3:
        # on a closed position it has no effect: nobody books it
        desk.libro.book = whole
        refuse("the funding of what it closed", fund("0.03012", latest)[0], "posicion_cerrada")
        return
    rest = desk.closing(position, "2", "b")
    then = desk.exit(rest, position, 2, symbol)
    deny(desk, then[0], "another lot, with the funding still due", "funding_pendiente")
    refuse("the funding without its branch", fund("0.02008", None)[0], "orden_del_funding")
    refuse("with another branch", fund("0.02008", latest + C)[0], "orden_del_funding")
    refuse("of the contracts of before", fund("0.03012", latest)[0], "importe")
    data, left = fund("0.02008", latest)
    view = accepted("R7", "the funding after the lot", lambda: desk.send(FUNDING, data))
    desk.libro.book = left
    check("R7", desk.last(position) == (3, "abierta", 2), f"{desk.last(position)}")
    before = rows(desk)
    again = accepted("R7", "the same funding", lambda: desk.send(FUNDING, data))
    check("R7", (again, rows(desk)) == (view, before), "a repeated funding writes")
    at = datetime.fromisoformat(then[0]["chronology"]["book_received_at"])
    of_it = (at, then[0]["chronology"]["book_sequence"])
    desk.settle(desk.exit(rest, position, 2, symbol, book=of_it))
    check("R7", desk.last(position)[1:] == ("cerrada", 0), f"{desk.last(position)}")


def test_a_lot_goes_after_the_funding_of_its_component(desk: Desk) -> None:
    # the other branch: the funding first, although the execution has an earlier instant
    symbol, position = aged(desk)
    due = Settled(desk, symbol, at=minute(desk.now()) - 2 * MINUTE)
    rate_at, mark_at = due.write_rate(), due.write_mark()
    own = max(rate_at, mark_at)
    latest = own + C  # the rest of the component is known later
    soon = due.request(position, "0.03012", rate_at, mark_at, own - TINY)[0]
    untouched(
        desk, "R7", "a branch known before its funding", lambda: desk.send(FUNDING, soon), "rama"
    )
    data, left = due.request(position, "0.03012", rate_at, mark_at, latest)
    early = changed(data, "known_at", moment(own + C))
    untouched(
        desk, "R7", "one known by itself alone", lambda: desk.send(FUNDING, early), "cronologia"
    )
    accepted("R7", "the funding of a component", lambda: desk.send(FUNDING, data))
    desk.libro.book = left
    branch = {"delta_us": DELTA, "latest_at": moment(latest)}
    near, far = due.at - 5 * SECOND, due.at - 90 * SECOND

    def lot(at: datetime, branch: dict[str, Any] | None) -> tuple[dict[str, Any], Any]:
        return desk.hit(position, economic=at, released=at, branch=branch)

    for what, at, given in (
        ("without a branch", near, None),
        ("of another branch", near, branch | {"latest_at": moment(latest + C)}),
        ("whose order is known", far, branch),
    ):
        deny(desk, lot(at, given)[0], f"an earlier lot {what}", "before what is booked")
    nothing = lot(near, branch | {"funding_after": moment(due.at)})[0]
    deny(desk, nothing, "a lot that leaves a funding already booked", "funding_pendiente")
    desk.settle(lot(near, branch))
    check("R7", desk.last(position) == (3, "cerrada", 0), f"{desk.last(position)}")


def test_two_lots_of_a_component(desk: Desk) -> None:
    symbol, position = aged(desk)
    order, other_order = desk.closing(position, "1", "a"), desk.closing(position, "1", "b")
    first = desk.quote(symbol)
    latest = first[0] + SECOND
    branch = {"delta_us": DELTA, "latest_at": moment(latest)}
    desk.settle(desk.exit(order, position, 1, symbol, book=first, branch=branch))
    # at one instant none goes before the other
    alike = desk.exit(other_order, position, 1, symbol, book=first)[0]
    accepted("R7", "another lot at the same instant", lambda: tried(desk, alike))
    before = first[0] - SECOND

    def rest(known: datetime, key: str) -> list[Event]:
        return desk.sold(position, 2, "110")(known, key)

    def lot(branch: dict[str, Any] | None) -> tuple[dict[str, Any], Any]:
        target, _ = desk.order(f"objetivo:{position}", "objetivo")
        return desk.lot(target, "op:5", "limitada", before, rest, position, branch=branch)

    deny(desk, lot(None)[0], "an earlier lot without a branch", "before what is booked")
    other = branch | {"latest_at": moment(latest + C)}
    deny(desk, lot(other)[0], "an earlier lot of another branch", "before what is booked")
    desk.settle(lot(branch))
    check("R7", desk.last(position) == (3, "cerrada", 0), f"{desk.last(position)}")


def test_a_funding_that_a_lot_did_not_know_is_not_booked(desk: Desk) -> None:
    # nobody announced it, and its rate comes after a lot of a later instant: the contracts of
    # T_k are not known any more, and it is not booked with others
    symbol, position = aged(desk)
    order = desk.closing(position, "1")
    book = desk.quote(symbol)
    desk.settle(desk.exit(order, position, 1, symbol, book=book))
    due = Settled(desk, symbol, at=minute(book[0]) - MINUTE, announced=False)
    data = due.request(position, "0.02008", due.write_rate(), due.write_mark())[0]
    untouched(desk, "R7", "a late one", lambda: desk.send(FUNDING, data), "orden_del_funding")
