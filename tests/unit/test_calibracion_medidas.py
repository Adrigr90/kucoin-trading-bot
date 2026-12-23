"""The samples and statistics of the measured parameters (02 §6.11.3, §6.11.5)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from kbot.risk.costs import _walk
from kbot.risk.snapshot import BookLevel
from tools.calibracion.estadisticos import CENSURADA
from tools.calibracion.medidas import (
    LazyLevels,
    atr_ratio,
    b_d,
    basis,
    book_cost,
    k_atr,
    kappa,
    larger_of_sources,
    levels,
    multiplier_at,
    s_min,
)

F = Fraction
CAPITAL = F(1000)


def _side(*pairs: tuple[str, str], multiplier: str = "1") -> tuple:
    return levels([list(p) for p in pairs], F(Decimal(multiplier)))


def test_the_basis_has_the_sign_of_the_side() -> None:
    assert basis(F(100), F(99), 1) == F(1, 100)
    assert basis(F(100), F(99), -1) == F(-1, 100)
    with pytest.raises(ValueError):
        basis(F(100), F(99), 0)
    assert b_d([F(-1, 100)] * 10).value == 0
    assert b_d([F(i, 1000) for i in range(1000)]).value == F(994, 1000)
    assert b_d([]).reason == "sin_muestras"


def test_levels_pass_to_base_units_with_the_multiplier_of_the_book() -> None:
    side = _side(("60000.5", "1000"), multiplier="0.001")
    assert side[0].price == F(120001, 2) and side[0].size == 1
    for bad in ([["1"]], [["0", "1"]], [["1", "-1"]]):
        with pytest.raises(ValueError):
            levels(bad, F(1))


def test_the_book_cost_is_the_larger_of_the_spread_and_the_worse_impact() -> None:
    bids = _side(("99", "100"))
    asks = _side(("101", "100"))
    assert book_cost(bids, asks, CAPITAL) == F(1, 100)  # mid 100, X_ref 10: only the spread
    thin_ask = _side(("100.5", "1"), ("110", "100"))
    cost = book_cost(_side(("99.5", "100")), thin_ask, CAPITAL)
    assert cost == F(855, 10000)  # walking 10 units: (1·100.5 + 9·110 - 10·100.5)/(10·100)
    assert book_cost(_side(("99", "5")), asks, CAPITAL) is CENSURADA  # 5 < X_ref = 10
    assert book_cost(_side(("101", "1")), asks, CAPITAL) is None  # crossed
    assert book_cost((), asks, CAPITAL) is None


def test_a_lazy_side_reads_only_the_levels_it_reaches() -> None:
    bids = [["99", "4"], ["98", "4"], ["no", "1"]]
    asks = [["101", "4"], ["102", "4"], ["103", "x"]]
    # X_ref = 500/100 = 5 is covered by two levels: the third is never read
    lazy = book_cost(LazyLevels(bids, F(1)), LazyLevels(asks, F(1)), F(500))
    assert lazy == book_cost(levels(bids[:2], F(1)), levels(asks[:2], F(1)), F(500))
    # X_ref = 10 needs the third, which is checked as levels() checks it
    with pytest.raises(ValueError, match="level"):
        book_cost(LazyLevels(bids, F(1)), LazyLevels(asks, F(1)), F(1000))
    side = LazyLevels([["1.5", "2"], ["1.4", "3"]], F(Decimal("0.01")))
    assert len(side) == 2
    assert list(side) == list(levels([["1.5", "2"], ["1.4", "3"]], F(Decimal("0.01"))))
    with pytest.raises(IndexError):
        side[2]


def test_the_impact_is_the_formula_of_the_gate() -> None:
    texts = (("100.5", "1.5"), ("101.25", "2"), ("110", "100"))
    ours = _side(*texts)
    gate = tuple(BookLevel(price=Decimal(p), size=Decimal(s)) for p, s in texts)
    mid, quantity = F(100), F(10)
    notional, taken = _walk(gate, Decimal(10))
    expected = abs(F(notional) - F(gate[0].price) * F(taken)) / (F(taken) * mid)
    cost = book_cost(_side(("99.5", "100")), ours, mid * quantity)
    assert cost == expected


def test_s_min_kappa_and_k_atr() -> None:
    costs = [F(i, 10000) for i in range(1, 101)]
    assert s_min(costs).value == F(99, 10000)
    assert kappa(costs).value == F(99, 50)
    assert kappa([F(1, 100)] * 10).value == 1  # never below 1
    assert kappa([F(0)] * 99 + [F(1)]).reason == "mediana_cero"
    assert kappa([*costs[:90], *[CENSURADA] * 10]).reason == "cuantil_en_censurada"
    assert atr_ratio(F(1, 100), 0.5, F(100)) == F(2)
    assert atr_ratio(CENSURADA, 0.5, F(100)) is CENSURADA
    assert atr_ratio(F(1, 100), 0.0, F(100)) is None  # a flat series: no sample
    with pytest.raises(ValueError):
        atr_ratio(F(1, 100), -1.0, F(100))
    assert k_atr([F(1), F(2), F(3)]).value == 2


def test_g_takes_the_larger_source_and_needs_both() -> None:
    from tools.calibracion.estadisticos import Quantile

    assert larger_of_sources([Quantile(F(1, 100)), Quantile(F(2, 100))]).value == F(2, 100)
    missing = Quantile(None, "sin_muestras")
    assert larger_of_sources([Quantile(F(1, 100)), missing]) == missing


T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def test_the_metadata_of_the_instant_of_the_book() -> None:
    # F4E4-05: the change seen inside the minute, before and after the book, and at its edge
    rows = [(T0 - timedelta(days=1), F(1, 1000)), (T0 + timedelta(seconds=30), F(1, 10))]
    assert multiplier_at(T0 + timedelta(seconds=50), rows) == F(1, 10)
    assert multiplier_at(T0 + timedelta(seconds=30), rows) == F(1, 10)  # the exact edge
    # between the two observations the change happened at an unknown instant: no sample
    assert multiplier_at(T0 + timedelta(seconds=10), rows) is None
    assert multiplier_at(T0 - timedelta(hours=5), rows) is None
    # a repeated book published in the previous minute keeps its own instant
    assert multiplier_at(T0 - timedelta(seconds=5), rows) is None
    # no previous observation: no sample
    assert multiplier_at(T0 - timedelta(days=2), rows) is None
    # a change in another field only: the multiplier is the same, the book reads
    same = [(T0 - timedelta(days=1), F(1, 1000)), (T0 + timedelta(hours=1), F(1, 1000))]
    assert multiplier_at(T0, same) == F(1, 1000)
    # after the last row, a change that only the capture after C sees
    capture = [*same, (T0 + timedelta(days=30), F(1, 100))]
    assert multiplier_at(T0 + timedelta(days=2), capture) is None
    assert multiplier_at(T0 + timedelta(days=2), same) == F(1, 1000)
    with pytest.raises(ValueError):
        multiplier_at(T0, [(T0, F(1)), (T0, F(2))])


def _brute(candles, excluded, k):  # type: ignore[no-untyped-def]
    out = []
    for t in range(1, len(candles) - k + 1):
        span = range(t - 1, t + k)
        if any(excluded[i] for i in span) or any(candles[i] is None for i in span):
            continue
        previous = candles[t - 1]
        high = max(candles[i].high for i in range(t, t + k))
        low = min(candles[i].low for i in range(t, t + k))
        top, bottom = max(high, previous.close), min(low, previous.close)
        out.append((top - bottom) / bottom)
    return out


@pytest.mark.parametrize("seed", range(40))
def test_the_sliding_ranges_match_a_direct_computation(seed: int) -> None:
    import random

    from tools.calibracion.estadisticos import Minuto, coverage_of_windows
    from tools.calibracion.medidas import Vela, range_samples

    rng = random.Random(seed)
    n = rng.randrange(1, 200)
    candles = []
    for _ in range(n):
        if rng.random() < 0.1:
            candles.append(None)
            continue
        # mixed denominators: the sliding extremes compare them over a common one
        low = F(rng.randrange(900, 1100), rng.choice((1, 3, 7, 10, 1024)))
        high = low + F(rng.randrange(0, 10), rng.choice((1, 3, 100)))
        candles.append(Vela(high, low, low + (high - low) * F(rng.randrange(0, 5), 4)))
    excluded = [rng.random() < 0.05 for _ in range(n)]
    for k in (1, 2, 5, 15):
        found = range_samples(candles, excluded, k)
        got = found.muestras
        assert got == _brute(candles, excluded, k)
        assert found.limpias == got and set(found.con.values()) == {0}  # no rule of §6.11.13
        states = [
            Minuto.NO_ELEGIBLE if x else Minuto.SIN_MUESTRA if c is None else Minuto.MUESTRA
            for c, x in zip(candles, excluded, strict=True)
        ]
        assert len(got) == coverage_of_windows(states, k).samples
