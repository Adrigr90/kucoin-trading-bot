"""The feed in PostgreSQL, as ``kbot_ingest`` (02 §7.3.12 and §7.3.13, F5-E3c c2): what a run
of the recorder reads when it starts, the interest it reads each second, and its batches.

A batch is one transaction in READ COMMITTED (the triggers of 0008 refuse any other): its
rows first, table by table, and its row of ``feed_batches`` last, which the base checks
against them when it is inserted. A batch whose commit was not seen is looked for before it
is written again: the same ``batch_id`` with the same hash is written already, and with
another hash it is an error that stops the feed (it never writes over the base).

The check of a covered minute against its REST candle (F5E3C2-02) reads here what
``contraste`` needs and writes its row to ``market.feed_rest_checks``, whose trigger reads the
candle and the cut again: the same minute gives the same row, so a restart finds it written.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

import psycopg
from psycopg.types.json import Jsonb

from kbot.ingest.alimento import Alta, Desconexion, Lote, Operacion
from kbot.ingest.contraste import (
    ESTADOS,
    MINUTO,
    VENTANA,
    Cobertura,
    Comprobacion,
    L,
    LoteEscrito,
    Vela,
    comprobar,
    corte,
)
from kbot.ingest.silencios import Minuto, Prueba
from kbot.market.reglas import KUCOIN, Reglas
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
            "INSERT INTO market.feed_marks (recibido, batch_id, symbol, kucoin_time, value, orden,"
            " hora_ns) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [
                (r.recibido, b, r.symbol, r.kucoin_time, r.value, r.orden, r.hora_ns)
                for r in lote.marks
            ],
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


def por_contrastar(
    conn: psycopg.Connection,
    desde: datetime,
    fuera: frozenset[tuple[str, str, datetime]],
    n: int,
    reglas: Reglas = KUCOIN,
) -> list[Vela]:
    """Up to ``n`` REST candles of ``last`` from ``desde`` to check, oldest first: of a minute
    covered whole (an abierta from it or before that no cerrada ends inside it), with a batch
    written whose mark is not before the candle, without its check, and not in ``fuera``
    (the minutes already found left out, S29). Where a candle opens at the close of the one
    before (02 §7.10.8), only those whose previous one is known, with that close."""
    markets = [k[0] for k in fuera]
    symbols = [k[1] for k in fuera]
    minutes = [k[2] for k in fuera]
    rows = conn.execute(
        "SELECT c.market, c.symbol, c.open_time, c.recorded_at, c.open, c.high, c.low,"
        " c.close, c.volume, p.close FROM market.candles c"
        " LEFT JOIN market.candles p ON %(anterior)s AND p.series = c.series"
        " AND p.market = c.market AND p.symbol = c.symbol"
        " AND p.open_time = c.open_time - interval '1 minute' AND p.state = ANY(%(estados)s)"
        " WHERE c.series = 'last' AND c.state = ANY(%(estados)s) AND c.open_time >= %(desde)s"
        " AND (NOT %(anterior)s OR p.close IS NOT NULL)"
        " AND EXISTS (SELECT 1 FROM market.feed_coverage a"
        " WHERE a.kind = 'abierta' AND a.market = c.market AND a.symbol = c.symbol"
        " AND a.desde <= c.open_time AND NOT EXISTS (SELECT 1 FROM market.feed_coverage z"
        " WHERE z.interest_id = a.interest_id AND z.kind = 'cerrada'"
        " AND z.hasta < c.open_time + interval '1 minute'))"
        " AND EXISTS (SELECT 1 FROM market.feed_batches b WHERE b.hasta >= c.recorded_at)"
        " AND NOT EXISTS (SELECT 1 FROM market.feed_rest_checks k"
        " WHERE k.market = c.market AND k.symbol = c.symbol AND k.minute = c.open_time)"
        " AND NOT EXISTS (SELECT 1 FROM unnest(%(markets)s::text[], %(symbols)s::text[],"
        " %(minutes)s::timestamptz[]) AS f(market, symbol, minute)"
        " WHERE f.market = c.market AND f.symbol = c.symbol AND f.minute = c.open_time)"
        " ORDER BY c.open_time, c.market, c.symbol LIMIT %(n)s",
        {
            "estados": list(ESTADOS),
            "desde": desde,
            "markets": markets,
            "symbols": symbols,
            "minutes": minutes,
            "anterior": reglas.abre_en_el_cierre,
            "n": n,
        },
    ).fetchall()
    return [Vela(*row) for row in rows]


def leer_comprobacion(
    conn: psycopg.Connection, vela: Vela, reglas: Reglas = KUCOIN
) -> Comprobacion | None:
    """The check of the minute of ``vela`` from what the base holds (``contraste.comprobar``):
    the batch of its candle, the answers of its instrument and their batches, the intervals
    lost and the disconnections of its market that may reach it, and its trades."""
    m = vela.minute
    first = conn.execute(
        "SELECT batch_id, hasta, sha256 FROM market.feed_batches WHERE hasta >= %s"
        " ORDER BY hasta, batch_id LIMIT 1",
        (vela.recorded_at,),
    ).fetchone()
    if first is None:
        return None
    answers = conn.execute(
        "SELECT batch_id, interest_id, kind, desde, hasta FROM market.feed_coverage"
        " WHERE market = %s AND symbol = %s",
        (vela.market, vela.symbol),
    ).fetchall()
    cobertura = [Cobertura(*row) for row in answers]
    # an interval lost reaches the minute only if it ends from it on, so its batch's mark too
    batches = conn.execute(
        "SELECT batch_id, hasta, sha256, lost_from, lost_to FROM market.feed_batches"
        " WHERE batch_id = ANY(%s) OR (hasta >= %s AND lost_to >= %s AND lost_from < %s)",
        ([c.batch_id for c in cobertura], m, m, m + MINUTO + L),
    ).fetchall()
    lotes = [LoteEscrito(*first)] + [
        LoteEscrito(b, h, s, (lf, lt) if lf is not None else None) for b, h, s, lf, lt in batches
    ]
    found = corte(vela, lotes, cobertura)
    if found is None:
        return None
    cut = found.lote
    downs = conn.execute(
        "SELECT started_at, recibido, batch_id FROM market.feed_disconnections"
        " WHERE market = %s AND started_at < %s AND recibido >= %s AND batch_id <= %s",
        (vela.market, m + MINUTO + L, m, cut),
    ).fetchall()
    operaciones = operaciones_del_minuto(conn, vela.market, vela.symbol, m, cut)
    return comprobar(vela, lotes, cobertura, [tuple(d) for d in downs], operaciones, reglas)


def operaciones_del_minuto(
    conn: psycopg.Connection, market: str, symbol: str, m: datetime, cut: int
) -> list[tuple[int, Operacion]]:
    """The trades ``(batch_id, trade)`` of the batches up to ``cut`` that the check of the
    minute ``m`` needs: every one with its ``M`` in it, and every version of their
    sequences."""
    # Every trade of the minute (F5E3C2-14): those received from m - VENTANA, by batch (a row
    # received from it is in a batch whose mark is after it), and those received earlier,
    # which only an M more than VENTANA after the reading allows: the flag adelantada.
    since = m - VENTANA
    rows = conn.execute(
        "SELECT batch_id, market, symbol, kucoin_time, sequence, price, size, side, recibido,"
        " orden FROM market.feed_trades WHERE market = %s AND symbol = %s"
        " AND recibido >= %s AND batch_id <= %s AND batch_id >= (SELECT b.batch_id"
        " FROM market.feed_batches b WHERE b.hasta > %s ORDER BY b.hasta, b.batch_id LIMIT 1)",
        (market, symbol, since, cut, since),
    ).fetchall()
    rows += conn.execute(
        "SELECT batch_id, market, symbol, kucoin_time, sequence, price, size, side, recibido,"
        " orden FROM market.feed_trades WHERE market = %s AND symbol = %s"
        " AND adelantada AND batch_id <= %s",
        (market, symbol, cut),
    ).fetchall()
    # every version of the minute's sequences, of any minute (F5E3C2-15): one text per number
    start, end = _ns(m), _ns(m + MINUTO)
    sequences = sorted({row[4] for row in rows if start <= int(row[3]) < end})
    rows += conn.execute(
        "SELECT batch_id, market, symbol, kucoin_time, sequence, price, size, side, recibido,"
        " orden FROM market.feed_trades WHERE market = %s AND symbol = %s"
        " AND sequence = ANY(%s) AND batch_id <= %s",
        (market, symbol, sequences, cut),
    ).fetchall()
    unique = {(row[4], row[8], row[9]): row for row in rows}  # the key of a row
    return [(row[0], Operacion(*row[1:])) for row in unique.values()]


def _ns(moment: datetime) -> int:
    delta = moment - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def escribir_comprobacion(conn: psycopg.Connection, hecha: Comprobacion) -> str:
    """Write the check of a minute not left out: ``escrita``; ``igual`` if the base has the
    same row already (a commit not seen, or a restart); ``distinta`` if it has another one,
    which never happens with the same cut and is left as it is."""
    v, cut, r = hecha.vela, hecha.corte, hecha.resultado
    if r is None:
        raise ValueError("a minute left out (S29) has no row")
    row = (
        r.operaciones,
        r.open,
        r.high,
        r.low,
        r.close,
        r.volume,
        r.resultado,
        ",".join(r.motivos),
    )
    with conn.transaction():
        written = conn.execute(
            "INSERT INTO market.feed_rest_checks (market, symbol, minute, candle_recorded_at,"
            " candle_open, candle_high, candle_low, candle_close, candle_volume, corte_vela,"
            " corte_cobertura, corte_sha256, trades, feed_open, feed_high, feed_low,"
            " feed_close, feed_volume, resultado, motivos)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
            " %s, %s) ON CONFLICT DO NOTHING",
            (
                v.market,
                v.symbol,
                v.minute,
                v.recorded_at,
                v.open,
                v.high,
                v.low,
                v.close,
                v.volume,
                cut.corte_vela,
                cut.corte_cobertura,
                cut.sha256,
                *row,
            ),
        ).rowcount
        if written == 1:
            return "escrita"
        there = conn.execute(
            "SELECT trades, feed_open, feed_high, feed_low, feed_close, feed_volume, resultado,"
            " motivos FROM market.feed_rest_checks WHERE market = %s AND symbol = %s"
            " AND minute = %s",
            (v.market, v.symbol, v.minute),
        ).fetchone()
    return "igual" if there is not None and tuple(there) == row else "distinta"


# Each sign is looked up by its key, minute by minute (``LIMIT 1``). As anti joins, without the
# statistics of the tables PostgreSQL compares all the minutes of an instrument with each other: a
# minute of the recorder instead of a second.
POR_ACREDITAR: Final = (
    "SELECT DISTINCT a.market, a.symbol, m.minute"
    " FROM market.feed_coverage a"
    " LEFT JOIN market.feed_coverage z ON z.interest_id = a.interest_id AND z.kind = 'cerrada'"
    " CROSS JOIN LATERAL generate_series("
    "  date_trunc('minute', greatest(a.desde, %(desde)s)),"
    "  least(z.hasta, %(hasta)s) - interval '1 microsecond', interval '1 minute'"
    " ) AS m (minute)"
    " WHERE a.kind = 'abierta' AND m.minute + interval '1 minute' <= %(hasta)s"
    " AND (SELECT 1 FROM market.quiet_minutes q"
    "  WHERE q.market = a.market AND q.symbol = a.symbol AND q.minute = m.minute"
    "  LIMIT 1) IS NULL"
    " AND (SELECT 1 FROM market.candles c WHERE c.series = 'last'"
    "  AND c.market = a.market AND c.symbol = a.symbol AND c.open_time = m.minute"
    "  LIMIT 1) IS NULL"
    " AND (SELECT 1 FROM market.data_quality_minute q"
    "  WHERE q.market = a.market AND q.symbol = a.symbol AND q.channel = 'trade'"
    "  AND q.minute_start = m.minute AND q.messages > 0 LIMIT 1) IS NULL"
    " AND (SELECT 1 FROM market.ws_candles w WHERE w.market = a.market"
    "  AND w.symbol = a.symbol AND w.open_time = m.minute AND w.traded LIMIT 1) IS NULL"
    " AND (SELECT 1 FROM market.late_ws_candles w WHERE w.market = a.market"
    "  AND w.symbol = a.symbol AND w.open_time = m.minute AND w.volume > 0 LIMIT 1) IS NULL"
    " AND (SELECT 1 FROM market.trading_seen_late l WHERE l.market = a.market"
    "  AND l.symbol = a.symbol AND l.minute_start = m.minute LIMIT 1) IS NULL"
    " AND (SELECT 1 FROM unnest(%(markets)s::text[], %(symbols)s::text[],"
    "  %(minutes)s::timestamptz[]) AS f (market, symbol, minute)"
    "  WHERE f.market = a.market AND f.symbol = a.symbol AND f.minute = m.minute"
    "  LIMIT 1) IS NULL"
    " ORDER BY 1, 2, 3"
)


def por_acreditar(
    conn: psycopg.Connection, desde: datetime, hasta: datetime, fuera: frozenset[Minuto]
) -> list[Minuto]:
    """The minutes from ``desde`` that ended by ``hasta``, covered at some moment, that nothing
    explains (§7.6.4): without a REST candle, without a sign of a trade by any way, without their
    credit, and not in ``fuera`` (those that no list will credit)."""
    rows = conn.execute(
        POR_ACREDITAR,
        {
            "desde": desde,
            "hasta": hasta,
            "markets": [k[0] for k in fuera],
            "symbols": [k[1] for k in fuera],
            "minutes": [k[2] for k in fuera],
        },
    ).fetchall()
    return [(row[0], row[1], row[2]) for row in rows]


def acreditar(conn: psycopg.Connection, prueba: Prueba) -> dict[str, str]:
    """Write the minutes that a list credits, and what became of each one."""
    found = conn.execute("SELECT market.record_quiet(%s)", (Jsonb(prueba.pedido()),)).fetchone()
    said: dict[str, str] = found[0] if found is not None else {}
    return said
