"""What the recorder of Kraken asks its own database (02 §7.10.7), besides what
``DatabaseSink`` does for both exchanges: the funding rates, each hour once and never changed."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

import psycopg

from kbot.ingest.sinks import DatabaseSink, Sink
from kbot.market import store
from kbot.market.reference import FundingRow
from kbot.market.reglas import KRAKEN

HORA = timedelta(hours=1)
# Each hour in which a contract was in the universe, from the one in which it came in to the one in
# which it left, that began before ``antes`` and has no settled rate. An evaluation is in force
# until the next one.
SIN_TASA = """
WITH evaluaciones AS (
    SELECT e.evaluated_at, lead(e.evaluated_at) OVER (ORDER BY e.evaluated_at) AS hasta
    FROM (SELECT DISTINCT u.evaluated_at FROM market.universe_snapshots AS u) AS e
)
SELECT DISTINCT u.symbol, h.hora
FROM evaluaciones AS e
JOIN market.universe_snapshots AS u
    ON u.evaluated_at = e.evaluated_at AND u.market = 'FUTURES' AND u.in_universe
CROSS JOIN LATERAL generate_series(
    date_trunc('hour', e.evaluated_at, 'UTC'),
    least(coalesce(e.hasta, %(antes)s), %(antes)s) - interval '1 microsecond',
    interval '1 hour'
) AS h (hora)
WHERE NOT EXISTS (
    SELECT 1 FROM market.funding_rates AS f
    WHERE f.market = 'FUTURES' AND f.symbol = u.symbol AND f.kind = 'liquidado'
        AND f.funding_time = h.hora
)
ORDER BY u.symbol, h.hora
"""


@dataclass(frozen=True)
class Distinta:
    """A rate that the base has with another value: it is told, and never changed."""

    symbol: str
    hora: datetime
    guardada: Decimal
    dada: Decimal


Tasas = dict[datetime, Decimal]


class Almacen(Sink, Protocol):
    def horas_sin_tasa(self, antes: datetime) -> dict[str, list[datetime]]: ...
    def tasas_guardadas(self, symbol: str, desde: datetime, hasta: datetime) -> Tasas: ...
    def escribe_tasas(self, rows: Iterable[FundingRow]) -> list[Distinta]: ...


class AlmacenDB(DatabaseSink):
    def __init__(self, conn: psycopg.Connection) -> None:
        super().__init__(conn, KRAKEN)

    def horas_sin_tasa(self, antes: datetime) -> dict[str, list[datetime]]:
        """The hours before the one that begins at ``antes`` without their rate, by contract."""
        missing: dict[str, list[datetime]] = {}
        for symbol, hour in self.conn.execute(SIN_TASA, {"antes": antes}).fetchall():
            missing.setdefault(symbol, []).append(hour)
        return missing

    def tasas_guardadas(self, symbol: str, desde: datetime, hasta: datetime) -> Tasas:
        rows = self.conn.execute(
            "SELECT funding_time, rate FROM market.funding_rates WHERE market = 'FUTURES'"
            " AND symbol = %s AND kind = 'liquidado' AND funding_time >= %s"
            " AND funding_time < %s",
            (symbol, desde, hasta),
        ).fetchall()
        return {row[0]: row[1] for row in rows}

    def escribe_tasas(self, rows: Iterable[FundingRow]) -> list[Distinta]:
        """Each settled rate by itself, once (KR9): the ones that were there with another value."""
        different = []
        for row in rows:
            store.write_funding(self.conn, [row])
            there = self.tasas_guardadas(row.symbol, row.funding_time, row.funding_time + HORA)
            if there[row.funding_time] != row.rate:
                different.append(
                    Distinta(row.symbol, row.funding_time, there[row.funding_time], row.rate)
                )
        return different
