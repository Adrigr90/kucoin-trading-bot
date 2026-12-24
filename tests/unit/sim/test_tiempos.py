"""The times and the path of a stop exit (02 §7.2.4, F5E2-01 to F5E2-03)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from kbot.sim.tiempos import (
    NOMBRES,
    Comprobacion,
    ParametroAusente,
    Recorrido,
    Tiempos,
    Tramo,
    conformidad,
    cruce_con_velas,
    t_con,
    tiempos,
)
from tests.unit.sim.reglas import rechaza

S = timedelta(seconds=1)
T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
CONJUNTO = {"L": 2 * S, "V": 30 * S, "lam": S, "c": S, "delta": S, "ejecucion": 10 * S}
TIEMPOS = tiempos(CONJUNTO)


@pytest.mark.parametrize("name", NOMBRES)
def test_a_missing_time_is_parametro_ausente_and_never_zero(name: str) -> None:
    for broken in ({k: v for k, v in CONJUNTO.items() if k != name}, {**CONJUNTO, name: None}):
        with rechaza("S9", ParametroAusente) as caught:
            tiempos(broken)
        assert caught.value.nombre == name, (
            "S9 | a missing time is parametro ausente and never zero"
        )


def test_times_are_never_negative_and_v_is_positive() -> None:
    with rechaza("S9", ValueError, match="lam"):
        tiempos({**CONJUNTO, "lam": -S})
    with rechaza("S9", ValueError, match="V"):
        tiempos({**CONJUNTO, "V": timedelta(0)})
    with rechaza("S9", TypeError):
        Tiempos(**{**CONJUNTO, "c": 1})  # type: ignore[arg-type]
    assert TIEMPOS.tau_ejec == 12 * S, "S9 | times are never negative and v is positive"


def test_delta_is_less_than_half_a_minute() -> None:
    # F5E5A-14: the middle of a minute stands for its candle, and the base books with less
    last = 30 * S - timedelta(microseconds=1)
    assert tiempos({**CONJUNTO, "delta": last}).delta == last, "S9 | a delta under half a minute"
    with rechaza("S9", ValueError, match="delta"):
        tiempos({**CONJUNTO, "delta": 30 * S})


def test_t_con_is_the_later_of_both_plus_c() -> None:
    assert t_con(T0, T0 + 3 * S, S) == T0 + 4 * S, "S10 | t con is the later of both plus c"
    assert t_con(T0 + 5 * S, T0 + 3 * S, S) == T0 + 6 * S, "S10 | t con is the later of both plus c"


def test_with_candles_the_crossing_is_the_end_that_lengthens_the_path() -> None:
    assert cruce_con_velas(T0, T0 - 30 * S) == T0, (
        "S10 | with candles the crossing is the end that lengthens the path"
    )
    assert cruce_con_velas(T0, T0 + 20 * S) == T0 + 20 * S, (
        "S10 | with candles the crossing is the end that lengthens the path"
    )


def path(*offsets: float | None, **extra: object) -> Recorrido:
    names = ("disponible_en", "t_lib", "t_d", "t_x", "t_con")
    values = {n: (None if o is None else T0 + o * S) for n, o in zip(names, offsets, strict=False)}
    return Recorrido(cruce=T0, **values, **extra)  # type: ignore[arg-type]


def test_each_segment_is_kept_with_its_two_ends() -> None:
    recorrido = path(1.5, 2, 2.5, 3.5, 4.5)
    assert recorrido.tramos() == {
        Tramo.RECEPCION: timedelta(seconds=1.5),
        Tramo.LIBERACION: timedelta(seconds=0.5),
        Tramo.COLA: timedelta(seconds=0.5),
        Tramo.ACTUACION: S,
        Tramo.CONFIRMACION: S,
    }, "S10 | each segment is kept with its two ends"
    result = conformidad(recorrido, TIEMPOS)
    assert result.completo and result.conforme is True and result.incumple == (), (
        "S10 | each segment is kept with its two ends"
    )


def test_the_instants_are_a_prefix_that_never_goes_back() -> None:
    with rechaza("S10", ValueError, match="prefix"):
        path(1, None, 3)
    with rechaza("S10", ValueError, match="back"):
        path(2, 1)
    with rechaza("S10", ValueError, match="waits for nothing"):
        path(1, 2, 3, 4, 5, espera="libro", espera_desde=T0)
    with rechaza("S10", ValueError, match="since when"):
        path(1, espera="libro")
    # The reception may be negative if the clocks differ: it is kept as measured.
    assert path(-0.2).tramos()[Tramo.RECEPCION] == timedelta(seconds=-0.2), (
        "S10 | the instants are a prefix that never goes back"
    )


def test_the_whole_path_must_fit_in_ten_seconds_plus_l() -> None:
    at_limit = conformidad(path(1, 2, 3, 4, 12), TIEMPOS)
    assert at_limit.conforme is True, "S10 | the whole path must fit in ten seconds plus l"
    late = conformidad(path(1, 2, 3, 11, 12.001), TIEMPOS)
    assert late.conforme is False and late.incumple == (Comprobacion.TOTAL,), (
        "S10 | the whole path must fit in ten seconds plus l"
    )
    assert late.tramo_excedido is Tramo.CONFIRMACION, (
        "S10 | the whole path must fit in ten seconds plus l"
    )
    # A long release wait (another channel late) is where the budget ran out.
    waited = conformidad(path(1, 13, 13, 14, 15), TIEMPOS)
    assert waited.incumple == (Comprobacion.TOTAL,) and waited.tramo_excedido is Tramo.LIBERACION, (
        "S10 | the whole path must fit in ten seconds plus l"
    )


def test_the_reception_is_compared_with_l_apart() -> None:
    result = conformidad(path(2.5, 2.5, 3, 4, 5), TIEMPOS)
    assert result.conforme is False and result.incumple == (Comprobacion.RECEPCION,), (
        "S10 | the reception is compared with l apart"
    )
    assert result.tramo_excedido is None, "S10 | the reception is compared with l apart"
    both = conformidad(path(13, 13, 13, 13, 13), TIEMPOS)
    assert both.incumple == (Comprobacion.TOTAL, Comprobacion.RECEPCION), (
        "S10 | the reception is compared with l apart"
    )
    assert both.tramo_excedido is Tramo.RECEPCION, "S10 | the reception is compared with l apart"


def test_an_open_path_is_never_complete_or_compliant() -> None:
    waiting = path(1, 2, 3, espera="libro", espera_desde=T0 + 3 * S)
    early = conformidad(waiting, TIEMPOS, ahora=T0 + 5 * S)
    assert not early.completo and early.conforme is None and early.incumple == (), (
        "S10 | an open path is never complete or compliant"
    )
    assert conformidad(waiting, TIEMPOS).conforme is None, (
        "S10 | an open path is never complete or compliant"
    )
    # Once now passes τ + 10 s + L it is already known not to comply, in the open segment.
    late = conformidad(waiting, TIEMPOS, ahora=T0 + 13 * S)
    assert not late.completo and late.conforme is False, (
        "S10 | an open path is never complete or compliant"
    )
    assert late.incumple == (Comprobacion.TOTAL,) and late.tramo_excedido is Tramo.ACTUACION, (
        "S10 | an open path is never complete or compliant"
    )


def test_an_observation_not_yet_received_fails_the_reception_once_l_passes() -> None:
    nothing = Recorrido(cruce=T0, espera="last", espera_desde=T0)
    assert conformidad(nothing, TIEMPOS, ahora=T0 + S).conforme is None, (
        "S10 | an observation not yet received fails the reception once l passes"
    )
    result = conformidad(nothing, TIEMPOS, ahora=T0 + 3 * S)
    assert result.incumple == (Comprobacion.RECEPCION,), (
        "S10 | an observation not yet received fails the reception once l passes"
    )
