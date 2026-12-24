"""The candles that the bridge looks at, read from the base (``02`` §7.4.3 and §7.5.17).

``kbot.puente.velas.Velas`` keeps what was read of an instrument and says what it lacks; this
module brings it, and nothing else: in a normal evaluation, the minute that has just closed.

**The states first, and then their rows.** Each statement sees what was committed when it began,
so a state that came with its row is never read without it. The other way round, a row may be read
whose state is still to come: the minute goes on missing and is asked for again.

**Both by the cut.** ``recorded_at`` is written before the commit, so a row of before the cut may
appear after it was read. Its minute was missing in that reading, whose record says so, and the
next one takes it."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, Final

import psycopg

from kbot.market.timeutil import MINUTE, floor_to
from kbot.puente.velas import EstadoMinuto, Velas
from kbot.strategies.recorded import CandleRow, Observation

OBSERVACIONES: Final = """
SELECT i.market, i.symbol, i.observed_at, i.multiplier
FROM market.instruments i
JOIN unnest(%(markets)s::text[], %(symbols)s::text[]) AS w(market, symbol) USING (market, symbol)
WHERE i.recorded_at <= %(corte)s
"""
# each run of minutes that a memory lacks, with the place of the memory
ESTADOS: Final = """
SELECT t.quien, s.*
FROM unnest(%(markets)s::text[], %(symbols)s::text[], %(desde)s::timestamptz[],
            %(hasta)s::timestamptz[], %(quien)s::int4[]) AS t(market, symbol, desde, hasta, quien)
CROSS JOIN LATERAL (
    SELECT m.minute_start, m.candle_state, m.recorded_at
    FROM market.minute_status m
    WHERE m.market = t.market AND m.symbol = t.symbol
      AND m.minute_start >= t.desde AND m.minute_start < t.hasta AND m.recorded_at <= %(corte)s
) AS s
"""
FILAS: Final = """
SELECT t.quien, s.*
FROM unnest(%(markets)s::text[], %(symbols)s::text[], %(desde)s::timestamptz[],
            %(hasta)s::timestamptz[], %(quien)s::int4[]) AS t(market, symbol, desde, hasta, quien)
CROSS JOIN LATERAL (
    SELECT c.open_time, c.open, c.high, c.low, c.close, c.volume, c.turnover, c.state, c.recorded_at
    FROM market.candles c
    WHERE c.series = 'last' AND c.market = t.market AND c.symbol = t.symbol
      AND c.open_time >= t.desde AND c.open_time < t.hasta AND c.recorded_at <= %(corte)s
) AS s
"""


def observar(conn: psycopg.Connection, memorias: Iterable[Velas], corte: datetime) -> list[Velas]:
    """The observations of the instruments of ``memorias`` visible in the cut. Those whose
    multiplier changed what they had: their memory is empty, and lacks everything again."""
    futuros = {(m.market, m.symbol): m for m in memorias if m.market != "SPOT"}
    vistas: defaultdict[tuple[str, str], list[Observation]] = defaultdict(list)
    if futuros:
        rows = conn.execute(
            OBSERVACIONES,
            {
                "markets": [market for market, _ in futuros],
                "symbols": [symbol for _, symbol in futuros],
                "corte": corte,
            },
        )
        for market, symbol, at, multiplier in rows:
            vistas[market, symbol].append(Observation(at, multiplier))
    return [memoria for par, memoria in futuros.items() if memoria.observar(vistas[par])]


def leer(conn: psycopg.Connection, memorias: Sequence[Velas], corte: datetime) -> None:
    """What ``memorias`` lack, up to the last minute closed in the cut."""
    hasta = floor_to(corte, MINUTE)
    tramos = [(n, *tramo) for n, m in enumerate(memorias) for tramo in m.faltantes(hasta)]
    pedido: dict[str, Any] = {
        "markets": [memorias[n].market for n, _, _ in tramos],
        "symbols": [memorias[n].symbol for n, _, _ in tramos],
        "desde": [desde for _, desde, _ in tramos],
        "hasta": [until for _, _, until in tramos],
        "quien": [n for n, _, _ in tramos],
        "corte": corte,
    }
    estados: list[list[EstadoMinuto]] = [[] for _ in memorias]
    filas: list[list[CandleRow]] = [[] for _ in memorias]
    if tramos:
        for n, *estado in conn.execute(ESTADOS, pedido):
            estados[n].append(EstadoMinuto(*estado))
        for n, *fila in conn.execute(FILAS, pedido):
            filas[n].append(CandleRow(*fila))
    for n, memoria in enumerate(memorias):
        memoria.leer(filas[n], estados[n], corte)


__all__ = ["leer", "observar"]
