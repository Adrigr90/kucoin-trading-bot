"""The feed of the recorder in PostgreSQL (02 §7.3.13, F5-E3c c2), in the PostgreSQL of the CI:
``kbot.ingest.alimento_db`` as kbot_ingest, over the chain of batches that the tests of
``test_alimento.py`` share (each batch appends after the last, with its mark now).

The rules, as "Bn | what failed":
  B1 a batch of the library is written once, in one transaction, and never over another;
  B2 the start reads the last batch, the altas open and the last disconnection of each market;
  B3 the interest of each second: the altas without an answer and the bajas of those open.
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


def alta(admin: psycopg.Connection, owner: str, on: bool) -> int:
    row = admin.execute(
        "SELECT market.feed_interest_set('FUTURES', 'XBTUSDTM', 'senal', %s, %s)", (owner, on)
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
