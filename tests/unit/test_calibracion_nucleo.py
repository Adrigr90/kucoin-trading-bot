"""The core of the calibration on synthetic series (02 §6.11.4 to §6.11.6, §6.11.10 and
§6.11.13)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from fractions import Fraction

from tools.calibracion.estadisticos import CENSURADA, Coverage
from tools.calibracion.grabador import Coste
from tools.calibracion.medidas import Dato, Discrepante, Silencio, Vela
from tools.calibracion.nucleo import (
    TAUS,
    Entrada,
    Fuente,
    Medida,
    Reglas,
    global_values,
    measure,
    rounded,
)

N = 1500  # minutes: enough for the windows of 4 h


def _candles(n: int, gap_every: int | None = None, swing: int = 1, gap: Dato = None) -> list[Dato]:
    out: list[Dato] = []
    for i in range(n):
        if gap_every and i % gap_every == 0:
            out.append(gap)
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
    gap: Dato = None,
) -> Entrada:  # type: ignore[no-untyped-def]
    candles = _candles(N, gap_every, swing, gap)
    fuente = Fuente(candles, [False] * N)
    marks = [c.close - 1 if isinstance(c, Vela) else Fraction(999) for c in candles]
    if market != "FUTURES":
        marks = []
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
        Fuente(entrada.grabador.datos[:101], [False] * 101),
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


def test_with_two_sources_the_basis_needs_both() -> None:
    entrada = _entry("NEWUSDTM", "FUTURES")
    assert entrada.desarrollo is not None
    known = [Fraction(998)] * N
    both = measure(replace(entrada, marks_desarrollo=known))
    assert both.b_d is not None and both.b_d == (
        max(_row(both, "b_d largo", s).value for s in ("grabador", "desarrollo")),
        max(_row(both, "b_d corto", s).value for s in ("grabador", "desarrollo")),
    )
    blind = measure(replace(entrada, marks_desarrollo=[None] * N))
    assert blind.b_d is None and not blind.inside


def _row(result, name: str, source: str, horizon: int | None = None) -> Medida:  # type: ignore[no-untyped-def]
    (found,) = [
        m for m in result.medidas if (m.parameter, m.source, m.horizon) == (name, source, horizon)
    ]
    return found


def test_the_minutes_without_trades_are_not_gaps() -> None:
    # F4E4-04 stays: a gap every six hours is outside, and the same minutes accredited, inside
    gaps = measure(_entry("SOLUSDTM", "FUTURES", gap_every=360))
    silent = measure(_entry("SOLUSDTM", "FUTURES", gap_every=360, gap=Silencio("A")))
    assert not gaps.inside
    assert silent.inside, silent.why_outside
    # the first minute has nobody before it: it is the only one without a sample
    assert _row(silent, "g", "grabador", 60).coverage == Coverage(N - 2, N - 1)
    # the basis and the ATR go by the candles alone: a minute without one is no sample of them
    for name in ("b_d largo", "b_d corto"):
        assert _row(silent, name, "grabador").coverage == Coverage(N - 5, N)
        assert _row(silent, name, "grabador") == _row(gaps, name, "grabador")
    assert _row(silent, "k_atr", "grabador") == _row(gaps, "k_atr", "grabador")
    assert _row(silent, "k_atr", "grabador").coverage.samples == N - 5 * 15


def test_a_disagreement_is_a_sample_of_g_and_not_of_the_rest() -> None:
    low = Fraction(1000)
    both = Discrepante((Vela(low + 9, low, low + 9), Vela(low + 8, low, low)))
    result = measure(_entry("ETHUSDTM", "FUTURES", gap_every=360, gap=both))
    assert result.inside, result.why_outside
    assert _row(result, "g", "grabador", 60).coverage == Coverage(N - 1, N - 1)
    assert _row(result, "b_d largo", "grabador").coverage == Coverage(N - 5, N)


def test_each_row_of_g_says_how_much_rests_on_the_rules() -> None:
    entrada = _entry("ETH-USDT", gap_every=360, gap=Silencio("A"), swing=3)
    datos = list(entrada.grabador.datos)
    # a candle after a silent minute, ten times as wide: the only one, with the rule
    datos[721] = Vela(Fraction(1300), Fraction(1000), Fraction(1000))
    changed = Entrada(
        "SPOT", "ETH-USDT", Fuente(datos, [False] * N), entrada.desarrollo, (), entrada.costs
    )
    result = measure(changed)
    row = _row(result, "g", "grabador", 60)
    # the minutes 360, 720, 1080 and 1440, each in the pairs with the one before and after
    assert row.reglas is not None and row.reglas.con == {"A": 8, "B": 0, "C": 0}
    assert row.reglas.sin_reglas == N - 2 - 8
    assert row.reglas.valor is not None and row.value is not None
    long = _row(result, "g_tau", "grabador", 14400)
    # every window of four hours but those with no silent minute in its 241
    assert long.reglas is not None
    assert long.reglas.con["A"] + long.reglas.sin_reglas == long.coverage.samples
    assert long.reglas.valor == Fraction(21, 1000) and long.value == Fraction(300, 1000)
    # nothing else rests on them
    assert {m.parameter for m in result.medidas if m.reglas is not None} == {"g", "g_tau"}
    clean = _row(measure(_entry("ETH-USDT")), "g", "grabador", 60)
    assert clean.reglas == Reglas({"A": 0, "B": 0, "C": 0}, N - 1, clean.value)
    # and a row without any window free of them says it has no value of its own
    every = Fuente(
        [Vela(Fraction(1), Fraction(1), Fraction(1)), *[Silencio("B")] * (N - 1)], [False] * N
    )
    alone = _row(measure(Entrada("SPOT", "X-USDT", every, None)), "g", "grabador", 60)
    assert alone.reglas == Reglas({"A": 0, "B": N - 1, "C": 0}, 0, None) and alone.value == 0
