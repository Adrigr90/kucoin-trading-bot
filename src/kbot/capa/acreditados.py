"""The minutes credited as without trades (``02`` §7.6.4), as they were at a cut.

A credit is a row of ``market.quiet_minutes``, and it stops counting where a trade of its minute is
known: a trade of the feed, of a batch of the cut, or any other sign of one that was recorded by
its mark. Nobody writes that it stopped: the trade itself says when. So a cut of before the trade
goes on saying the same, and the first one that has it already says the other.

**What a later cut says of an earlier instant is what was said then:** each credit comes with its
two instants, and the engine asks for the one that it needs (``kbot.sim.marca.Acreditado``).

**What the owner declared empty is read like them** (§7.6.6), but only by the life of its position:
nobody has shown it, and nothing else may rest on it."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Final

from kbot.sim.marca import Acreditado

if TYPE_CHECKING:
    from kbot.capa.alimento import Lectura

# The same signs of a trade that ``market.record_quiet`` looks at (``0009``), each with when it was
# known. The trades of a minute are looked up around it by their reception, and the few that came
# more than five minutes before or after their time by their own indexes (``0008`` and ``0009``): a
# step reads this every second, and goes through no other trade. The bound of the two minutes, which
# ``q`` implies, is said in each table with a partition of each day: without it the plan opens the
# 45 that there are, and takes longer than all the rest of the step.
_FUENTE: Final = "market.quiet_minutes q"
ACREDITADOS: Final = """
SELECT q.minute, q.recorded_at, least(
    (
        SELECT min(t.recibido) FROM market.feed_trades t
        WHERE t.market = q.market AND t.symbol = q.symbol AND t.batch_id <= %(lote)s
          AND t.recibido BETWEEN q.minute - interval '5 minutes' AND q.minute + interval '6 minutes'
          AND t.kucoin_time::numeric >= m.inicio AND t.kucoin_time::numeric < m.fin
    ),
    (
        SELECT min(t.recibido) FROM market.feed_trades t
        WHERE t.market = q.market AND t.symbol = q.symbol AND t.batch_id <= %(lote)s
          AND t.adelantada
          AND t.kucoin_time::numeric >= m.inicio AND t.kucoin_time::numeric < m.fin
    ),
    (
        SELECT min(t.recibido) FROM market.feed_trades t
        WHERE t.market = q.market AND t.symbol = q.symbol AND t.batch_id <= %(lote)s
          AND t.kucoin_time::numeric
            < (extract(epoch FROM t.recibido - timestamptz '1970-01-01 00:00:00+00') - 300)
              * 1000000000
          AND t.kucoin_time::numeric >= m.inicio AND t.kucoin_time::numeric < m.fin
    ),
    (
        SELECT min(c.recorded_at) FROM market.candles c
        WHERE c.series = 'last' AND c.market = q.market AND c.symbol = q.symbol
          AND c.open_time = q.minute AND c.open_time BETWEEN %(primero)s AND %(ultimo)s
          AND c.volume > 0 AND c.recorded_at <= %(hasta)s
    ),
    (
        SELECT min(w.recorded_at) FROM market.ws_candles w
        WHERE w.market = q.market AND w.symbol = q.symbol AND w.open_time = q.minute
          AND w.open_time BETWEEN %(primero)s AND %(ultimo)s
          AND w.traded AND w.recorded_at <= %(hasta)s
    ),
    (
        SELECT min(w.recorded_at) FROM market.late_ws_candles w
        WHERE w.market = q.market AND w.symbol = q.symbol AND w.open_time = q.minute
          AND w.open_time BETWEEN %(primero)s AND %(ultimo)s
          AND w.volume > 0 AND w.recorded_at <= %(hasta)s
    ),
    (
        SELECT min(l.recorded_at) FROM market.trading_seen_late l
        WHERE l.market = q.market AND l.symbol = q.symbol AND l.minute_start = q.minute
          AND l.minute_start BETWEEN %(primero)s AND %(ultimo)s
          AND l.recorded_at <= %(hasta)s
    ),
    (
        SELECT min(d.recorded_at) FROM market.data_quality_minute d
        WHERE d.market = q.market AND d.symbol = q.symbol AND d.channel = 'trade'
          AND d.minute_start = q.minute AND d.minute_start BETWEEN %(primero)s AND %(ultimo)s
          AND d.messages > 0 AND d.recorded_at <= %(hasta)s
    )
)
FROM market.quiet_minutes q
CROSS JOIN LATERAL (
    SELECT extract(epoch FROM q.minute) * 1000000000 AS inicio,
           (extract(epoch FROM q.minute) + 60) * 1000000000 AS fin
) m
WHERE q.market = %(market)s AND q.symbol = %(symbol)s
  AND q.minute BETWEEN %(primero)s AND %(ultimo)s AND q.recorded_at <= %(hasta)s
ORDER BY q.minute
"""
DECLARADOS: Final = ACREDITADOS.replace(
    _FUENTE,
    """(
    SELECT %(market)s::text AS market, %(symbol)s::text AS symbol, d.moment AS minute,
           d.recorded_at
    FROM trading.declared_inputs d
    WHERE d.position_id = %(posicion)s AND d.kind = 'minuto_vacio'
) q""",
)


def creditos(
    lectura: Lectura, primero: datetime, ultimo: datetime, posicion: str | None = None
) -> tuple[Acreditado, ...]:
    """The credits recorded by the cut of the minutes of an instrument that start from ``primero``
    to ``ultimo``, each with the first trade of its minute known by the cut; and what the owner
    declared of ``posicion``."""
    rows = lectura.rows(ACREDITADOS, primero=primero, ultimo=ultimo)
    found = [Acreditado(*row) for row in rows]
    if posicion is not None:
        rows = lectura.rows(DECLARADOS, primero=primero, ultimo=ultimo, posicion=posicion)
        found += [Acreditado(*row, declarado=True) for row in rows]
    return tuple(found)


def acreditados(lectura: Lectura, primero: datetime, ultimo: datetime) -> dict[datetime, datetime]:
    """The credited minutes of the cut, each with the moment from which it counts: that of its
    row, and never before."""
    hasta = lectura.given["hasta"]
    return {x.minuto: x.desde for x in creditos(lectura, primero, ultimo) if x.vale(hasta)}


__all__ = ["ACREDITADOS", "DECLARADOS", "acreditados", "creditos"]
