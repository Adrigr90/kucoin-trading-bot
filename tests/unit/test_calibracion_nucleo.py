"""The core of the calibration on synthetic series (02 §6.11.4 to §6.11.6, §6.11.10)."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

from tools.calibracion.estadisticos import CENSURADA
from tools.calibracion.grabador import Coste
from tools.calibracion.medidas import Vela
from tools.calibracion.nucleo import TAUS, Entrada, Fuente, global_values, measure, rounded

N = 1500  # minutes: enough for the windows of 4 h


def _candles(n: int, gap_every: int | None = None, swing: int = 1) -> list[Vela | None]:
    out: list[Vela | None] = []
    for i in range(n):
        if gap_every and i % gap_every == 0:
            out.append(None)
            continue
        low = Fraction(1000 + (i % 7) * swing)
        out.append(Vela(low + swing, low, low + Fraction(swing, 2)))
    return out


def _entry(
    symbol: str,
    market: str = "SPOT",
    gap_every: int | None = None,
    swing: int = 1,
    costs=None,
    censored: int = 0,
) -> Entrada:  # type: ignore[no-untyped-def]
    candles = _candles(N, gap_every, swing)
    fuente = Fuente(candles, [False] * N)
    marks = [c.close - 1 if c is not None else None for c in candles] if market == "FUTURES" else []
    if costs is None:
        costs = [Coste(i, Fraction(i % 100 + 1, 100000), Fraction(1000)) for i in range(1, N)]
        for j in range(censored):
            costs[j] = Coste(costs[j].minute, CENSURADA, Fraction(1000))
    return Entrada(market, symbol, fuente, Fuente(candles, [False] * N), marks, costs)


def test_a_complete_instrument_is_inside_with_every_parameter() -> None:
    result = measure(_entry("ETH-USDT"))
    assert result.inside, result.why_outside
    assert set(result.g_tau) == set(TAUS)
    assert result.kappa is not None and result.kappa >= 1
    futures = measure(_entry("ETHUSDTM", "FUTURES"))
    assert futures.inside and futures.b_d is not None
    # last above mark in every minute: the long side has a basis, the short floors at 0
    assert futures.b_d[0] > 0 and futures.b_d[1] == 0


def test_a_minute_every_six_hours_leaves_it_outside_by_the_four_hour_windows() -> None:
    result = measure(_entry("SOL-USDT", gap_every=360))
    assert not result.inside
    assert any("g_tau grabador 14400 s" in why for why in result.why_outside)
    assert not any(why.startswith("g grabador") for why in result.why_outside)  # 99.7 % of pairs


def test_the_censored_extremes_leave_no_s_min() -> None:
    # 90 minutes with enough book and 10 without, all the extremes among these
    costs = [Coste(i, Fraction(i, 100000), Fraction(1000)) for i in range(1, 91)]
    costs += [Coste(i, CENSURADA, Fraction(1000)) for i in range(91, 101)]
    entrada = _entry("THIN-USDT", costs=costs)
    full_population = Entrada(
        entrada.market,
        entrada.symbol,
        Fuente(entrada.grabador.candles[:101], [False] * 101),
        None,
        [],
        costs,
    )
    result = measure(full_population)
    assert result.s_min is None
    assert "s_min grabador: cuantil_en_censurada" in result.why_outside


def test_the_global_g_tau_is_the_largest_of_the_set_only() -> None:
    calm = measure(_entry("ETH-USDT", swing=1))
    wild = measure(_entry("XRP-USDT", swing=50))
    outside = measure(_entry("SOL-USDT", gap_every=360, swing=500))
    inside = [r for r in (calm, wild, outside) if r.inside]
    assert [r.symbol for r in inside] == ["ETH-USDT", "XRP-USDT"]
    values = global_values(inside)
    assert values is not None
    for tau, g in values.g_tau:
        assert g >= max(Decimal(str(float(r.g_tau[tau]))) for r in inside) - Decimal("0.000001")
    gs = [g for _, g in values.g_tau]
    assert gs == sorted(gs)  # accumulated maximum
    assert values.g_val == dict(values.g_tau)[60] and values.g_cont == dict(values.g_tau)[900]
    maps = rounded([calm, wild, outside])
    assert set(maps["g_1m"]) == {"ETH-USDT", "XRP-USDT"} == set(maps["s_min"])
    assert maps["b_d"] == {}


def test_without_the_development_only_the_recorder_counts() -> None:
    entrada = _entry("NEWUSDTM", "FUTURES")
    alone = Entrada(
        entrada.market, entrada.symbol, entrada.grabador, None, entrada.marks, entrada.costs
    )
    result = measure(alone)
    assert result.inside and {m.source for m in result.medidas} == {"grabador"}
