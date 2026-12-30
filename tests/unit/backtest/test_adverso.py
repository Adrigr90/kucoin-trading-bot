"""The adverse scenario, the supposed funding and the reading of F5-K3 (02 §12.7, KE2 to KE5)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from kbot.backtest.adverso import (
    BLOCKS,
    Extremes,
    Reading,
    adverse,
    funding_r,
    hours,
    reading,
    stability,
    weekly,
    with_market,
)
from kbot.backtest.execution import Costs, net_r
from kbot.backtest.position import ExitReason, Trade
from kbot.strategies.rules import LONG, SHORT

T0 = datetime(2025, 6, 2, tzinfo=UTC)  # a Monday
MINUTE = timedelta(minutes=1)
COSTS = Costs(Decimal("0.0005"), Decimal("0.0005"))
AT_THE_MARKET = tuple(r for r in ExitReason if r is not ExitReason.TARGET)


def trade(d: int, reason: ExitReason, entry: float, exit_: float, lasts: int = 90) -> Trade:
    r, out = 5.0, T0 + lasts * MINUTE
    ins, outs = COSTS.entry(d, entry), COSTS.exit(d, exit_)
    return Trade(
        family="tendencia", market="FUTURES", symbol="PFXBTUSD", timeframe="1h", direction=d,
        signal_open=T0, signal_end=T0, signal_at=T0, decision_at=T0, entry_minute=T0,
        entry_known_at=T0, entry_price=entry, entry_fill=ins, initial_stop=entry - d * r,
        target=None, r=r, stop_changes=(), exit_reason=reason, exit_minute=out, exit_price=exit_,
        exit_fill=outs, exit_known_at=out, gross_r=d * (exit_ - entry) / r,
        net_r=net_r(d, ins, outs, r, COSTS.fee), decision_provenance=(), result_provenance=(),
        decision_rest_only=(0, 0), result_rest_only=(0, 0), ideal_open=None,
    )  # fmt: skip


def side(d: int, far: float, near: float) -> Extremes:
    """The candle whose price against a purchase (d = 1) or a sale (-1) is ``far``."""
    return Extremes(min(far, near), max(far, near))


@pytest.mark.parametrize("d", [LONG, SHORT])
@pytest.mark.parametrize("reason", list(ExitReason))
@pytest.mark.parametrize("jumps", ["entrada", "salida", "las dos"])
def test_the_scenario_by_hand(d: int, reason: ExitReason, jumps: str) -> None:
    """In at 100; out at 100 - 5d. A jump of 2 against, in the entry, in the exit or in both."""
    given_, out = trade(d, reason, 100.0, 100.0 - 5 * d), T0 + 90 * MINUTE
    first = 100.0 + (2 * d if jumps != "salida" else 0)
    second = 100.0 - 5 * d - (2 * d if jumps != "entrada" else 0)
    last = {T0: side(d, first, 100.0), out: side(-d, second, 100.0 - 5 * d)}
    found = adverse(given_, given_.net_r, last, last, COSTS)
    assert found.entry_price == first, "KE2: the entry"
    kept = reason is ExitReason.TARGET
    assert found.exit_price == (given_.exit_price if kept else second), "KE2: the exit"
    assert found.without_mark == 0


@pytest.mark.parametrize("d", [LONG, SHORT])
def test_a_minute_without_trades_looks_at_mark(d: int) -> None:
    given_, out = trade(d, ExitReason.TIME, 100.0, 101.0), T0 + 90 * MINUTE
    last = {T0: Extremes(100.0, 100.0), out: Extremes(101.0, 101.0)}
    mark = {T0: side(d, 100.0 + 3 * d, 100.0), out: side(-d, 101.0 - 4 * d, 101.0)}
    found = adverse(given_, given_.net_r, last, mark, COSTS)
    assert (found.entry_price, found.exit_price) == (100.0 + 3 * d, 101.0 - 4 * d)
    del mark[out]
    found = adverse(given_, given_.net_r, last, mark, COSTS)
    assert (found.entry_price, found.exit_price) == (100.0 + 3 * d, 101.0), "only last"
    assert found.without_mark == 1, "a minute without mark is counted"


prices = st.integers(50, 200)
candles = st.tuples(prices, prices).map(lambda p: Extremes(float(min(p)), float(max(p))))


def reference(t: Trade, last: list[Extremes], mark: list[Extremes | None]) -> Fraction:
    """§12.7.4 with exact fractions, written apart."""
    f, s, d = Fraction(COSTS.fee), Fraction(COSTS.slippage), t.direction
    paid = [Fraction(t.entry_price), Fraction(t.exit_price)]
    for i, buys in enumerate((d == LONG, d == SHORT)):
        if i == 1 and t.exit_reason not in AT_THE_MARKET:
            continue
        for candle in (last[i], mark[i]):
            if candle is not None:
                seen = Fraction(candle.high if buys else candle.low)
                paid[i] = max(paid[i], seen) if buys else min(paid[i], seen)
    ins, out = paid[0] * (1 + d * s), paid[1] * (1 - d * s)
    return (d * (out - ins) - f * (ins + out)) / Fraction(t.r)


@given(
    st.sampled_from([LONG, SHORT]), st.sampled_from(list(ExitReason)), prices, prices,
    st.lists(candles, min_size=2, max_size=2),
    st.lists(st.none() | candles, min_size=2, max_size=2),
)  # fmt: skip
def test_the_scenario_is_the_reference_and_never_better(
    d: int, reason: ExitReason, entry: int, exit_: int,
    last: list[Extremes], mark: list[Extremes | None],
) -> None:  # fmt: skip
    t = trade(d, reason, float(entry), float(exit_))
    minutes = (t.entry_minute, t.exit_minute)
    found = adverse(
        t,
        t.net_r,
        dict(zip(minutes, last, strict=True)),
        {m: c for m, c in zip(minutes, mark, strict=True) if c is not None},
        COSTS,
    )
    assert found.net_r <= t.net_r, "KE2"
    assert found.net_r == pytest.approx(float(reference(t, last, mark)), abs=1e-9)
    still = {T0: Extremes(entry, entry), t.exit_minute: Extremes(exit_, exit_)}
    assert adverse(t, t.net_r, still, still, COSTS).net_r == t.net_r, "KE3"


def test_the_scenario_does_not_bound_the_execution() -> None:
    """F5K3-01: a book that is not empty asks 100.4, and no candle says it."""
    t = trade(LONG, ExitReason.TIME, 100.0, 100.3)
    flat = {T0: Extremes(100.0, 100.0), t.exit_minute: Extremes(100.3, 100.3)}
    found = adverse(t, t.net_r, flat, flat, COSTS)
    assert found.net_r == t.net_r > 0
    paid = net_r(LONG, COSTS.entry(LONG, 100.4), t.exit_fill, t.r, COSTS.fee)
    assert paid < 0 < found.net_r, "the execution may be worse than the scenario"


@pytest.mark.parametrize(("lasts", "begun"), [(0, 1), (59, 1), (60, 2), (119, 2), (120, 3)])
def test_the_funding_counts_the_hours_begun(lasts: int, begun: int) -> None:
    t = trade(LONG, ExitReason.TIME, 100.0, 101.0, lasts)
    assert hours(t) == begun
    assert funding_r(t) == pytest.approx(0.0000125 * begun * t.entry_fill / 5.0)
    assert funding_r(replace(t, direction=SHORT)) > 0, "always against"


@pytest.mark.parametrize(
    ("traded", "eligible", "is_"), [(80, 100, True), (79, 100, False), (4, 5, True), (0, 0, False)]
)
def test_with_market(traded: int, eligible: int, is_: bool) -> None:
    assert with_market(traded, eligible) is is_, "KE5"


def test_the_weeks_without_trades_are_zeros() -> None:
    # From a Wednesday to a Monday, not included: three weeks, one of them without trades.
    start, end = T0 + timedelta(days=2), T0 + timedelta(days=21)
    found = weekly([(start, 1.0), (start + MINUTE, 2.0), (end - MINUTE, 3.0)], start, end)
    assert found == [3.0, 0.0, 3.0]
    assert weekly([], start, end + MINUTE) == [0.0] * 4
    for moment in (start - MINUTE, end):
        with pytest.raises(ValueError, match="outside"):
            weekly([(moment, 1.0)], start, end)


def test_the_indicator_by_hand() -> None:
    weeks = [3.0, 0.0, 3.0]
    assert stability(weeks, 1) == pytest.approx(2.0 - 1.645 * 3**0.5 / 3**0.5)
    # The blocks are 3, 3 and 5, and the last one is short.
    lower = 11 / 3 - 1.645 * (4 / 3) ** 0.5 / 3**0.5
    assert stability([3.0, 0.0, 3.0, 0.0, 5.0], 2) == pytest.approx(lower / 2)
    with pytest.raises(ValueError, match="two blocks"):
        stability(weeks, 3)


def test_a_long_streak_is_not_many_proofs() -> None:
    """F5K3-02: four streaks of about a quarter, and every other condition met."""
    weeks = [1.0] * 47 + [-1.0] * 16
    indicators = [stability(weeks, g) for g in BLOCKS]
    assert indicators[0] == pytest.approx(0.310190, abs=1e-6)
    assert indicators[2] < 0
    folds = [[w / 2 for w in part for _ in range(2)] for part in
             (weeks[:16], weeks[16:32], weeks[32:47], weeks[47:])]  # fmt: skip
    base = [v for f in folds for v in f]
    assert len(base) == 126
    assert reading(base, base, folds, indicators) is Reading.UNSTABLE
    assert reading(base, base, folds, [indicators[0]] * 3) is Reading.CANDIDATE


def folds_of(*sums: float) -> list[list[float]]:
    return [[s / 25] * 25 for s in sums]


def read(folds: list[list[float]], scenario: float, *indicators: float) -> Reading:
    base = [v for f in folds for v in f]
    return reading(base, [scenario / len(base)] * len(base), folds, indicators or (0.1, 0.1, 0.1))


def test_the_table_of_the_reading() -> None:
    good = folds_of(8, 8, 8, -8)
    assert read(good, 1.0) is Reading.CANDIDATE
    assert read([good[0][1:], *good[1:]], 1.0) is Reading.NOT_ENOUGH, "99 trades"
    assert read(folds_of(8, 8, -8, -8), 1.0) is Reading.NO, "a mean of zero does not win"
    assert read(good, 0.0) is Reading.FRAGILE
    assert read(folds_of(16, 16, -8, -8), 1.0) is Reading.UNSTABLE, "two folds"
    assert read(folds_of(16, 16, 0, -8), 1.0) is Reading.UNSTABLE, "zero is not positive"
    for i in range(3):
        touching = [0.1, 0.1, 0.1]
        touching[i] = 0.0
        assert read(good, 1.0, *touching) is Reading.UNSTABLE, "one of them touches zero"


def test_the_reading_is_of_the_same_trades() -> None:
    for base, scenario, folds in (([1.0], [], [[1.0]]), ([1.0], [1.0], [[]])):
        with pytest.raises(ValueError, match="same trades"):
            reading(base, scenario, folds, (1.0, 1.0, 1.0))
    with pytest.raises(ValueError, match="each size"):
        reading([1.0], [1.0], [[1.0]], (1.0,))
