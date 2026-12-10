"""``T_max`` per family and version: the funding horizon (``02`` §6.11.6, F4E4-07 and -08).

The population is the Futures trades of the family, in the version calibrated, over its
universe and the development spans of its exploratory report, from the F3 backtest engine.
The duration of a trade is ``exit_minute - entry_minute + 60 s``, the minutes it occupies,
both counted. An exit forced by the end of a span (``liquidacion_fin_de_ventana``) is
censored: the trade would have lasted longer. The statistic is ``q_0.99`` of all of them,
spans together, rounded up to the hour; with fewer than 100 trades, or with the quantile on a
censored one, the family and version get no ``T_max``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Final

from tools.calibracion.estadisticos import CENSURADA, Sample, quantile

MINIMUM_TRADES: Final = 100
P99: Final = Fraction(99, 100)
HOUR: Final = 3600
FORCED: Final = "liquidacion_fin_de_ventana"
NATURAL: Final = frozenset({"stop", "objetivo", "invalidacion", "tiempo"})


@dataclass(frozen=True)
class Operacion:
    """What ``T_max`` needs of one ``kbot.backtest.position.Trade``."""

    market: str
    entry_minute: datetime
    exit_minute: datetime
    exit_reason: str


@dataclass(frozen=True)
class Horizonte:
    seconds: int | None
    reason: str | None
    trades: int
    censored: int


def duration(trade: Operacion) -> Sample:
    """Seconds the trade occupies, or ``CENSURADA`` if its exit was forced."""
    if trade.exit_reason == FORCED:
        return CENSURADA
    if trade.exit_reason not in NATURAL:
        raise ValueError(f"unknown exit reason: {trade.exit_reason!r}")
    seconds = (trade.exit_minute - trade.entry_minute + timedelta(minutes=1)).total_seconds()
    if seconds < 60 or seconds != int(seconds) or int(seconds) % 60:
        raise ValueError(f"not a duration in whole minutes from the entry: {trade!r}")
    return Fraction(int(seconds))


def t_max(trades: Iterable[Operacion]) -> Horizonte:
    """``q_0.99`` of the durations, rounded up to the hour; Futures trades only."""
    samples = []
    for trade in trades:
        if trade.market != "FUTURES":
            raise ValueError(f"T_max is measured on Futures trades only: {trade!r}")
        samples.append(duration(trade))
    censored = sum(1 for s in samples if s is CENSURADA)
    if len(samples) < MINIMUM_TRADES:
        return Horizonte(None, "menos_de_100_operaciones", len(samples), censored)
    q = quantile(samples, P99)
    if q.value is None:
        return Horizonte(None, q.reason, len(samples), censored)
    return Horizonte(math.ceil(q.value / HOUR) * HOUR, None, len(samples), censored)
