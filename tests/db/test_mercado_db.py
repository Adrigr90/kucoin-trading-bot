"""What the snapshot takes from the market tables (02 §7.5.9, F5-E5b), in the PostgreSQL of the
CI: each field from its source, and only what was recorded and known at the instant. The rule of
these tests is R13 of §7.5.13.

The candles, the metadata, the tiers, the funding and the fees are of a fixed day, with their
``recorded_at`` given; the feed is on the real clock, because its batches form one chain."""

from __future__ import annotations

import random
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.captura import Par
from kbot.capa.mercado import (
    ANNOUNCED,
    EPOCA,
    HORA,
    MINUTO,
    VIGENCIA_COMISION,
    Mercado,
    calendario,
    leer,
)
from kbot.ledger.accounts import MONEDA
from kbot.market.store import write_instruments
from kbot.risk.funding import instants as expected
from kbot.risk.snapshot import Book, FuturesMetadata, Instrument, SnapshotError, SpotMetadata
from tests.db.test_alimento import Batch, after, batch_after, interest, just_before, second, write
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import future_symbol, spot_symbol
from tests.db.test_asiento_reglas_db import DAY, GRID, Said, announced, instants, scratch
from tests.db.test_resultados import call, check, refused
from tests.db.test_riesgo_db import sha
from tests.unit.market.test_reference import recorded

pytestmark = pytest.mark.db

AT = datetime(2026, 11, 8, 12, 0, 7, tzinfo=UTC)
SECOND = timedelta(seconds=1)
LATE = AT + timedelta(milliseconds=1)  # recorded just after the instant
WEEK = timedelta(days=7)
MILLI = timedelta(milliseconds=1)
LETTERS = str.maketrans("0123456789", "ghijklmnop")  # a source is only of letters


def same(what: str, found: Any, expected: Any) -> None:
    check("R13", found == expected, f"{what}: {found!r}, and not {expected!r}")


def millis(t: datetime) -> int:
    return (t - EPOCA) // MILLI


def alone(conn: psycopg.Connection) -> datetime:
    """An instant before every observation of the fees: the one in force is of any source, and
    these tests may run again on the same base."""
    first: datetime = call(
        conn, "SELECT least(min(received_at), %s) FROM trading.fee_observations", AT
    )
    return first - timedelta(days=10)


def market(
    conn: psycopg.Connection,
    at: datetime,
    pares: Iterable[Par],
    *,
    necesarios: Iterable[Par] = (),
    calibrada: Mapping[Par, str] | None = None,
    asentado: Mapping[str, datetime] | None = None,
) -> Mercado:
    return leer(
        conn,
        at,
        pares,
        necesarios=necesarios,
        calibrada=calibrada,
        ventana_funding=WEEK,
        asentado=asentado or {},
    )


def only(found: Mercado) -> Instrument:
    check("R13", len(found.instrumentos) == 1, f"{found.fuera}")
    return found.instrumentos[0]


class Plaza:
    """One instrument, and the rows that the recorder leaves of it."""

    def __init__(self, conn: psycopg.Connection, kind: str = "FUTURES") -> None:
        self.conn = conn
        self.symbol = future_symbol() if kind == "FUTURES" else spot_symbol()
        self.par: Par = (kind, self.symbol)

    def metadata(self, observed: datetime, recorded: datetime, **changes: Any) -> None:
        futures = self.par[0] == "FUTURES"
        raw = {"maxBaseOrderSize": "900"} | ({"maxMarketOrderSize": 700} if futures else {})
        given = {
            "base_currency": "XBT" if futures else self.symbol[:-5],
            "quote_currency": MONEDA,
            "settle_currency": MONEDA if futures else None,
            "tick_size": D("0.1"),
            "quantity_step": D(1) if futures else D("0.001"),
            "multiplier": D("0.001") if futures else D(1),
            "min_quantity": D(1) if futures else D("0.01"),
            "min_funds": None if futures else D("0.1"),
            "raw": Jsonb(raw),
        } | changes
        names = ", ".join(given)
        self.conn.execute(
            f"INSERT INTO market.instruments (market, symbol, observed_at, recorded_at,"
            f" trading_status, is_trading, {names})"
            f" VALUES (%s, %s, %s, %s, 'Open', true, {', '.join(['%s'] * len(given))})",
            (*self.par, observed, recorded, *given.values()),
        )

    def tiers(self, observed: datetime, recorded: datetime, *margins: str) -> None:
        for n, margin in enumerate(margins):
            self.conn.execute(
                "INSERT INTO market.risk_tiers (market, symbol, observed_at, recorded_at, level,"
                " min_risk_limit, max_risk_limit, max_leverage, initial_margin, maintain_margin)"
                " VALUES ('FUTURES', %s, %s, %s, %s, %s, %s, 50, 0.9, %s)",
                (self.symbol, observed, recorded, n + 1, 1000 * n, 1000 * (n + 1), margin),
            )

    def fees(self, received: datetime, recorded: datetime, identity: str | None) -> None:
        """An observation of the fees; without ``identity``, one that lacks this pair."""
        source, body = f"prueba_{uuid.uuid4().hex.translate(LETTERS)}", "{}"
        self.conn.execute(
            "INSERT INTO trading.fee_observations (source, received_at, body, body_sha256,"
            " recorded_at) VALUES (%s, %s, %s, %s, %s)",
            (source, received, body, sha(body), recorded),
        )
        if identity is not None:
            self.conn.execute(
                "INSERT INTO trading.fee_observation_pairs (source, received_at, market, symbol,"
                " identity) VALUES (%s, %s, %s, %s, %s)",
                (source, received, *self.par, identity),
            )

    def candles(
        self, last: datetime, recorded: datetime, count: int = 1, close: str = "100",
        state: str = "cerrada_cruzada",
    ) -> None:  # fmt: skip
        """``count`` candles, the last one of the minute ``last``."""
        evidence = {
            "cerrada_cruzada": "vela_cruzada_consistente",
            "discrepante": "vela_cruzada_discrepante",
        }[state]
        series = (*self.par, last - (count - 1) * MINUTO, last)
        with self.conn.transaction():
            self.conn.execute(
                "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                " SELECT %s, %s, 'trade', t, 'S1', 60, 0, 0, 0"
                " FROM generate_series(%s::timestamptz, %s, interval '1 minute') t",
                series,
            )
            self.conn.execute(
                "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low,"
                " close, volume, turnover, ws_volume, ws_turnover, state, evidence, flow_channel,"
                " flow_state, recorded_at) SELECT 'last', %s, %s, t, %s, %s::numeric + 1,"
                " %s::numeric - 1, %s, 4, 400, 4, 400, %s, %s, 'trade', 'S1', %s"
                " FROM generate_series(%s::timestamptz, %s, interval '1 minute') t",
                (*self.par, close, close, close, close, state, evidence, recorded, *series[2:]),
            )

    def announced(
        self, observed: datetime, recorded: datetime, at: datetime, rate: str, hours: int = 8,
        cap: str | None = "0.003",
    ) -> None:  # fmt: skip
        self.conn.execute(
            "INSERT INTO market.funding_rates (market, symbol, kind, funding_time, observed_at,"
            " rate, granularity_ms, rate_cap, rate_floor, recorded_at)"
            " VALUES ('FUTURES', %s, 'previsto', %s, %s, %s, %s, %s, %s, %s)",
            (self.symbol, at, observed, rate, hours * 3_600_000, cap,
             None if cap is None else f"-{cap}", recorded),
        )  # fmt: skip

    def settled(self, at: datetime, recorded: datetime, rate: str) -> None:
        self.conn.execute(
            "INSERT INTO market.funding_rates (market, symbol, kind, funding_time, observed_at,"
            " rate, recorded_at) VALUES ('FUTURES', %s, 'liquidado', %s, %s, %s, %s)",
            (self.symbol, at, at, rate, recorded),
        )


@pytest.fixture
def futures(admin: psycopg.Connection) -> Plaza:
    return Plaza(admin)


# the metadata, the tiers and the fees


def test_the_metadata_in_force(admin: psycopg.Connection, futures: Plaza) -> None:
    before = AT - 10 * SECOND
    futures.metadata(before - HORA, before, tick_size=D("0.5"))
    futures.metadata(before, AT, tick_size=D("0.2"))  # recorded at the instant: it is known
    futures.metadata(before + SECOND, LATE, tick_size=D("0.7"))  # observed, not recorded yet
    futures.tiers(before - HORA, before, "0.01")
    futures.tiers(before, AT, "0.004", "0.005")
    futures.tiers(before + SECOND, LATE, "0.02")
    read = only(market(admin, AT, [futures.par]))
    metadata = read.metadata
    check("R13", isinstance(metadata, FuturesMetadata), "another form")
    assert isinstance(metadata, FuturesMetadata)
    same("the base asset", read.base_asset, "BTC")
    same(
        "the metadata",
        (metadata.tick_size, metadata.lot_size, metadata.multiplier, metadata.version),
        (D("0.2"), 1, D("0.001"), f"{futures.symbol}@{before.isoformat()}"),
    )
    same("the largest order is the smaller of the two", metadata.max_order_qty, 700)
    check("R13", metadata.risk_tiers is not None, "no tiers")
    assert metadata.risk_tiers is not None
    margins = [(t.level, t.maintain_margin) for t in metadata.risk_tiers.tiers]
    same("the tiers", margins, [(1, D("0.004")), (2, D("0.005"))])
    same("no book", read.book, Book(valid=False))
    same("nothing else", (read.quotes.last, read.atr_1m, read.funding), (None,) * 3)


def test_spot_has_its_own_metadata(admin: psycopg.Connection) -> None:
    spot = Plaza(admin, "SPOT")
    at = alone(admin)
    spot.metadata(at - HORA, at - HORA)
    identity = "classA|1|1|0.001|0.001"
    spot.fees(at - SECOND, at, identity)
    read = only(market(admin, at, [spot.par], calibrada={spot.par: identity}))
    metadata = read.metadata
    check("R13", isinstance(metadata, SpotMetadata), "another form")
    assert isinstance(metadata, SpotMetadata)
    same("the asset", read.base_asset, spot.symbol[:-5])
    same(
        "the sizes",
        (metadata.base_order_step, metadata.min_base_order_size, metadata.min_funds,
         metadata.max_base_order_size),
        (D("0.001"), D("0.01"), D("0.1"), D(900)),
    )  # fmt: skip
    same("the fee", (metadata.fee_category, metadata.taker_fee_coefficient), ("classA", D(1)))


def test_an_instrument_without_metadata_is_left_out(
    admin: psycopg.Connection, futures: Plaza
) -> None:
    found = market(admin, AT, [futures.par])
    same("the instruments", (found.instrumentos, list(found.fuera)), ((), [futures.par]))
    futures.metadata(AT, LATE)
    check("R13", futures.par in market(admin, AT, [futures.par]).fuera, "it is used before known")
    futures.metadata(AT - HORA, AT, raw=Jsonb({"maxBaseOrderSize": "900"}))
    reason = market(admin, AT, [futures.par]).fuera.get(futures.par, "")
    check("R13", "tamaño máximo" in reason, f"without its largest order: {reason}")
    try:
        market(admin, AT, [], necesarios=[futures.par])
    except SnapshotError:
        return
    raise AssertionError("R13 | a life without the metadata of its instrument is read")


def test_the_fee_in_force(admin: psycopg.Connection, futures: Plaza) -> None:
    """A newer observation of any pair replaces the ones before for all of them."""
    par, at = futures.par, alone(admin)
    futures.metadata(at - HORA, at - HORA)

    def fee(when: datetime = at, calibrated: str = "0.0006") -> tuple[Any, bool]:
        found = market(admin, when, [par], calibrada={par: calibrated})
        metadata = only(found).metadata
        assert isinstance(metadata, FuturesMetadata)
        return metadata.taker_fee_rate, par in found.sin_comision

    same("before any", fee(), (None, True))
    futures.fees(at - 2 * SECOND, at - SECOND, "0.0006")
    same("the calibrated one", fee(), (D("0.0006"), False))
    same("another text is another fee", fee(calibrated="0.00060"), (None, True))
    end = at - 2 * SECOND + VIGENCIA_COMISION
    same("while it is in force", fee(end - MILLI), (D("0.0006"), False))
    same("an old one", fee(end), (None, True))
    futures.fees(at - SECOND, at + MILLI, "0.0009")  # not recorded yet
    same("what is not recorded", fee(), (D("0.0006"), False))
    same("once recorded", fee(at + MILLI), (None, True))
    futures.fees(at + 2 * MILLI, at + 2 * MILLI, "0.0006")
    same("the calibrated one again", fee(at + 2 * MILLI), (D("0.0006"), False))
    futures.fees(at + 3 * MILLI, at + 3 * MILLI, None)
    same("an observation without the pair", fee(at + 3 * MILLI), (None, True))


# the candles


def test_the_atr_uses_the_closed_minutes_that_were_known(
    admin: psycopg.Connection, futures: Plaza
) -> None:
    futures.metadata(AT - HORA, AT - HORA)
    last = AT.replace(second=0) - MINUTO
    futures.candles(last - MINUTO, AT - 30 * SECOND, count=20)
    read = only(market(admin, AT, [futures.par])).atr_1m
    check("R13", read is not None, "no atr")
    assert read is not None
    same("the atr", (read.value, read.observed_at), (2.0, last))
    futures.candles(last, LATE, close="150")
    late = only(market(admin, AT, [futures.par])).atr_1m
    same("a candle not recorded yet", late, read)
    known = only(market(admin, LATE, [futures.par])).atr_1m
    check("R13", known is not None and known.value > 5, f"it is not used once recorded: {known}")


def test_the_hourly_closes(admin: psycopg.Connection, futures: Plaza) -> None:
    futures.metadata(AT - HORA, AT - HORA)
    noon = AT.replace(second=0)
    futures.candles(noon - MINUTO, AT, close="101")
    futures.candles(noon - HORA - MINUTO, AT, close="102", state="discrepante")
    futures.candles(noon - 2 * HORA - MINUTO, AT, close="103")
    futures.candles(noon - 3 * HORA - MINUTO, LATE, close="104")
    futures.candles(noon - 4 * HORA - 2 * MINUTO, AT, close="105")  # not the last minute
    closes = only(market(admin, AT, [futures.par])).hourly_closes
    same(
        "the closes",
        [(c.hour, c.close) for c in closes],
        [(noon - 3 * HORA, D(103)), (noon - HORA, D(101))],
    )


# the funding


def test_the_funding(admin: psycopg.Connection, futures: Plaza) -> None:
    futures.metadata(AT - HORA, AT - HORA)
    same("without announcements", only(market(admin, AT, [futures.par])).funding, None)
    eight, sixteen = AT.replace(hour=8, second=0), AT.replace(hour=16, second=0)
    futures.announced(eight - 3 * HORA, AT, eight, "0.0001")
    futures.announced(eight - 2 * HORA, AT, eight, "0.0002")
    futures.settled(eight, eight + SECOND, "0.0003")
    futures.settled(eight - 8 * HORA, LATE, "0.0007")
    futures.announced(AT - 5 * SECOND, AT, sixteen, "0.0004", cap="0.002")
    futures.announced(AT - SECOND, LATE, sixteen, "0.0009", hours=4, cap="0.001")
    read = only(market(admin, AT, [futures.par]))
    funding = read.funding
    check("R13", funding is not None and funding.next_rate is not None, "no funding")
    assert funding is not None and funding.next_rate is not None
    given = funding.next_rate
    same(
        "the next rate",
        (given.rate, given.funding_time, given.obtained_at),
        (D("0.0004"), sixteen, AT - 5 * SECOND),
    )
    same("the settlements", [(s.at, s.rate) for s in funding.settlements], [(eight, D("0.0003"))])
    same("its history", funding.calendar.history_from, eight - 3 * HORA)
    same("one period", [p.granularity_seconds for p in funding.calendar.periods], [28_800])
    metadata = read.metadata
    assert isinstance(metadata, FuturesMetadata)
    caps = (metadata.funding_rate_cap, metadata.funding_rate_floor)
    same("its limits", caps, (D("0.002"), D("-0.002")))


def test_the_calendar_is_the_one_the_lots_are_judged_with(admin: psycopg.Connection) -> None:
    """§7.5.15: the T_k that the snapshot expects are those of ``trading.funding_instants``, in
    the same announcements and whatever they say; and neither knows what comes before them. An
    announcement is often the same as the one before, as KuCoin repeats them."""
    known = 0
    for case in range(400):
        rng = random.Random(case)
        read = DAY + rng.randrange(6) * timedelta(seconds=10)
        said: list[Said] = []
        for _ in range(rng.randint(1, 8)):
            following = DAY + GRID * ((read - DAY) // GRID + rng.randint(0, 12))
            new = (read, following, GRID * rng.choice((2, 3, 4, 8, 16)))
            said.append((read, *said[-1][1:]) if said and rng.random() < 0.4 else new)
            read += rng.choice((1, 3, 6, 7, 12, 30)) * timedelta(seconds=10)
        since = DAY + GRID * rng.randrange(14)
        until = since + GRID * rng.randrange(1, 30)
        text = f"{case}: {said}, from {since} to {until}"
        with scratch(admin):
            announced(admin, "ORACULO", said, "previsto")
            given = {"symbol": "ORACULO", "desde": since, "at": datetime.now(UTC) + HORA}
            calendar = calendario(admin.execute(ANNOUNCED, given).fetchall())
            check("R13", calendar is not None, f"{text}: no calendar")
            assert calendar is not None
            if calendar.history_from > since:
                refused("R13", text, lambda s=since, u=until: instants(admin, "ORACULO", s, u),
                        because="calendario_desconocido")  # fmt: skip
                continue
            of_the_base = instants(admin, "ORACULO", since, until)
        same(text, [t for t in expected(calendar, since, until + GRID) if since < t <= until],
             of_the_base)  # fmt: skip
        known += 1
    check("R13", 200 < known < 400, f"{known} of the 400 calendars are known")


def test_the_funding_goes_back_to_what_is_booked(admin: psycopg.Connection, futures: Plaza) -> None:
    """The window starts before for a position whose funding is booked only until before it."""
    futures.metadata(AT - HORA, AT - HORA)
    old = AT.replace(hour=8, second=0) - 2 * WEEK
    futures.settled(old, AT - HORA, "0.0005")
    futures.announced(old - HORA, AT - HORA, old, "0.0005")
    futures.announced(AT - HORA, AT, AT.replace(hour=16, second=0), "0.0001")
    near = only(market(admin, AT, [futures.par])).funding
    far = only(market(admin, AT, [futures.par], asentado={futures.symbol: old - HORA})).funding
    check("R13", near is not None and far is not None, "no funding")
    assert near is not None and far is not None
    same("in the window", near.settlements, ())
    same("until what is booked", [s.at for s in far.settlements], [old])


# the feed, on the real clock


class Feed:
    """A symbol with its open coverage, and what each batch adds of it."""

    def __init__(self, conn: psycopg.Connection, l50: bool) -> None:
        self.plaza = Plaza(conn)
        self.conn, self.symbol = conn, self.plaza.symbol
        now = self.now()
        self.plaza.metadata(now, now)
        self.owner = f"senal-{uuid.uuid4()}"
        self.alta = interest(conn, self.owner, True, symbol=self.symbol)
        self.sequence = 10
        b = batch_after(conn, self.now())
        b.coverage = [
            ("FUTURES", self.symbol, "abierta", self.alta, just_before(b), None, None, l50)
        ]
        self.send(b)

    def now(self) -> datetime:
        given: datetime = call(self.conn, "SELECT clock_timestamp()")
        return given

    def send(self, b: Batch) -> datetime:
        """Writes the batch and gives an instant after its commit."""
        after(b.hasta)
        write(self.conn, b)
        return self.now()

    def book(self, b: Batch, bid: str, depth: int = 50, valid: bool = True, ms: int = 300) -> None:
        t = just_before(b, ms)
        self.sequence += 1
        said = (self.sequence, t, Jsonb([[bid, "9"]]), Jsonb([["200", "9"]]), None)
        bad = (None, None, None, None, "secuencia_retrocede")
        b.books.append(
            (second(t), t, "FUTURES", self.symbol, depth, valid, *(said if valid else bad))
        )

    def read(self, at: datetime) -> Instrument:
        return only(market(self.conn, at, [self.plaza.par]))

    def bid(self, at: datetime) -> tuple[Any, Any]:
        """Whether the book is valid (without one, it is not), and its best bid."""
        read = self.read(at)
        quote = read.quotes.bid
        return read.book.valid, None if quote is None else quote.price


def test_the_book_is_the_last_one_even_if_it_is_not_valid(admin: psycopg.Connection) -> None:
    feed = Feed(admin, l50=True)
    start = feed.now()
    same("no book yet", feed.bid(start), (False, None))
    moments, received = [], []
    for bid, valid in (("100", True), ("101", False), ("102", True)):
        b = batch_after(admin, second(feed.now()) + SECOND)  # one valid book in each second
        feed.book(b, bid, valid=valid)
        feed.book(b, "50", depth=5)
        received.append(b.hasta)  # every row received, and the batch not recorded yet
        moments.append(feed.send(b))
    a, broken, c = moments
    same("the last one", feed.bid(c), (True, D(102)))
    same("one that is not valid", feed.bid(broken), (False, None))
    same("nothing recorded later", feed.bid(a), (True, D(100)))
    same("nor before the first", feed.bid(start), (False, None))
    same("received, but not known yet", feed.bid(received[0]), (False, None))
    same("the one known until then", feed.bid(received[1]), (True, D(100)))


def test_the_depth_is_the_one_of_the_coverage(admin: psycopg.Connection) -> None:
    feed = Feed(admin, l50=False)
    b = batch_after(admin, feed.now())
    feed.book(b, "100", depth=50)
    feed.book(b, "99", depth=5, ms=400)
    open_ = feed.send(b)
    same("the book of 5", feed.bid(open_), (True, D(99)))
    interest(admin, feed.owner, False, symbol=feed.symbol)
    b = batch_after(admin, feed.now())
    b.coverage = [("FUTURES", feed.symbol, "cerrada", feed.alta, None, b.hasta, None)]
    after(b.hasta)
    write(admin, b)
    same("without an open coverage", feed.bid(feed.now()), (False, None))
    same("before its close", feed.bid(open_), (True, D(99)))


def test_the_depth_is_50_if_any_open_coverage_promises_it(admin: psycopg.Connection) -> None:
    feed = Feed(admin, l50=False)
    b = batch_after(admin, feed.now())
    feed.book(b, "100", depth=50)
    feed.book(b, "99", depth=5, ms=400)
    alone = feed.send(b)
    other = interest(admin, f"senal-{uuid.uuid4()}", True, symbol=feed.symbol)
    b = batch_after(admin, feed.now())
    b.coverage = [("FUTURES", feed.symbol, "abierta", other, just_before(b), None, None, True)]
    both = feed.send(b)
    same("with another one that promises 50", feed.bid(both), (True, D(100)))
    same("before that one", feed.bid(alone), (True, D(99)))


def test_a_later_batch_with_older_books_is_not_newer(admin: psycopg.Connection) -> None:
    feed = Feed(admin, l50=True)
    first = batch_after(admin, feed.now())
    late = Batch(hasta=first.hasta + 2 * SECOND)
    feed.book(first, "100", ms=100)
    old = just_before(first, 1_100)  # in the second before
    feed.send(first)
    said = (5, old, Jsonb([["90", "9"]]), Jsonb([["200", "9"]]), None)
    late.books = [(second(old), old, "FUTURES", feed.symbol, 50, True, *said)]
    after(late.hasta)
    write(admin, late)
    same("the last received", feed.bid(feed.now()), (True, D(100)))


def test_the_last_trade_and_mark(admin: psycopg.Connection) -> None:
    """Of the ones received at the same instant, the one of the highest sequence, as a number."""
    feed = Feed(admin, l50=True)
    b = batch_after(admin, feed.now())
    t = just_before(b)
    b.trades = [
        (t, "FUTURES", feed.symbol, str(millis(t) * 1_000_000), sequence, price, "1", "buy")
        for sequence, price in (("10", "101"), ("9", "99"))
    ]
    b.marks = [(t, feed.symbol, str(millis(t)), "100.5"), (t, feed.symbol, "999", "7")]
    kept, first = t, feed.send(b)
    b = batch_after(admin, first)
    t = just_before(b)
    b.trades = [
        (t, "FUTURES", feed.symbol, str(millis(t) * 1_000_000), "11", "105", "1",
         "buy")
    ]  # fmt: skip
    b.marks = [(t, feed.symbol, str(millis(t)), "104")]
    received, second_ = b.hasta, feed.send(b)

    def quotes(at: datetime) -> tuple[Any, ...]:
        found = feed.read(at).quotes
        assert found.last is not None and found.mark is not None
        return found.last.price, found.mark.price, found.last.observed_at

    same("the first ones", quotes(first), (D(101), D("100.5"), kept))
    same("the last ones", quotes(second_)[:2], (D(105), D(104)))
    same("received, but not known yet", quotes(received), (D(101), D("100.5"), kept))


def test_a_new_largest_order_is_recorded(admin: psycopg.Connection) -> None:
    """The recorder writes the instrument again, so that the risk never sizes with an old one."""
    symbol = future_symbol()

    def record(**changes: Any) -> int:
        row = recorded("FUTURES", symbol=symbol, **changes)
        return write_instruments(admin, [row], call(admin, "SELECT clock_timestamp()"))

    def largest() -> int:
        now = call(admin, "SELECT clock_timestamp()")
        metadata = only(market(admin, now, [("FUTURES", symbol)])).metadata
        assert isinstance(metadata, FuturesMetadata)
        return metadata.max_order_qty

    same("the first row", record(maxMarketOrderSize="900"), 1)
    same("the same answer", record(maxMarketOrderSize="900"), 0)
    same("another price limit", record(maxMarketOrderSize="900", buyLimit="1"), 0)
    before = largest()
    same("a smaller largest order", record(maxMarketOrderSize="7"), 1)
    same("the largest orders", (before, largest()), (900, 7))
