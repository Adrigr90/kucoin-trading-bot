"""The feed in PostgreSQL, as ``kbot_ingest`` (02 §7.3.12 and §7.3.13, F5-E3c c2): what a run
of the recorder reads when it starts, the interest it reads each second, and its batches.

A batch is one transaction in READ COMMITTED (the triggers of 0008 refuse any other): its
rows first, table by table, and its row of ``feed_batches`` last, which the base checks
against them when it is inserted. A batch whose commit was not seen is looked for before it
is written again: the same ``batch_id`` with the same hash is written already, and with
another hash it is an error that stops the feed (it never writes over the base).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg
from psycopg.types.json import Jsonb

from kbot.ingest.alimento import Alta, Desconexion, Lote
from kbot.market.timeutil import floor_to

SEGUNDO = timedelta(seconds=1)


class LoteAjeno(RuntimeError):
    """The base has the batch_id of the batch with another hash: never written over."""


@dataclass(frozen=True)
class Inicio:
    """What the base says of the runs before, for ``Alimento``."""

    ultimo_lote: int
    marca: datetime | None
    abiertas: tuple[Alta, ...]
    desconexiones: tuple[Desconexion, ...]
    prometen: frozenset[int] = frozenset()  # the abiertas that promise depth 50


def leer_inicio(conn: psycopg.Connection) -> Inicio:
    """The last batch and its mark, the altas answered abierta and not closed, and the last
    disconnection of each market (F5E3C-02)."""
    with conn.transaction():
        last = conn.execute(
            "SELECT batch_id, hasta FROM market.feed_batches ORDER BY batch_id DESC LIMIT 1"
        ).fetchone()
        abiertas = conn.execute(
            "SELECT i.interest_id, i.market, i.symbol, i.recorded_at, c.l50"
            " FROM market.feed_interest i"
            " JOIN market.feed_coverage c ON c.interest_id = i.interest_id AND c.kind = 'abierta'"
            " WHERE NOT EXISTS (SELECT 1 FROM market.feed_coverage z"
            " WHERE z.interest_id = i.interest_id AND z.kind = 'cerrada')"
            " ORDER BY i.interest_id"
        ).fetchall()
        desconexiones = conn.execute(
            "SELECT DISTINCT ON (market) market, started_at, recibido, cause"
            " FROM market.feed_disconnections ORDER BY market, started_at DESC"
        ).fetchall()
    return Inicio(
        ultimo_lote=last[0] if last else 0,
        marca=last[1] if last else None,
        abiertas=tuple(Alta(*row[:4]) for row in abiertas),
        desconexiones=tuple(Desconexion(*row) for row in desconexiones),
        prometen=frozenset(row[0] for row in abiertas if row[4]),
    )


def prometidas(conn: psycopg.Connection, momento: datetime) -> set[tuple[str, str]]:
    """The instruments with a coverage open at ``momento`` that promises depth 50: its
    abierta in a batch before it, and no cerrada in a batch before it (F5E3C2-01). A
    midnight's own batches are written after the switch of the day, so they do not count."""
    rows = conn.execute(
        "SELECT DISTINCT c.market, c.symbol FROM market.feed_coverage c"
        " JOIN market.feed_batches b ON b.batch_id = c.batch_id"
        " WHERE c.kind = 'abierta' AND c.l50 AND b.hasta < %s"
        " AND NOT EXISTS (SELECT 1 FROM market.feed_coverage z"
        " JOIN market.feed_batches y ON y.batch_id = z.batch_id"
        " WHERE z.interest_id = c.interest_id AND z.kind = 'cerrada' AND y.hasta < %s)",
        (momento, momento),
    ).fetchall()
    return {(row[0], row[1]) for row in rows}


def leer_interes(conn: psycopg.Connection) -> tuple[list[Alta], list[int]]:
    """The altas without an answer, and the altas answered abierta, not closed, that have
    their baja (§7.3.3). Read each second; the library ignores what it already has."""
    with conn.transaction():
        altas = conn.execute(
            "SELECT i.interest_id, i.market, i.symbol, i.recorded_at"
            " FROM market.feed_interest i"
            " WHERE i.kind = 'alta' AND NOT EXISTS (SELECT 1 FROM market.feed_coverage c"
            " WHERE c.interest_id = i.interest_id AND c.kind IN ('abierta', 'imposible'))"
            " ORDER BY i.interest_id"
        ).fetchall()
        bajas = conn.execute(
            "SELECT b.alta FROM market.feed_interest b"
            " JOIN market.feed_coverage c ON c.interest_id = b.alta AND c.kind = 'abierta'"
            " WHERE b.kind = 'baja' AND NOT EXISTS (SELECT 1 FROM market.feed_coverage z"
            " WHERE z.interest_id = b.alta AND z.kind = 'cerrada')"
            " ORDER BY b.alta"
        ).fetchall()
    return [Alta(*row) for row in altas], [row[0] for row in bajas]


def escribir_lote(conn: psycopg.Connection, lote: Lote) -> bool:
    """Write ``lote`` in one transaction. False if it was written already (a commit not
    seen); ``LoteAjeno`` if the base has its batch_id with another hash."""
    with conn.transaction():
        found = conn.execute(
            "SELECT sha256 FROM market.feed_batches WHERE batch_id = %s", (lote.batch_id,)
        ).fetchone()
        if found is not None:
            if found[0] != lote.sha256:
                raise LoteAjeno(f"the batch {lote.batch_id} is in the base with another hash")
            return False
        _rows(conn, lote)
        lost = lote.lost or (None, None)
        conn.execute(
            "INSERT INTO market.feed_batches (batch_id, previous, hasta, lost_from, lost_to,"
            " trades, marks, books, proofs, disconnections, coverage, sha256)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                lote.batch_id,
                lote.previous,
                lote.hasta,
                *lost,
                len(lote.operaciones),
                len(lote.marks),
                len(lote.libros),
                len(lote.pruebas),
                len(lote.desconexiones),
                len(lote.cobertura),
                lote.sha256,
            ),
        )
    return True


def _rows(conn: psycopg.Connection, lote: Lote) -> None:
    b = lote.batch_id
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO market.feed_trades (recibido, batch_id, market, symbol, kucoin_time,"
            " sequence, price, size, side, orden)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    r.recibido,
                    b,
                    r.market,
                    r.symbol,
                    r.kucoin_time,
                    r.sequence,
                    r.price,
                    r.size,
                    r.side,
                    r.orden,
                )
                for r in lote.operaciones
            ],
        )
        cur.executemany(
            "INSERT INTO market.feed_marks (recibido, batch_id, symbol, kucoin_time, value, orden)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            [(r.recibido, b, r.symbol, r.kucoin_time, r.value, r.orden) for r in lote.marks],
        )
        cur.executemany(
            "INSERT INTO market.feed_books (segundo, recibido, batch_id, market, symbol, depth,"
            " valid, sequence, published_at, bids, asks, reason, orden)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    floor_to(r.recibido, SEGUNDO),
                    r.recibido,
                    b,
                    r.market,
                    r.symbol,
                    r.depth,
                    r.valido,
                    r.sequence,
                    r.published_at,
                    None if r.bids is None else Jsonb([list(level) for level in r.bids]),
                    None if r.asks is None else Jsonb([list(level) for level in r.asks]),
                    r.reason,
                    r.orden,
                )
                for r in lote.libros
            ],
        )
        cur.executemany(
            "INSERT INTO market.feed_proofs (segundo, recibido, batch_id, market)"
            " VALUES (%s, %s, %s, %s)",
            [(floor_to(r.recibido, SEGUNDO), r.recibido, b, r.market) for r in lote.pruebas],
        )
        cur.executemany(
            "INSERT INTO market.feed_disconnections (market, started_at, recibido, batch_id,"
            " cause) VALUES (%s, %s, %s, %s, %s)",
            [(r.market, r.started_at, r.recibido, b, r.cause) for r in lote.desconexiones],
        )
        cur.executemany(
            "INSERT INTO market.feed_coverage (batch_id, market, symbol, kind, interest_id,"
            " desde, hasta, cause, l50) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (b, r.market, r.symbol, r.kind, r.interest_id, r.desde, r.hasta, r.cause, r.l50)
                for r in lote.cobertura
            ],
        )
