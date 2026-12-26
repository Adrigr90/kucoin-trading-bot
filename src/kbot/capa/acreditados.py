"""The minutes credited as without trades (``02`` §7.6.4), as they were at a cut.

A credit is a row of ``market.quiet_minutes``, and it stops counting where a trade of its minute is
known: a trade of the feed, of a batch of the cut, or any other sign of one that was recorded by
its mark. Nobody writes that it stopped: the trade itself says it. So a cut of before the trade
goes on saying the same, and the first one that has it already says the other."""

from __future__ import annotations

from datetime import datetime
from typing import Final

import psycopg

from kbot.capa.alimento import Corte
from kbot.capa.captura import Par

# The same signs of a trade that ``market.record_quiet`` looks at (``0009``).
ACREDITADOS: Final = """
SELECT q.minute, q.recorded_at
FROM market.quiet_minutes q
CROSS JOIN LATERAL (
    SELECT extract(epoch FROM q.minute) * 1000000000 AS inicio,
           (extract(epoch FROM q.minute) + 60) * 1000000000 AS fin
) m
WHERE q.market = %(market)s AND q.symbol = %(symbol)s
  AND q.minute BETWEEN %(primero)s AND %(ultimo)s AND q.recorded_at <= %(hasta)s
  AND NOT EXISTS (
      SELECT 1 FROM market.feed_trades t
      WHERE t.market = q.market AND t.symbol = q.symbol AND t.batch_id <= %(lote)s
        AND t.recibido >= q.minute - interval '5 minutes'
        AND t.kucoin_time::numeric >= m.inicio AND t.kucoin_time::numeric < m.fin
  )
  AND NOT EXISTS (
      SELECT 1 FROM market.feed_trades t
      WHERE t.market = q.market AND t.symbol = q.symbol AND t.batch_id <= %(lote)s
        AND t.adelantada
        AND t.kucoin_time::numeric >= m.inicio AND t.kucoin_time::numeric < m.fin
  )
  AND NOT EXISTS (
      SELECT 1 FROM market.candles c
      WHERE c.series = 'last' AND c.market = q.market AND c.symbol = q.symbol
        AND c.open_time = q.minute AND c.volume > 0 AND c.recorded_at <= %(hasta)s
  )
  AND NOT EXISTS (
      SELECT 1 FROM market.ws_candles w
      WHERE w.market = q.market AND w.symbol = q.symbol AND w.open_time = q.minute
        AND w.traded AND w.recorded_at <= %(hasta)s
  )
  AND NOT EXISTS (
      SELECT 1 FROM market.late_ws_candles w
      WHERE w.market = q.market AND w.symbol = q.symbol AND w.open_time = q.minute
        AND w.volume > 0 AND w.recorded_at <= %(hasta)s
  )
  AND NOT EXISTS (
      SELECT 1 FROM market.trading_seen_late l
      WHERE l.market = q.market AND l.symbol = q.symbol AND l.minute_start = q.minute
        AND l.recorded_at <= %(hasta)s
  )
  AND NOT EXISTS (
      SELECT 1 FROM market.data_quality_minute d
      WHERE d.market = q.market AND d.symbol = q.symbol AND d.channel = 'trade'
        AND d.minute_start = q.minute AND d.messages > 0 AND d.recorded_at <= %(hasta)s
  )
ORDER BY q.minute
"""


def acreditados(
    conn: psycopg.Connection, par: Par, corte: Corte, primero: datetime, ultimo: datetime
) -> dict[datetime, datetime]:
    """The credited minutes of an instrument that start from ``primero`` to ``ultimo``, each with
    the moment from which it counts: that of its row, and never before."""
    given = {
        "market": par[0],
        "symbol": par[1],
        "lote": corte.lote,
        "hasta": corte.hasta,
        "primero": primero,
        "ultimo": ultimo,
    }
    return {row[0]: row[1] for row in conn.execute(ACREDITADOS, given).fetchall()}


__all__ = ["ACREDITADOS", "acreditados"]
