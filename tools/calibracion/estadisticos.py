"""The common statistics of the risk calibration (``02`` §6.11.4, F4E4-03 and F4E4-06).

* **Exact quotients:** every ratio is a ``fractions.Fraction``. Prices and quantities come in
  as ``Decimal`` from their text and the ATR as a binary ``float``; both pass to ``Fraction``
  without loss. Nothing here depends on a ``decimal`` context.
* **The quantile** of ``n`` ordered samples is ``x_(ceil(p·n))``, one of them, never
  interpolated. A censored observation is worse than every measured one: it sorts as
  ``+inf``, and a quantile that falls on one does not exist.
* **One rounding, at the end, only for estimated parameters:** upwards to 6 decimals.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from typing import Final


class _Censored:
    """An observation known only to be worse than every measured one (+inf)."""

    _instance: _Censored | None = None

    def __new__(cls) -> _Censored:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "CENSURADA"


CENSURADA: Final = _Censored()

Sample = Fraction | _Censored


@dataclass(frozen=True)
class Quantile:
    """A quantile, or why it does not exist (``value`` is then ``None``)."""

    value: Fraction | None
    reason: str | None = None


def exact(value: Decimal | float | int) -> Fraction:
    """``value`` as a ``Fraction`` without any loss: a float keeps its binary value."""
    kind = type(value)
    if kind is Decimal or kind is float:  # the common cases, without the abstract checks
        if not value.is_finite() if kind is Decimal else not math.isfinite(value):  # type: ignore[union-attr, arg-type]
            raise ValueError(f"not a finite number: {value}")
        return Fraction(*value.as_integer_ratio())
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError(f"not a finite number: {value}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"not a finite number: {value}")
    return Fraction(value)


def exact_sorted(values: list[Fraction]) -> list[Fraction]:
    """``sorted(values)``, exact, without comparing every pair of fractions: first by their
    float, which never inverts two values (correct rounding is monotonic, so ``a < b`` gives
    ``float(a) <= float(b)``), then exactly inside each run of equal floats."""
    keyed = sorted(zip(map(float, values), range(len(values)), strict=True))
    out: list[Fraction] = []
    start = 0
    while start < len(keyed):
        end = start + 1
        while end < len(keyed) and keyed[end][0] == keyed[start][0]:
            end += 1
        run = [values[i] for _, i in keyed[start:end]]
        out.extend(sorted(run) if len(run) > 1 else run)
        start = end
    return out


def quantile(samples: Iterable[Sample], p: Fraction) -> Quantile:
    """``q_p = x_(ceil(p·n))`` with censored samples as ``+inf`` (§6.11.4)."""
    if not 0 < p <= 1:
        raise ValueError(f"p out of (0, 1]: {p}")
    items = list(samples)
    measured = exact_sorted([s for s in items if isinstance(s, Fraction)])
    if len(measured) + sum(1 for s in items if s is CENSURADA) != len(items):
        raise TypeError("a sample is a Fraction or CENSURADA")
    n = len(items)
    if n == 0:
        return Quantile(None, "sin_muestras")
    rank = math.ceil(p * n)
    if rank > len(measured):
        return Quantile(None, "cuantil_en_censurada")
    return Quantile(measured[rank - 1])


def round_up_6(value: Fraction) -> Decimal:
    """``ceil(x·10^6)/10^6``, exact: a stress parameter never goes down by rounding."""
    units = math.ceil(value * 10**6)
    return Decimal(f"{units}E-6")


def true_range(high: Fraction, low: Fraction, previous_close: Fraction) -> Fraction | None:
    """``(max(H, C_prev) - min(L, C_prev)) / min(L, C_prev)``; ``None`` if undefined."""
    bottom = min(low, previous_close)
    if bottom <= 0:
        return None
    return (max(high, previous_close) - bottom) / bottom


MINIMUM_COVERAGE: Final = Fraction(80, 100)


@dataclass(frozen=True)
class Coverage:
    """Samples over population; ``None`` ratio when the population is empty (not applicable)."""

    samples: int
    population: int

    def __post_init__(self) -> None:
        if not 0 <= self.samples <= self.population:
            raise ValueError(f"samples {self.samples} out of [0, {self.population}]")

    @property
    def ratio(self) -> Fraction | None:
        return Fraction(self.samples, self.population) if self.population else None

    @property
    def enough(self) -> bool:
        ratio = self.ratio
        return ratio is not None and ratio >= MINIMUM_COVERAGE


class Minuto(Enum):
    """What one minute of a source window gives (§6.11.4, F4E4-04)."""

    MUESTRA = "muestra"  # in the population, with its sample
    SIN_MUESTRA = "sin_muestra"  # in the population without one: unknown, absent, not downloaded
    NO_ELEGIBLE = "no_elegible"  # out of the population, by independent evidence


def coverage_of_minutes(states: Sequence[Minuto]) -> Coverage:
    """Population: the minutes of the window except the ``no_elegible`` ones."""
    population = sum(1 for s in states if s is not Minuto.NO_ELEGIBLE)
    return Coverage(sum(1 for s in states if s is Minuto.MUESTRA), population)


def coverage_of_windows(states: Sequence[Minuto], k: int) -> Coverage:
    """The moving windows ``[t, t+k)`` with ``t-1`` and ``t+k-1`` in the source window: each is
    in the population unless one of its ``k+1`` minutes is ``no_elegible``, and a sample if all
    of them are. ``k = 1`` is the pair ``(t-1, t)`` of ``g`` and of ``g(τ)`` at 60 s."""
    if k < 1:
        raise ValueError(f"k must be >= 1: {k}")
    missing = [0]
    excluded = [0]
    for state in states:
        missing.append(missing[-1] + (state is Minuto.SIN_MUESTRA))
        excluded.append(excluded[-1] + (state is Minuto.NO_ELEGIBLE))
    samples = population = 0
    for t in range(1, len(states) - k + 1):
        if excluded[t + k] - excluded[t - 1]:
            continue
        population += 1
        samples += not (missing[t + k] - missing[t - 1])
    return Coverage(samples, population)
