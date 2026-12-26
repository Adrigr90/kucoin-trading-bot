"""F2-V: the windows and the state of each minute (02 §7.2.7; F5E2-09 and F5E2-14)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from kbot.sim.clasificador import Criterio
from kbot.sim.ventanas import (
    Dimension,
    Minuto,
    MinutoLast,
    MinutoMark,
    Serie,
    SinClasificar,
    Uso,
    VentanasError,
    f2v,
    minuto_entero,
    minuto_last,
    minuto_mark,
    ventana_cruce,
    ventana_liquidacion,
    ventana_objetivo,
    ventana_stop,
)
from tests.unit.sim.reglas import rechaza

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
S = timedelta(seconds=1)


@pytest.mark.parametrize(
    ("direction", "stop", "target", "liquidation"),
    [
        (1, Dimension.MINIMO, Dimension.MAXIMO, Dimension.MINIMO),
        (-1, Dimension.MAXIMO, Dimension.MINIMO, Dimension.MAXIMO),
    ],
)
def test_each_order_watches_the_extreme_that_would_set_it_off(
    direction: int, stop: Dimension, target: Dimension, liquidation: Dimension
) -> None:
    w_stop = ventana_stop(direction, T0, T0 + 120 * S)
    w_target = ventana_objetivo(direction, T0 + 5 * S, T0 + 120 * S)
    w_liq = ventana_liquidacion(direction, T0, T0 + 120 * S)
    assert (w_stop.serie, w_stop.dimension, w_stop.uso) == (Serie.LAST, stop, Uso.DESCARTE), (
        "S14 | la ventana del stop"
    )
    assert (w_target.serie, w_target.dimension) == (Serie.LAST, target), (
        "S14 | la ventana del objetivo"
    )
    assert (w_liq.serie, w_liq.dimension) == (Serie.MARK, liquidation), (
        "S14 | la ventana de la liquidación"
    )
    with rechaza("S14", VentanasError):
        ventana_stop(0, T0, T0)


def test_a_window_covers_every_minute_it_touches() -> None:
    window = ventana_objetivo(1, T0 + 40 * S, T0 + 130 * S)
    assert window.minutos() == [T0, T0 + 60 * S, T0 + 120 * S], "S14 | los minutos de una ventana"
    funding = ventana_cruce(Serie.MARK, None, T0 + 8 * 3600 * S, "funding")
    assert funding.minutos() == [T0 + 8 * 3600 * S], "S14 | el minuto de un T_k"
    with rechaza("S14", VentanasError):
        ventana_stop(1, T0 + S, T0)
    with rechaza("S14", VentanasError):
        ventana_cruce(Serie.LAST, None, T0, "sin dimension")


@pytest.mark.parametrize(
    ("minuto", "dimension", "expected"),
    [
        (MinutoLast("cerrada_cruzada", None), Dimension.MINIMO, Minuto.CUMPLE),
        (MinutoLast("cerrada_rest", "datos"), Dimension.MAXIMO, Minuto.CUMPLE),
        (
            MinutoLast("discrepante", "datos", ("94", "94"), ("106", "107")),
            Dimension.MINIMO,
            Minuto.CUMPLE,
        ),
        (
            MinutoLast("discrepante", "datos", ("94", "94"), ("106", "107")),
            Dimension.MAXIMO,
            Minuto.ALTERNATIVA,
        ),
        (
            MinutoLast("ausencia_sin_trades_probable", "sin_operaciones_probable"),
            Dimension.MINIMO,
            Minuto.ALTERNATIVA,
        ),
        (MinutoLast("ausencia_no_verificable", "hueco"), Dimension.MINIMO, Minuto.FALLA),
        (MinutoLast("pendiente_estabilizacion", "sin_explicar"), Dimension.MAXIMO, Minuto.FALLA),
        (MinutoLast("abierta", None), Dimension.MINIMO, Minuto.ESPERA),
        (MinutoLast("pendiente_estabilizacion", None), Dimension.MINIMO, Minuto.ESPERA),
        (MinutoLast(None, None), Dimension.MINIMO, Minuto.ESPERA),
    ],
)
def test_the_state_of_a_minute_of_the_last(
    minuto: MinutoLast, dimension: Dimension, expected: Minuto
) -> None:
    assert minuto_last(minuto, dimension) is expected, "S15 | el estado de un minuto del last"


def test_a_minute_without_trades_is_never_a_certainty() -> None:
    probable = MinutoLast("ausencia_sin_trades_probable", "sin_operaciones_probable")
    for dimension in Dimension:
        assert minuto_last(probable, dimension) is not Minuto.CUMPLE, (
            "S15 | sin_operaciones_probable no cumple"
        )
    with rechaza("S15", VentanasError):
        minuto_last(MinutoLast("discrepante", "datos"), Dimension.MINIMO)
    with rechaza("S15", VentanasError):
        minuto_last(MinutoLast("abierta", "otro"), Dimension.MINIMO)


@pytest.mark.parametrize("estado", ["cerrada_cruzada", "cerrada_rest", "discrepante"])
@pytest.mark.parametrize(
    ("contraste", "expected"),
    [
        ("pendiente", Minuto.ESPERA),
        ("ausente", Minuto.FALLA),
        ("contradictoria", Minuto.ALTERNATIVA),
    ],
)
def test_a_minute_whose_operations_are_not_checked_is_never_complete(
    estado: str, contraste: str, expected: Minuto
) -> None:
    """F5E5B-05: nothing says that they are all there, however its candle closed."""
    minuto = MinutoLast(estado, "datos", ("94", "94"), ("106", "106"), contraste)
    for dimension in Dimension:
        assert minuto_last(minuto, dimension) is expected, f"S15 | {contraste} of a {estado}"
    look = Minuto.ESPERA if contraste == "pendiente" else Minuto.FALLA
    assert minuto_entero(minuto) is look, f"S15 | {contraste} in a look, of a {estado}"


def test_an_unknown_check_is_refused() -> None:
    with rechaza("S15", VentanasError):
        minuto_last(MinutoLast("cerrada_rest", "datos", contraste="otra"), Dimension.MINIMO)


@pytest.mark.parametrize(
    ("minuto", "expected"),
    [
        (MinutoMark(True, "S1", True), Minuto.CUMPLE),
        (MinutoMark(True, "S1", False), Minuto.CUMPLE),
        (MinutoMark(True, "S2", False), Minuto.FALLA),
        (MinutoMark(True, "S3", True), Minuto.FALLA),
        (MinutoMark(False, None, True), Minuto.FALLA),
        (MinutoMark(False, None, False), Minuto.ESPERA),
    ],
)
def test_only_the_own_candle_of_an_s1_minute_fulfils_for_the_mark(
    minuto: MinutoMark, expected: Minuto
) -> None:
    assert minuto_mark(minuto) is expected, "S15 | el estado de un minuto del mark"


def test_f2v_from_the_minutes_of_the_windows() -> None:
    assert f2v([], True) is Criterio.NO_APLICA, "S16 | sin minutos, no aplica"
    assert f2v([Minuto.CUMPLE] * 3, False) is Criterio.CUMPLE, "S16 | todo cumple"
    assert f2v([Minuto.CUMPLE, Minuto.ALTERNATIVA], True) is Criterio.PARCIAL, (
        "S16 | una alternativa con rango"
    )
    assert f2v([Minuto.CUMPLE, Minuto.ALTERNATIVA], False) is Criterio.FALLA, (
        "S16 | una alternativa sin rango"
    )
    assert f2v([Minuto.ALTERNATIVA, Minuto.FALLA], True) is Criterio.FALLA, "S16 | un fallo"
    for waiting in ([Minuto.CUMPLE, Minuto.ESPERA], [Minuto.FALLA, Minuto.ESPERA]):
        with rechaza("S16", SinClasificar):
            f2v(waiting, True)


@pytest.mark.parametrize("dimension", [Dimension.MINIMO, Dimension.MAXIMO])
def test_a_discrepant_minute_compares_the_values_not_their_text(dimension: Dimension) -> None:
    """F5E2A-06: "1" and "1.00" are the same extreme; 1e-18 apart they are not."""
    cases = [
        (("1", "1.00"), Minuto.CUMPLE),
        (("1E+2", "100.000"), Minuto.CUMPLE),
        ((Decimal("0.5"), "0.50"), Minuto.CUMPLE),
        (("1", "1.000000000000000001"), Minuto.ALTERNATIVA),
        (("0.999999999999999999", "1.0"), Minuto.ALTERNATIVA),
    ]
    other = ("3", "4")  # the other dimension differs, and must not count
    for pair, expected in cases:
        minimos, maximos = (pair, other) if dimension is Dimension.MINIMO else (other, pair)
        got = minuto_last(MinutoLast("discrepante", "datos", minimos, maximos), dimension)
        assert got is expected, f"S16 | a discrepant minute compares the values: {pair}"


@pytest.mark.parametrize("bad", [1.0, "NaN", "Infinity", "uno", None])
def test_a_discrepant_extreme_that_is_not_a_finite_decimal_is_refused(bad: object) -> None:
    minuto = MinutoLast("discrepante", "datos", ("1", bad), ("3", "4"))  # type: ignore[arg-type]
    try:
        minuto_last(minuto, Dimension.MINIMO)
    except VentanasError:
        return
    raise AssertionError(f"S16 | an extreme that is not a finite decimal is refused: {bad!r}")


@pytest.mark.parametrize(
    "minuto",
    [
        MinutoLast(None, None),
        MinutoLast(None, "sin_operaciones_probable"),
        MinutoLast(None, "sin_explicar"),
        MinutoLast("cerrada_rest", None, contraste="ausente"),
    ],
)
def test_a_credited_minute_fulfils_in_any_window(minuto: MinutoLast) -> None:
    """02 §7.6.4: the list shows that nothing is missing, whatever its candle says or lacks."""
    credited = replace(minuto, acreditado=T0)
    for dimension in Dimension:
        assert minuto_last(credited, dimension) is Minuto.CUMPLE, f"S48 | {credited}"
        assert minuto_last(minuto, dimension) is not Minuto.CUMPLE, f"S48 | {minuto}"
    assert minuto_entero(credited) is Minuto.CUMPLE, f"S48 | {credited} in a look"
