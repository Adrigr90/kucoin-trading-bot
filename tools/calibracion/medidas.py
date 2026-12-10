"""The samples and statistics of the measured parameters (``02`` §6.11.3 and §6.11.5).

All of it is exact (``Fraction``), and only the final value of an estimated parameter is
rounded, upwards to 6 decimals, by the caller (``estadisticos.round_up_6``).
"""

from __future__ import annotations

import itertools
import math
from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Final

from tools.calibracion.estadisticos import CENSURADA, Quantile, Sample, exact, quantile

P50: Final = Fraction(1, 2)
P99: Final = Fraction(99, 100)
P995: Final = Fraction(995, 1000)


# --- b_d: the basis between last and mark, per side ---------------------------------------


def basis(last_close: Fraction, mark_close: Fraction, direction: int) -> Fraction:
    """``d·(last - mark)/last`` with the two closes of the same minute (§6.11.5)."""
    if direction not in (1, -1):
        raise ValueError(f"direction must be 1 or -1: {direction}")
    if last_close <= 0:
        raise ValueError(f"last must be positive: {last_close}")
    return direction * (last_close - mark_close) / last_close


def b_d(samples: Iterable[Sample]) -> Quantile:
    """``max(0, q_0.995)``, or no value."""
    q = quantile(samples, P995)
    return q if q.value is None else Quantile(max(Fraction(0), q.value))


# --- the book: s_min, kappa and k_ATR ---------------------------------------------------


@dataclass(frozen=True)
class Level:
    price: Fraction
    size: Fraction  # base units


def level(entry: Sequence[str], multiplier: Fraction) -> Level:
    """One level as stored (``[price, size]`` texts), in base units."""
    if len(entry) != 2:
        raise ValueError(f"a level is [price, size]: {entry!r}")
    try:
        price, size = (exact(Decimal(text)) for text in entry)
    except (ArithmeticError, ValueError, TypeError) as error:
        raise ValueError(f"a level of texts that are not numbers: {entry!r}") from error
    if price <= 0 or size <= 0:
        raise ValueError(f"a level has a positive price and size: {entry!r}")
    return Level(price, size * multiplier)


def levels(raw: Sequence[Sequence[str]], multiplier: Fraction) -> tuple[Level, ...]:
    """The levels of one side as stored, in base units."""
    return tuple(level(entry, multiplier) for entry in raw)


class LazyLevels:
    """The levels of one side, each read from its texts only when it is reached: the walk
    for ``X_ref`` stops at the level that covers it, and the deeper ones of a 50-level book
    are never parsed. Each level read is checked as ``level`` does."""

    def __init__(self, raw: Sequence[Sequence[str]], multiplier: Fraction) -> None:
        self._raw = raw
        self._multiplier = multiplier
        self._read: list[Level] = []

    def __len__(self) -> int:
        return len(self._raw)

    def __getitem__(self, index: int) -> Level:
        if not 0 <= index < len(self._raw):
            raise IndexError(index)
        while len(self._read) <= index:
            self._read.append(level(self._raw[len(self._read)], self._multiplier))
        return self._read[index]

    def __iter__(self) -> Iterator[Level]:
        for index in range(len(self._raw)):
            yield self[index]


def _impact(side: Sequence[Level], quantity: Fraction, mid: Fraction) -> Fraction | None:
    """``|notional - best·X| / (X·mid)`` walking ``side`` for ``X``; ``None`` if it does not
    reach ``X``. The same formula as the gate's ``s_mod`` impact (§6.9.5), without rounding."""
    taken = notional = Fraction(0)
    for level in side:  # stops at the level that covers it: a lazy side reads no deeper
        take = min(level.size, quantity - taken)
        notional += take * level.price
        taken += take
        if taken >= quantity:
            break
    if taken < quantity:
        return None
    return abs(notional - side[0].price * quantity) / (quantity * mid)


def book_cost(bids: Sequence[Level], asks: Sequence[Level], capital: Fraction) -> Sample | None:
    """``c_t = max(spread/(2·mid), impact(X_ref)/mid)`` with the worse side, ``X_ref`` being
    ``capital/mid`` in base units (§6.11.5). ``CENSURADA`` if a side does not cover
    ``X_ref``; ``None`` if the book has no two sides or is crossed: then it is no sample."""
    if not bids or not asks or bids[0].price >= asks[0].price:
        return None
    mid = (bids[0].price + asks[0].price) / 2
    x_ref = capital / mid
    spread = (asks[0].price - bids[0].price) / (2 * mid)
    impacts = [_impact(side, x_ref, mid) for side in (bids, asks)]
    if any(impact is None for impact in impacts):
        return CENSURADA
    return max(spread, *(i for i in impacts if i is not None))


def s_min(costs: Iterable[Sample]) -> Quantile:
    """``q_0.99(c)``: the cost in the worst 1 % of the minutes, the censored ones worst."""
    return quantile(costs, P99)


def kappa(costs: Iterable[Sample]) -> Quantile:
    """``max(1, q_0.99(c)/q_0.5(c))``; no value if either quantile is missing or the median
    is 0."""
    items = list(costs)
    high, middle = quantile(items, P99), quantile(items, P50)
    for q in (high, middle):
        if q.value is None:
            return q
    if middle.value == 0:
        return Quantile(None, "mediana_cero")
    return Quantile(max(Fraction(1), high.value / middle.value))  # type: ignore[operator]


def atr_ratio(cost: Sample, atr: float, mid: Fraction) -> Sample | None:
    """``c_t/(ATR_t/mid)``, censored if ``c_t`` is; ``None`` (no sample) if ``ATR_t`` is 0."""
    atr_exact = exact(atr)
    if atr_exact < 0:
        raise ValueError(f"ATR cannot be negative: {atr}")
    if atr_exact == 0:
        return None
    if cost is CENSURADA:
        return CENSURADA
    return cost * mid / atr_exact  # type: ignore[operator]


def k_atr(ratios: Iterable[Sample]) -> Quantile:
    """``q_0.5`` of ``c_t/(ATR_t/mid)``."""
    return quantile(ratios, P50)


# --- g and g(tau) ---------------------------------------------------------------------


@dataclass(frozen=True)
class Vela:
    high: Fraction
    low: Fraction
    close: Fraction


def range_samples(
    candles: Sequence[Vela | None], excluded: Sequence[bool], k: int
) -> list[Fraction]:
    """The relative true range of each complete window ``[t, t+k)`` of a source (§6.11.5).

    ``candles[i]`` is the usable candle of minute ``i`` of the window, or ``None``;
    ``excluded[i]`` says that minute ``i`` is ``no_elegible``. A window counts when none of its
    ``k+1`` minutes (``t-1`` to ``t+k-1``) is excluded, and gives a sample when all of them have
    a candle: ``(max(H, C_{t-1}) - min(L, C_{t-1}))/min(L, C_{t-1})`` with the high and low of
    the ``k`` minutes. Sliding maxima and minima keep it linear in the number of minutes."""
    if k < 1 or len(candles) != len(excluded):
        raise ValueError("k >= 1 and one exclusion flag per minute")
    # Every price over one common denominator, as integers: the comparisons of the sliding
    # extremes are then between integers, and each sample is the same exact fraction.
    present = [c for c in candles if c is not None]
    scale = math.lcm(*(x.denominator for c in present for x in (c.high, c.low, c.close)))
    high = [0] * len(candles)
    low = [0] * len(candles)
    close = [0] * len(candles)
    for i, c in enumerate(candles):
        if c is not None:
            high[i] = c.high.numerator * (scale // c.high.denominator)
            low[i] = c.low.numerator * (scale // c.low.denominator)
            close[i] = c.close.numerator * (scale // c.close.denominator)
    samples: list[Fraction] = []
    highs: deque[int] = deque()
    lows: deque[int] = deque()
    run = 0  # consecutive minutes with a candle and not excluded, ending at i
    for i, candle in enumerate(candles):
        run = run + 1 if candle is not None and not excluded[i] else 0
        if candle is not None:
            while highs and high[highs[-1]] <= high[i]:
                highs.pop()
            highs.append(i)
            while lows and low[lows[-1]] >= low[i]:
                lows.pop()
            lows.append(i)
        start = i - k + 1  # the window [start, i]
        while highs and highs[0] < start:
            highs.popleft()
        while lows and lows[0] < start:
            lows.popleft()
        if start < 1 or run < k + 1:
            continue
        top = max(high[highs[0]], close[start - 1])
        bottom = min(low[lows[0]], close[start - 1])
        if bottom > 0:
            samples.append(Fraction(top - bottom, bottom))
    return samples


def larger_of_sources(per_source: Sequence[Quantile]) -> Quantile:
    """The larger of the sources' values; missing if any source lacks it (§6.11.5)."""
    for q in per_source:
        if q.value is None:
            return q
    return Quantile(max(q.value for q in per_source if q.value is not None))


# --- the metadata of a book's instant (F4E4-05) ------------------------------------------


def multiplier_at(
    published_at: datetime, observations: Sequence[tuple[datetime, Fraction]]
) -> Fraction | None:
    """The ``multiplier`` that reads a book published at ``published_at``, or ``None``.

    ``observations`` are ``(time, multiplier)``: the rows of ``market.instruments`` and the
    answer of the capture after C. The previous one is the last with a time before or equal to
    ``published_at``; the next, the first after it. The book reads with the previous one only
    if the next does not exist or has the same multiplier: else the change happened at an
    unknown instant between both, and the book is no sample (§6.11.3)."""
    ordered = sorted(observations, key=lambda o: o[0])
    for (time_a, mult_a), (time_b, mult_b) in itertools.pairwise(ordered):
        if time_a == time_b and mult_a != mult_b:
            raise ValueError(f"two observations at {time_a.isoformat()} disagree")
    previous = next_one = None
    for moment, multiplier in ordered:
        if moment <= published_at:
            previous = (moment, multiplier)
        else:
            next_one = (moment, multiplier)
            break
    if previous is None:
        return None
    if next_one is not None and next_one[1] != previous[1]:
        return None
    return previous[1]
