"""The progress of each channel, the mark W and the release (02 §7.2.3).

Rules: S17 the progress and the mark; S18 the release ``t_lib``, against a brute force over a
grid fine enough to contain every instant the inputs can produce.
"""

from __future__ import annotations

import itertools
import os
from datetime import UTC, datetime, timedelta

import hypothesis.strategies as st
from hypothesis import HealthCheck, given, settings

from kbot.sim.marca import CanalPeriodico, CanalSucesos, Hueco, MarcaError, marca, progreso, t_lib
from tests.unit.sim.reglas import rechaza

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
S = timedelta(seconds=1)
TICK = timedelta(milliseconds=100)
L, V = 2 * S, 5 * S


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_a_healthy_channel_advances_by_time_even_without_trades() -> None:
    trades = CanalSucesos("trades", tuple(at(s) for s in range(0, 30)))
    assert progreso(trades, at(10.5), L, V) == at(8.5), "S17 | sano: t - L"
    w = marca([trades], at(10.5), L, V)
    assert w == at(8.5), "S17 | un canal sano sin operaciones no bloquea"


def test_a_second_gap_never_takes_back_what_the_first_one_reached() -> None:
    """The candle of the minute in which the second gap begins says all of that minute: what it
    gave stays, although the second gap does not have it."""
    minutes = [(at(60 * k), at(60 * k + 61)) for k in (-1, 0, 1)]
    first = Hueco(at(0), at(3), at(63), tuple(minutes))
    trades = CanalSucesos("trades", (at(0), at(63), at(81)), (first, Hueco(at(81), at(125))))
    assert progreso(trades, at(121), L, V) == at(120), "S17 | the end of the minute of r"
    assert progreso(trades, at(130), L, V) == at(120), "S17 | it goes back with the second gap"
    values = [progreso(trades, at(s / 2), L, V) for s in range(0, 400)]
    assert all(b >= a for a, b in itertools.pairwise(values)), "S17 | it goes back"


def test_a_quiet_event_channel_freezes_and_never_goes_back() -> None:
    trades = CanalSucesos("trades", (at(0), at(1), at(2)))
    values = [progreso(trades, at(s / 2), L, V) for s in range(0, 40)]
    assert values[-1] == at(2) + V - L, "S17 | se congela en p + V - L"
    assert all(b >= a for a, b in itertools.pairwise(values)), "S17 | nunca retrocede"


def test_a_quiet_mark_blocks_the_mark() -> None:
    trades = CanalSucesos("trades", tuple(at(s) for s in range(0, 60)))
    mark = CanalPeriodico("mark", ((at(0), at(0.3)), (at(1), at(1.2)), (at(2), at(2.4))))
    assert marca([trades, mark], at(50), L, V) == at(2), "S17 | un mark que calla bloquea"
    assert progreso(mark, at(1.1), L, V) == at(0), "S17 | un valor antes de su disponible_en"


def test_without_a_proof_there_is_no_mark_and_nothing_is_released() -> None:
    trades = CanalSucesos("trades", ())
    mark = CanalPeriodico("mark", ((at(0), at(0.2)),))
    assert progreso(trades, at(5), L, V) is None, "S17 | sin pruebas, sin progreso"
    assert marca([trades, mark], at(5), L, V) is None, "S17 | sin progreso, sin marca"
    assert t_lib(at(0), at(0.2), [trades, mark], L, V) is None, "S18 | nada se libera"
    with rechaza("S17", MarcaError):
        marca([], at(5), L, V)
    with rechaza("S17", MarcaError):
        CanalSucesos("trades", (at(2), at(1)))


def test_the_release_waits_for_the_slowest_channel() -> None:
    trades = CanalSucesos("trades", tuple(at(s) for s in range(0, 60)))
    mark = CanalPeriodico("mark", ((at(0), at(0.1)), (at(1), at(1.1)), (at(9), at(9.4))))
    # A trade at τ = 1 received at 1.3: the trades channel reaches it at 3, the mark at 1.1.
    assert t_lib(at(1), at(1.3), [trades], L, V) == at(3), "S18 | t - L llega a τ"
    assert t_lib(at(1), at(1.3), [trades, mark], L, V) == at(3), "S18 | los dos canales"
    # τ = 5: the mark is quiet from 1 to 9, so the release waits for its value at 9.4.
    assert t_lib(at(5), at(5.2), [trades, mark], L, V) == at(9.4), "S18 | espera al mark"
    # Never before its disponible_en, even if W is already past τ.
    assert t_lib(at(1), at(20), [trades], L, V) == at(20), "S18 | nunca antes de disponible_en"


EXAMPLES = int(os.environ.get("KBOT_SIM_EXAMPLES", "300"))


@st.composite
def channels(draw: st.DrawFn) -> list:
    out = []
    for n in range(draw(st.integers(1, 3))):
        ticks = sorted(draw(st.lists(st.integers(0, 300), max_size=12)))
        arrivals = tuple(T0 + k * TICK for k in ticks)
        if draw(st.booleans()):
            out.append(CanalSucesos(f"c{n}", arrivals))
        else:
            values = tuple((a - draw(st.integers(0, 20)) * TICK, a) for a in arrivals)
            out.append(CanalPeriodico(f"m{n}", values))
    return out


@settings(max_examples=EXAMPLES, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    channels(),
    st.integers(0, 300),
    st.integers(0, 60),
    st.sampled_from([0, 20]),
    st.sampled_from([10, 50, 300]),
)
def test_the_release_against_a_brute_force(
    canales: list, tau_ticks: int, delay_ticks: int, l_ticks: int, v_ticks: int
) -> None:
    lag, life = l_ticks * TICK, v_ticks * TICK
    tau = T0 + tau_ticks * TICK
    disponible = tau + delay_ticks * TICK
    grid_end = T0 + (300 + 60 + l_ticks + v_ticks + 10) * TICK
    previous: dict[str, datetime | None] = {}
    expected = None
    t = T0
    while t <= grid_end:
        for canal in canales:
            now = progreso(canal, t, lag, life)
            before = previous.get(canal.nombre)
            assert before is None or (now is not None and now >= before), (
                "S17 | el progreso nunca retrocede"
            )
            previous[canal.nombre] = now
        w = marca(canales, t, lag, life)
        if expected is None and t >= disponible and w is not None and w >= tau:
            expected = t
        t += TICK
    assert t_lib(tau, disponible, canales, lag, life) == expected, (
        "S18 | t_lib frente a la fuerza bruta"
    )
