"""The reference price of an instrument, from the live feed (``02`` §7.4.4 and §7.5.17): the last
released last, the one the supervisor of a stop sees (§7.2.2 and §7.2.3).

**The cut is a batch,** the last one known: everything else is read up to it, so its number is all
that a replay needs. The state is the one at its mark, and what came later does not exist.

**Only what an open coverage holds.** A gap of the channel counts while the coverage began before
its reconnection, and until every one of its minutes has its candle the coverage gives no
reference. After it, only the operations from the end of the minute of the reconnection count: an
older one may not have been the last. The supervisor would keep its last price of before the gap;
a new entry does not use it.

**The mark holds the futures back.** Nothing is released beyond the progress of the channels that
a position of the instrument would need (§7.2.3): the last, and in Futures the mark too."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

import psycopg

from kbot.capa.acreditados import creditos
from kbot.capa.captura import Par
from kbot.capa.mercado import EPOCA, MINUTO, _positivo
from kbot.puente.senales import Referencia
from kbot.sim.marca import CanalPeriodico, CanalSucesos, Hueco, marca, t_lib

# the farthest that a time of KuCoin runs ahead of its reception (§7.3.13): a row beyond it is
# ``adelantada``, and has its own index
VENTANA: Final = timedelta(minutes=5)
MICRO: Final = timedelta(microseconds=1)

LOTE: Final = """
SELECT b.batch_id, b.hasta
FROM market.feed_batches b
WHERE b.recorded_at <= %(at)s
ORDER BY b.batch_id DESC
LIMIT 1
"""
COBERTURAS: Final = """
SELECT a.desde
FROM market.feed_coverage a
WHERE a.kind = 'abierta' AND a.market = %(market)s AND a.symbol = %(symbol)s
  AND a.batch_id <= %(lote)s
  AND NOT EXISTS (
      SELECT 1 FROM market.feed_coverage c
      WHERE c.interest_id = a.interest_id AND c.kind = 'cerrada' AND c.batch_id <= %(lote)s
  )
ORDER BY a.desde
"""
# The gaps of the connection from the last one that began before ``desde``: the ones before it
# were over by then. Its reconnection is the first proof of life after it was known.
DESCONEXIONES: Final = """
SELECT d.started_at, d.recibido, (
    SELECT p.recibido FROM market.feed_proofs p
    WHERE p.market = d.market AND p.segundo >= date_trunc('second', d.recibido, 'UTC')
      AND p.recibido > d.recibido AND p.batch_id <= %(lote)s
    ORDER BY p.segundo
    LIMIT 1
)
FROM market.feed_disconnections d
WHERE d.market = %(market)s AND d.batch_id <= %(lote)s
  AND d.started_at >= coalesce((
      SELECT max(e.started_at) FROM market.feed_disconnections e
      WHERE e.market = %(market)s AND e.batch_id <= %(lote)s AND e.started_at <= %(desde)s
  ), '-infinity')
"""
# What the recorder lost, stopped or without its base (§7.3.6): it is known from its start,
# because no batch goes beyond it.
PERDIDOS: Final = """
SELECT coalesce((
    SELECT p.recibido FROM market.feed_proofs p
    WHERE p.market = %(market)s AND p.segundo <= b.lost_from AND p.recibido <= b.lost_from
      AND p.batch_id <= %(lote)s
    ORDER BY p.segundo DESC
    LIMIT 1
), b.lost_from), b.lost_from, (
    SELECT p.recibido FROM market.feed_proofs p
    WHERE p.market = %(market)s AND p.segundo >= date_trunc('second', b.lost_to, 'UTC')
      AND p.recibido >= b.lost_to AND p.batch_id <= %(lote)s
    ORDER BY p.segundo
    LIMIT 1
)
FROM market.feed_batches b
WHERE b.batch_id <= %(lote)s AND b.lost_from IS NOT NULL
  AND b.lost_to >= coalesce((
      SELECT max(e.lost_to) FROM market.feed_batches e
      WHERE e.batch_id <= %(lote)s AND e.lost_from IS NOT NULL AND e.lost_to <= %(desde)s
  ), '-infinity')
"""
VELAS: Final = """
SELECT c.open_time, c.recorded_at
FROM market.candles c
WHERE c.series = 'last' AND c.market = %(market)s AND c.symbol = %(symbol)s
  AND c.open_time BETWEEN %(primero)s AND %(ultimo)s AND c.recorded_at <= %(hasta)s
ORDER BY c.open_time
"""
# The proofs of life from the last one received by ``antes`` to ``fin``.
PRUEBAS: Final = """
SELECT p.recibido
FROM market.feed_proofs p
WHERE p.market = %(market)s AND p.batch_id <= %(lote)s
  AND p.segundo <= %(fin)s AND p.recibido <= %(fin)s
  AND p.segundo >= coalesce((
      SELECT q.segundo FROM market.feed_proofs q
      WHERE q.market = %(market)s AND q.batch_id <= %(lote)s
        AND q.segundo <= %(antes)s AND q.recibido <= %(antes)s
      ORDER BY q.segundo DESC
      LIMIT 1
  ), '-infinity')
ORDER BY p.segundo
"""
# The progress of the marks is the greatest time received so far, and not that of the last one: a
# mark can come any time after its own. So, of those received by ``antes``, the one with it; and
# every one received later, to ``fin``.
MARKS: Final = """
(
    SELECT n.kucoin_time, n.recibido
    FROM market.feed_marks n
    WHERE n.symbol = %(symbol)s AND n.batch_id <= %(lote)s
      AND n.recibido BETWEEN %(desde)s AND %(antes)s
    ORDER BY n.kucoin_time::numeric DESC, n.recibido DESC
    LIMIT 1
)
UNION ALL
SELECT m.kucoin_time, m.recibido
FROM market.feed_marks m
WHERE m.symbol = %(symbol)s AND m.batch_id <= %(lote)s
  AND m.recibido > %(antes)s AND m.recibido <= %(fin)s
ORDER BY recibido
"""
# The last operation received among those released.
ULTIMA: Final = """
SELECT t.recibido, t.kucoin_time
FROM market.feed_trades t
WHERE t.market = %(market)s AND t.symbol = %(symbol)s AND t.batch_id <= %(lote)s
  AND t.recibido BETWEEN %(inicio)s AND %(hasta)s
  AND t.kucoin_time::numeric BETWEEN %(suelo)s AND %(techo)s
ORDER BY t.recibido DESC
LIMIT 1
"""
# The last one of the channel: by its time, in whole microseconds, and its sequence; the first
# time it was received. Whatever has a later time than that of ULTIMA came after ``inicio``, or
# far ahead of its own time.
OPERACION: Final = """
SELECT t.price, t.kucoin_time, t.recibido
FROM (
    SELECT r.price, r.kucoin_time, r.sequence, r.recibido, r.orden
    FROM market.feed_trades r
    WHERE r.market = %(market)s AND r.symbol = %(symbol)s AND r.batch_id <= %(lote)s
      AND r.recibido BETWEEN %(inicio)s AND %(fin)s
    UNION ALL
    SELECT a.price, a.kucoin_time, a.sequence, a.recibido, a.orden
    FROM market.feed_trades a
    WHERE a.market = %(market)s AND a.symbol = %(symbol)s AND a.batch_id <= %(lote)s
      AND a.adelantada AND a.recibido BETWEEN %(desde)s AND %(hasta)s
) t
WHERE t.kucoin_time::numeric BETWEEN %(suelo)s AND %(techo)s
ORDER BY div(t.kucoin_time::numeric, 1000) DESC, t.sequence::numeric DESC, t.recibido, t.orden
LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class Corte:
    """The last batch known, and its mark: every row received before it is written."""

    lote: int
    hasta: datetime


def corte(conn: psycopg.Connection, at: datetime) -> Corte | None:
    """The batch that an evaluation of ``at`` reads the feed with; None without any."""
    found = conn.execute(LOTE, {"at": at}).fetchone()
    return None if found is None else Corte(*found)


class Lectura:
    """The queries of one instrument, all up to the same batch."""

    def __init__(self, conn: psycopg.Connection, corte: Corte, par: Par) -> None:
        self.conn = conn
        self.par = par
        self.given = {
            "market": par[0], "symbol": par[1], "lote": corte.lote, "hasta": corte.hasta,
        }  # fmt: skip

    def rows(self, sql: str, **more: Any) -> list[tuple[Any, ...]]:
        return self.conn.execute(sql, {**self.given, **more}).fetchall()

    def row(self, sql: str, **more: Any) -> tuple[Any, ...] | None:
        found = self.rows(sql, **more)
        return found[0] if found else None


def unidos(
    huecos: Sequence[tuple[datetime, datetime, datetime | None]],
) -> list[tuple[datetime, datetime, datetime | None]]:
    """The gaps (a, d, r) one after the other: those that overlap are one, known when the first
    of them and over when the last."""
    done: list[tuple[datetime, datetime, datetime | None]] = []
    for a, d, r in sorted(huecos, key=lambda h: h[0]):
        if done and (done[-1][2] is None or a < done[-1][2]):
            first, known, over = done[-1]
            last = None if over is None or r is None else max(over, r)
            done[-1] = (first, min(known, d), last)
        else:
            done.append((a, d, r))
    return done


def huecos(
    lectura: Lectura, desde: datetime, L: timedelta, posicion: str | None = None
) -> tuple[Hueco, ...]:
    """The gaps of the channel of the last that reach beyond ``desde``, with the candles and the
    credits known, and what was declared of ``posicion``."""
    found = lectura.rows(DESCONEXIONES, desde=desde) + lectura.rows(PERDIDOS, desde=desde)
    gaps = []
    for a, d, r in unidos([(a, d, r) for a, d, r in found]):
        if r is not None and r <= desde:
            continue
        primero, ultimo = Hueco(a, d, r).minutos(L)
        if ultimo is None:
            gaps.append(Hueco(a, d, r))
            continue
        velas = tuple(lectura.rows(VELAS, primero=primero, ultimo=ultimo))
        credited = creditos(lectura, primero, ultimo, posicion)
        gaps.append(Hueco(a, d, r, velas, credited))  # type: ignore[arg-type]
    return tuple(gaps)


def _marks(
    lectura: Lectura, desde: datetime, antes: datetime, fin: datetime
) -> tuple[tuple[datetime, datetime], ...]:
    return tuple(
        (EPOCA + timedelta(milliseconds=int(time)), recibido)
        for time, recibido in lectura.rows(MARKS, desde=desde, antes=antes, fin=fin)
    )


def _nanos(t: datetime) -> int:
    return (t - EPOCA) // MICRO * 1000


def referencia(
    conn: psycopg.Connection, corte: Corte, par: Par, L: timedelta, V: timedelta
) -> tuple[Referencia | None, str | None]:
    """The reference price at the mark of the batch, or why there is none."""
    lectura, h = Lectura(conn, corte, par), corte.hasta
    inicios = [desde for (desde,) in lectura.rows(COBERTURAS)]
    if not inicios:
        return None, "sin_cobertura"
    gaps = huecos(lectura, inicios[0], L)
    abiertos = [g for g in gaps if not g.resuelto(h, L)]
    desde = next((i for i in inicios if all(g.r is not None and g.r <= i for g in abiertos)), None)
    if desde is None:
        return None, "hueco"
    gaps = tuple(g for g in gaps if g.r is not None and g.r > desde)

    def canales(antes: datetime, fin: datetime) -> tuple[CanalSucesos | CanalPeriodico, ...]:
        """The channels, right at any instant from ``antes`` to ``fin``."""
        pruebas = tuple(p for (p,) in lectura.rows(PRUEBAS, antes=antes, fin=fin))
        last = CanalSucesos("last", pruebas, gaps)
        if par[0] == "SPOT":
            return (last,)
        return last, CanalPeriodico("mark", _marks(lectura, desde, antes, fin))

    W = marca(canales(h, h), h, L, V)
    if W is None:
        return None, "sin_progreso"
    # from the end of the minute of the last reconnection
    suelo = max((g.r.replace(second=0, microsecond=0) + MINUTO for g in gaps if g.r), default=None)
    limites = {"suelo": 0 if suelo is None else _nanos(suelo), "techo": _nanos(W) + 999}
    inicio = desde if suelo is None else max(desde, suelo - VENTANA)
    ultima = lectura.row(ULTIMA, inicio=inicio, **limites)
    if ultima is None:
        fin = inicio  # only one far ahead of its time may be left
    else:
        fin = ultima[0]
        inicio = max(inicio, EPOCA + int(ultima[1]) // 1000 * MICRO - VENTANA)
    found = lectura.row(OPERACION, desde=desde, inicio=inicio, fin=fin, **limites)
    if found is None:
        return None, "sin_operaciones"
    precio, tau, recibido = _positivo(found[0]), EPOCA + int(found[1]) // 1000 * MICRO, found[2]
    if precio is None:
        return None, "precio_invalido"
    # its release: near its reception, or once its channels reached it
    for limite in (min(h, max(recibido, tau + L) + V), h):
        liberada = t_lib(tau, recibido, canales(recibido, limite), L, V)
        if liberada is not None and liberada <= limite:
            return Referencia(precio, tau, liberada), None
    raise RuntimeError(f"{par[1]}: an operation up to the progress of its channels is released")


__all__ = ["VENTANA", "Corte", "Lectura", "corte", "huecos", "referencia", "unidos"]
