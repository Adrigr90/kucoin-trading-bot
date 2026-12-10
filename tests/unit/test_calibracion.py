"""The common statistics and the single reader of the risk calibration (02 §6.11.2, §6.11.4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from tools.calibracion.estadisticos import (
    CENSURADA,
    Coverage,
    Minuto,
    coverage_of_minutes,
    coverage_of_windows,
    exact,
    quantile,
    round_up_6,
    true_range,
)
from tools.calibracion.lector import CORTE, VENTANAS, FueraDeVentana, Lector, Ventana

P99 = Fraction(99, 100)


def test_the_quantile_is_one_of_the_samples_never_interpolated() -> None:
    samples = [Fraction(i, 100) for i in range(100, 0, -1)]
    assert quantile(samples, P99).value == Fraction(99, 100)
    assert quantile([Fraction(1), Fraction(2), Fraction(4)], Fraction(1, 2)).value == 2
    assert quantile([Fraction(1), Fraction(2)], Fraction(1, 2)).value == 1
    assert quantile([], P99) == quantile([], P99)
    assert quantile([], P99).reason == "sin_muestras"


def test_a_censored_sample_counts_as_worse_than_every_measured_one() -> None:
    # 90 minutes with enough book and 10 without, all the extremes among these (§6.11.10)
    ninety = [Fraction(i, 1000) for i in range(90)]
    result = quantile([*ninety, *[CENSURADA] * 10], P99)
    assert (result.value, result.reason) == (None, "cuantil_en_censurada")
    one_in_a_hundred = quantile([*[Fraction(i, 1000) for i in range(99)], CENSURADA], P99)
    assert one_in_a_hundred.value == Fraction(98, 1000)
    with pytest.raises(TypeError):
        quantile([Fraction(1), Decimal(1)], P99)  # type: ignore[list-item]


def test_one_rounding_upwards_to_six_decimals() -> None:
    assert round_up_6(Fraction(1, 3)) == Decimal("0.333334")
    assert round_up_6(Fraction(333333, 10**6)) == Decimal("0.333333")
    assert round_up_6(Fraction(3333330000001, 10**13)) == Decimal("0.333334")
    assert round_up_6(Fraction(0)) == Decimal("0")
    with localcontext() as context:
        context.prec = 3
        assert round_up_6(Fraction(123456789, 1000)) == Decimal("123456.789")
        assert exact(Decimal("1.23456789")) == Fraction(123456789, 10**8)


def test_values_pass_to_fractions_without_loss() -> None:
    assert exact(Decimal("0.1")) == Fraction(1, 10)
    assert exact(0.1) == Fraction(3602879701896397, 36028797018963968)
    for bad in (Decimal("NaN"), Decimal("Infinity"), float("inf")):
        with pytest.raises(ValueError):
            exact(bad)


def test_the_relative_true_range() -> None:
    assert true_range(Fraction(110), Fraction(100), Fraction(105)) == Fraction(1, 10)
    assert true_range(Fraction(100), Fraction(100), Fraction(100)) == 0
    assert true_range(Fraction(5), Fraction(1), Fraction(10)) == 9
    assert true_range(Fraction(1), Fraction(0), Fraction(1)) is None


def test_the_coverage_border_is_eighty_percent() -> None:
    assert Coverage(80, 100).enough and not Coverage(79, 100).enough
    assert Coverage(0, 0).ratio is None and not Coverage(0, 0).enough
    with pytest.raises(ValueError):
        Coverage(2, 1)


def test_a_minute_every_six_hours_leaves_a_third_of_the_four_hour_windows() -> None:
    # 30 days with one minute missing every six hours (§6.11.10, F4E4-04)
    states = [Minuto.SIN_MUESTRA if m % 360 == 0 else Minuto.MUESTRA for m in range(43200)]
    minutes = coverage_of_minutes(states)
    assert (minutes.samples, minutes.population) == (43080, 43200)
    assert minutes.enough
    windows = coverage_of_windows(states, 240)
    assert (windows.samples, windows.population) == (14280, 42960)
    assert round(float(windows.ratio or 0) * 100, 2) == 33.24 and not windows.enough
    assert coverage_of_windows([Minuto.MUESTRA] * 43200, 240).enough


def test_the_population_does_not_depend_on_the_first_candle() -> None:
    # F4E4-04: a lost prefix stays in the denominator; only independent evidence removes it
    lost_prefix = [Minuto.SIN_MUESTRA] * 900 + [Minuto.MUESTRA] * 100
    assert coverage_of_minutes(lost_prefix).ratio == Fraction(1, 10)
    absent = [Minuto.SIN_MUESTRA] * 1000
    assert coverage_of_minutes(absent).ratio == 0
    new_contract = [Minuto.NO_ELEGIBLE] * 1000
    assert coverage_of_minutes(new_contract).ratio is None
    opened_midway = [Minuto.NO_ELEGIBLE] * 500 + [Minuto.MUESTRA] * 500
    assert coverage_of_minutes(opened_midway) == Coverage(500, 500)
    pairs = coverage_of_windows(opened_midway, 1)
    assert pairs == Coverage(499, 499)


def _at(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)  # type: ignore[arg-type,misc]


def test_the_reader_lets_through_only_the_authorised_minutes() -> None:
    lector = Lector()
    assert VENTANAS["grabador"].fin == CORTE == _at(2026, 12, 20)
    lector.leer("desarrollo", "XBTUSDTM", _at(2024, 11, 19))
    lector.leer("desarrollo", "XBTUSDTM", _at(2026, 1, 31, 23, 59))
    lector.leer("grabador", "XBTUSDTM", _at(2026, 11, 19, 22, 10))
    lector.leer("grabador", "XBTUSDTM", CORTE - timedelta(minutes=1))
    outside = [
        ("desarrollo", _at(2024, 11, 18, 23, 59)),
        ("desarrollo", _at(2026, 2, 1)),  # validation
        ("desarrollo", _at(2027, 1, 1)),  # test
        ("grabador", _at(2026, 11, 18)),  # recorded on 17-19 Nov: the test minutes
        ("grabador", _at(2026, 11, 19, 22, 9)),
        ("grabador", CORTE),
        ("validacion", _at(2026, 3, 1)),
    ]
    for source, minute in outside:
        with pytest.raises(FueraDeVentana):
            lector.leer(source, "XBTUSDTM", minute)
    for bad in (datetime(2026, 12, 1), _at(2026, 12, 1, 0, 0, 30)):  # naive; not a minute
        with pytest.raises(FueraDeVentana):
            lector.leer("grabador", "XBTUSDTM", bad)
    assert lector.registro() == {
        "desarrollo": {
            "XBTUSDTM": {
                "minutos": 2,
                "primero": "2024-11-19T00:00:00+00:00",
                "ultimo": "2026-01-31T23:59:00+00:00",
            }
        },
        "grabador": {
            "XBTUSDTM": {
                "minutos": 2,
                "primero": "2026-11-19T22:10:00+00:00",
                "ultimo": "2026-12-19T23:59:00+00:00",
            }
        },
    }


def test_a_window_is_made_of_utc_minutes() -> None:
    with pytest.raises(ValueError):
        Ventana(_at(2026, 1, 2), _at(2026, 1, 1))
    with pytest.raises(ValueError):
        Ventana(_at(2026, 1, 1, 0, 0, 1), _at(2026, 1, 2))
    with pytest.raises(ValueError):
        Ventana(datetime(2026, 1, 1), datetime(2026, 1, 2))


def test_the_exact_sort_breaks_float_ties_exactly() -> None:
    import random

    from tools.calibracion.estadisticos import exact_sorted

    big = 10**20
    close = [Fraction(big + d, big) for d in (2, -1, 1, 0, 3)]  # one float, five values
    assert float(close[0]) == float(close[1])
    assert exact_sorted(close) == sorted(close)
    rng = random.Random(7)
    for _ in range(200):
        values = [
            Fraction(rng.randrange(-5, 5), rng.choice((1, 3, 10))) + Fraction(rng.randrange(3), big)
            for _ in range(rng.randrange(0, 30))
        ]
        assert exact_sorted(list(values)) == sorted(values)
    # the quantile takes the exact sample, not one with its float
    samples = [Fraction(big + 1, big), Fraction(big + 2, big), Fraction(1)]
    assert quantile(samples, Fraction(1)).value == Fraction(big + 2, big)
