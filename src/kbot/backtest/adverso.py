"""What the candles of Kraken do not show, and how its evaluation is read (``02`` §12.7).

* **The adverse bound** (§12.7.4): a candle of Kraken opens at the close of the one before, so the
  jump of the first trade of a minute is not seen. Each trade of the engine is valued again at the
  worst price of its minutes, of ``last`` and of ``mark``. The trades are the engine's, with the
  same ``r``: nothing here changes which ones there are.
* **The supposed funding** (§12.7.3), always against.
* **The reading** (§12.7.5), fixed before any result was seen.

Pure functions: no clock, no files, no network.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final

from kbot.backtest.execution import Costs, net_r
from kbot.backtest.position import ExitReason, Trade
from kbot.market.timeutil import MINUTE

FUNDING_HOUR: Final = Decimal("0.0000125")  # 0.01 % every 8 hours: supposed, not measured
MIN_TRADES: Final = 100
MIN_FOLDS: Final = 3
Z90: Final = 1.645
HOUR: Final = timedelta(hours=1)
WEEK: Final = timedelta(days=7)
# At a level or at a close: the bound leaves them as they are.
KEPT: Final = frozenset({ExitReason.TARGET, ExitReason.LIQUIDATION})


@dataclass(frozen=True, slots=True)
class Extremes:
    """The lowest and the highest price of a minute, in one of the two series."""

    low: float
    high: float


Series = Mapping[datetime, Extremes]


@dataclass(frozen=True, slots=True)
class Adverse:
    net_r: float
    entry_price: float
    exit_price: float
    without_mark: int  # of its minutes at the market, those without a candle of mark


def _worst(side: int, price: float, seen: Sequence[Extremes]) -> float:
    """The worst price of a purchase (``side`` 1) or of a sale (-1), never better than ``price``."""
    if side > 0:
        return max(price, *(e.high for e in seen))
    return min(price, *(e.low for e in seen))


def adverse(trade: Trade, base_net: float, last: Series, mark: Series, costs: Costs) -> Adverse:
    """``trade`` with its entry and its exit at the worst price seen in their minutes. ``base_net``
    is its net result with the same costs: the bound is never better."""
    d, missing = trade.direction, 0

    def at(minute: datetime, side: int, price: float) -> float:
        nonlocal missing
        seen = [last[minute]]
        if minute in mark:
            seen.append(mark[minute])
        else:
            missing += 1
        return _worst(side, price, seen)

    entry = at(trade.entry_minute, d, trade.entry_price)
    exit_ = trade.exit_price
    if trade.exit_reason not in KEPT:
        exit_ = at(trade.exit_minute, -d, exit_)
    net = net_r(d, costs.entry(d, entry), costs.exit(d, exit_), trade.r, costs.fee)
    return Adverse(min(base_net, net), entry, exit_, missing)


def hours(trade: Trade) -> int:
    """The hours begun between the entry and the end of the minute of the exit."""
    return -((trade.entry_minute - trade.exit_minute - MINUTE) // HOUR)


def funding_r(trade: Trade) -> float:
    """What the supposed funding takes from ``trade``, in R: always a cost."""
    return float(FUNDING_HOUR) * hours(trade) * trade.entry_fill / trade.r


def with_market(traded: int, eligible: int) -> bool:
    """Trades in at least 80 % of the eligible minutes, compared without rounding."""
    return eligible > 0 and 5 * traded >= 4 * eligible


def _week(moment: datetime) -> datetime:
    day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


@dataclass(frozen=True, slots=True)
class Weekly:
    """The sums of net R by UTC week, those without trades in zero."""

    weeks: int
    mean: float
    lower: float


def weekly(results: Iterable[tuple[datetime, float]], start: datetime, end: datetime) -> Weekly:
    """Over the weeks that ``[start, end)`` touches: the mean and the lower end of its interval of
    90 %, with the normal approximation."""
    first, sums = _week(start), dict[datetime, list[float]]()
    while first < end:
        sums[first] = []
        first += WEEK
    for moment, value in results:
        if not start <= moment < end:
            raise ValueError(f"{moment} is outside of the window")
        sums[_week(moment)].append(value)
    n = len(sums)
    if n < 2:
        raise ValueError("an interval needs two weeks")
    values = [math.fsum(v) for v in sums.values()]
    mean = math.fsum(values) / n
    deviation = math.sqrt(math.fsum((v - mean) ** 2 for v in values) / (n - 1))
    return Weekly(n, mean, mean - Z90 * deviation / math.sqrt(n))


class Reading(StrEnum):
    NOT_ENOUGH = "sin_datos_suficientes"
    NO = "no_merece_seguir"
    EXECUTION = "depende_de_la_ejecucion"
    UNSTABLE = "gana_sin_estabilidad"
    YES = "merece_seguir"


def reading(
    base: Sequence[float], bound: Sequence[float], folds: Sequence[Sequence[float]], lower: float
) -> Reading:
    """The table of §12.7.5. ``base`` and ``bound`` are the net R of the same trades; ``folds``,
    those of ``base`` in each fold; ``lower``, the lower end of the weekly interval."""
    if len(base) != len(bound) or sum(len(f) for f in folds) != len(base):
        raise ValueError("the base, the bound and the folds are of the same trades")
    if len(base) < MIN_TRADES:
        return Reading.NOT_ENOUGH
    if math.fsum(base) <= 0:
        return Reading.NO
    if math.fsum(bound) <= 0:
        return Reading.EXECUTION
    positive = sum(1 for f in folds if math.fsum(f) > 0)
    return Reading.YES if positive >= MIN_FOLDS and lower > 0 else Reading.UNSTABLE
