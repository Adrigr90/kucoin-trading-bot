"""The feed of the recorder in PostgreSQL (02 §7.3.13, F5-E3c c2), in the PostgreSQL of the CI:
``kbot.ingest.alimento_db`` as kbot_ingest, over the chain of batches that the tests of
``test_alimento.py`` share (each batch appends after the last, with its mark now).

The rules, as "Bn | what failed":
  B1 a batch of the library is written once, in one transaction, and never over another;
  B2 the start reads the last batch, the altas open and the last disconnection of each market;
  B3 the interest of each second: the altas without an answer and the bajas of those open;
  B4 the recorder with DatabaseSink and KuCoin simulated, on the real clock: its streams, an
     alta and its baja read from the base, a commit whose answer is lost, and a run after it
     that follows the chain with the interval lost (F5E3C2-08).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from kbot.ingest.alimento import (
    Alimento,
    AlimentoError,
    Desconexion,
    Libro,
    Lote,
    Mark,
    Operacion,
    Prueba,
)
from kbot.ingest.alimento_db import LoteAjeno, escribir_lote, leer_inicio, leer_interes

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
XBT = ("FUTURES", "XBTUSDTM")


@pytest.fixture(scope="module", autouse=True)
def feed_partitions(connect: Connect) -> None:
    with connect("kbot_archive") as conn:
        conn.execute("SELECT market.feed_prepare_partitions()")


@pytest.fixture
def ingest(connect: Connect) -> Iterator[psycopg.Connection]:
    with connect("kbot_ingest") as conn:
        yield conn


def now() -> datetime:
    return datetime.now(UTC)


def next_second() -> datetime:
    """Waits until the clock passes the next whole second, and returns that second."""
    s = now().replace(microsecond=0) + timedelta(seconds=1)
    while now() <= s:
        time.sleep(0.02)
    return s


def a_run(conn: psycopg.Connection) -> Alimento:
    """A run of the recorder after what the base has: it starts at a whole second after its
    mark, now."""
    start = leer_inicio(conn)
    arranque = next_second()
    feed = Alimento(
        arranque,
        ultimo_lote=start.ultimo_lote,
        marca=start.marca,
        abiertas=start.abiertas,
        desconexiones=start.desconexiones,
    )
    feed.universo([XBT])
    return feed


def sealed(feed: Alimento) -> Lote:
    end = next_second()
    for market in ("SPOT", "FUTURES"):
        feed.frontera(market, end)
    lote = feed.lote()
    assert lote is not None, "B1 | no batch"
    return lote


def alta(admin: psycopg.Connection, owner: str, on: bool, symbol: str = XBT[1]) -> int:
    row = admin.execute(
        "SELECT market.feed_interest_set('FUTURES', %s, 'senal', %s, %s)", (symbol, owner, on)
    ).fetchone()
    assert row is not None and row[0] is not None, "B3 | the interest gives its row"
    return int(row[0])


def counted(conn: psycopg.Connection, batch_id: int) -> tuple[int, ...]:
    row = conn.execute(
        "SELECT trades, marks, books, proofs, disconnections, coverage, sha256"
        " FROM market.feed_batches WHERE batch_id = %s",
        (batch_id,),
    ).fetchone()
    assert row is not None, f"B1 | the batch {batch_id} is not in the base"
    return tuple(row)


def test_b1_b3_a_batch_of_the_library_is_written_once_with_its_answers(
    ingest: psycopg.Connection, admin: psycopg.Connection
) -> None:
    feed = a_run(ingest)
    owner = f"grabador-{uuid.uuid4()}"
    first = alta(admin, owner, True)  # after the start: never imposible by a stopped recorder
    altas, _ = leer_interes(ingest)
    mine = [a for a in altas if a.interest_id == first]  # the base is shared by every test
    assert mine, "B3 | the alta without an answer"
    t = now()
    feed.recibir(Operacion(*XBT, "1", "7", "100.5", "1", "buy", t))
    feed.recibir(Mark(XBT[1], "1", "100.4", t))
    levels = (("100.4", "1"),), (("100.6", "2"),)
    feed.recibir(Libro(*XBT, 5, t, True, 3, t, *levels))
    feed.recibir(Libro(*XBT, 5, t + timedelta(microseconds=1), False, reason="crossed book"))
    feed.recibir(Prueba("FUTURES", t))
    feed.interes(mine, [])
    lote = sealed(feed)
    answer = [(r.interest_id, r.kind) for r in lote.cobertura]
    assert answer == [(first, "abierta")], f"B3 | the answer {answer}"
    assert escribir_lote(ingest, lote), "B1 | the batch was not written"
    feed.escrito(lote)
    got = counted(ingest, lote.batch_id)
    expected = (1, 1, 2, 1, 0, len(lote.cobertura), lote.sha256)
    assert got == expected, f"B1 | {got}, not {expected}"
    assert not escribir_lote(ingest, lote), "B1 | the batch written again"
    with pytest.raises(LoteAjeno):
        escribir_lote(ingest, replace(lote, sha256="0" * 64))
    altas, _ = leer_interes(ingest)
    assert first not in [a.interest_id for a in altas], "B3 | an alta answered, read again"
    alta(admin, owner, False)
    _, bajas = leer_interes(ingest)
    assert first in bajas, "B3 | the baja of an alta open"
    feed.interes([], [first])
    closing = sealed(feed)
    assert escribir_lote(ingest, closing), "B1 | the closing batch was not written"
    feed.escrito(closing)
    _, bajas = leer_interes(ingest)
    assert first not in bajas, "B3 | a closed alta, lowered again"


def test_b2_the_start_reads_the_last_batch_and_disconnection(ingest: psycopg.Connection) -> None:
    feed = a_run(ingest)
    t = now()
    down = Desconexion("SPOT", t, t, "proceso_detenido")  # after any written before
    feed.recibir(down)
    lote = sealed(feed)
    assert escribir_lote(ingest, lote), "B1 | the batch was not written"
    start = leer_inicio(ingest)
    head = (start.ultimo_lote, start.marca)
    assert head == (lote.batch_id, lote.hasta), f"B2 | the last batch {head}"
    spot = [d for d in start.desconexiones if d.market == "SPOT"]
    assert spot == [down], f"B2 | the last disconnection of Spot {spot}"
    again = Alimento(
        next_second(),
        ultimo_lote=start.ultimo_lote,
        marca=start.marca,
        desconexiones=start.desconexiones,
    )
    with pytest.raises(AlimentoError):  # its start is written: the same gap (F5E3C-02)
        again.recibir(Desconexion("SPOT", down.started_at, now(), "desconexion"))
    later = Desconexion("SPOT", t + timedelta(microseconds=1), now(), "desconexion")
    again.recibir(later)  # before the mark of the run before, after the last one written


def test_b4_the_recorder_writes_its_feed_and_a_new_run_follows_it(
    connect: Connect,
    admin: psycopg.Connection,
    test_client: Callable[..., object],
    partitions: Callable[..., object],
) -> None:
    import asyncio
    from decimal import Decimal

    from kbot.ingest.service import Recorder
    from kbot.ingest.sinks import DatabaseSink
    from kbot.kucoin.ratelimit import RestRateLimiter
    from kbot.market.store import write_universe
    from kbot.market.universe import CRITERIA_VERSION, UniverseEntry
    from tests.unit.ingest.fake_kucoin import FakeKucoin
    from tests.unit.ingest.messages import beat, book, rest_candles_until, trade

    tag = uuid.uuid4().hex[:8].upper()
    spot, futures = f"S{tag}-USDT", f"F{tag}USDTM"  # instruments of its own
    start = now()
    # F2 writes today and closes the two days before, on the real clock: their partitions
    partitions(start.date() - timedelta(days=2), start.date() + timedelta(days=1))
    fake = FakeKucoin(
        spot=[spot], futures=[futures], candles=rest_candles_until(start + timedelta(minutes=5))
    )
    owner = f"grabador-{uuid.uuid4()}"
    with connect("kbot_ingest") as conn:
        # the latest evaluation of today: these two, whatever other tests left today
        write_universe(
            conn,
            [
                UniverseEntry(
                    start,
                    m,
                    s,
                    1,
                    True,
                    False,
                    Decimal(10**6),
                    Decimal(1),
                    Decimal("1.01"),
                    CRITERIA_VERSION,
                )
                for m, s in (("SPOT", spot), ("FUTURES", futures))
            ],
        )
        sink = DatabaseSink(conn)
        write = sink.write_feed
        lost = [True]

        def answer_lost_once(lote: Lote) -> bool:
            done = write(lote)
            if lost[0] and lote.cobertura:  # the batch of the alta: committed, answer lost
                lost[0] = False
                raise psycopg.OperationalError("the answer of the commit was lost")
            return done

        sink.write_feed = answer_lost_once  # type: ignore[method-assign]
        recorder = Recorder(sink, rest=test_client(fake, RestRateLimiter(pool_weight=10**6)))

        async def first_run() -> tuple[int, datetime]:
            await recorder.startup(start)
            for market in ("SPOT", "FUTURES"):
                recorder._on_state(market, "connected", now(), "wss://...")
            next_second()  # past the start of the feed
            down = now()
            recorder._on_state("FUTURES", "disconnected", down, "ConnectionClosedError: x")
            recorder._on_state("FUTURES", "connected", now(), "wss://...")
            moment = now()
            for _ in range(2):  # one trade twice at one reading: both kept, in their order
                recorder._on_message("FUTURES", trade("FUTURES", futures, moment), moment)
            read = now()
            for sequence in (1, 2):  # two books of one reading: the last valid one
                recorder._on_message("FUTURES", book("FUTURES", futures, sequence, read), read)
            for sequence in (3, 4):  # and every invalid one
                crossed = book("FUTURES", futures, sequence, read)
                crossed["d"]["b"] = [["101", "1"]]
                recorder._on_message("FUTURES", crossed, read)
            interest = alta(admin, owner, True, futures)
            await beat(recorder, next_second())  # answered, and its answer lost
            await beat(recorder, next_second())  # the same batch again: already written
            alta(admin, owner, False, futures)
            await beat(recorder, next_second())  # its baja
            return interest, down

        interest, down = asyncio.run(first_run())
        last = conn.execute(
            "SELECT batch_id, hasta FROM market.feed_batches ORDER BY batch_id DESC LIMIT 1"
        ).fetchone()
        assert last is not None, "B4 | no batch"
        coverage = conn.execute(
            "SELECT kind FROM market.feed_coverage WHERE interest_id = %s ORDER BY kind",
            (interest,),
        ).fetchall()
        assert [k for (k,) in coverage] == ["abierta", "cerrada"], f"B4 | {coverage}"
        trades = conn.execute(
            "SELECT orden FROM market.feed_trades WHERE symbol = %s ORDER BY orden", (futures,)
        ).fetchall()
        assert trades == [(0,), (1,)], f"B4 | the trade, twice: {trades}"
        books = conn.execute(
            "SELECT sequence, valid, orden FROM market.feed_books WHERE symbol = %s ORDER BY orden",
            (futures,),
        ).fetchall()
        assert books == [(2, True, 1), (3, False, 2), (4, False, 3)], f"B4 | books: {books}"
        falls = conn.execute(
            "SELECT count(*) FROM market.feed_disconnections"
            " WHERE market = 'FUTURES' AND started_at >= %s AND recibido >= %s",
            (start, down),
        ).fetchone()
        assert falls == (1,), f"B4 | the disconnection: {falls}"

        later = Recorder(sink, rest=test_client(fake, RestRateLimiter(pool_weight=10**6)))
        again = now()

        async def second_run() -> None:
            await later.startup(again)
            for market in ("SPOT", "FUTURES"):
                later._on_state(market, "connected", now(), "wss://...")
            next_second()
            await beat(later, next_second())

        asyncio.run(second_run())
        follows = conn.execute(
            "SELECT previous, lost_from, lost_to FROM market.feed_batches WHERE previous = %s",
            (last[0],),
        ).fetchone()
        restart = again.replace(microsecond=0) + timedelta(seconds=1)
        assert follows == (last[0], last[1], restart), f"B4 | the run after: {follows}"
