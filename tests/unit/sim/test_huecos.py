"""The gaps of the feed in the simulator (02 §7.3.6, F5-E3). Rule S29: the mark never skips a
gap; rule S30: each minute takes its last from one source, its operations or its candle."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.sim.marca import CanalSucesos, Hueco, MarcaError, progreso
from kbot.sim.motor import MotorError, fuentes, minutos_vela
from tests.unit.sim.test_motor import (
    TIEMPOS,
    at,
    candles,
    market,
    op,
    plan,
    position,
    run,
    vela,
)

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
S = timedelta(seconds=1)
L, V = 2 * S, 20 * S  # the example of the second review of the design: V = 20 s


def t(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def gap_channel(d: float = 12, r: float | None = 70, velas=(), proofs_after: float = 70):
    """Proofs every second up to a = 10 s and from the reconnection on; one gap."""
    proofs = [t(s) for s in range(0, 11)]
    if r is not None:
        proofs += [t(s) for s in range(int(proofs_after), 400)]
    hueco = Hueco(t(10), t(d), None if r is None else t(r), tuple(velas))
    return CanalSucesos("last", tuple(proofs), (hueco,))


def candle(minute: int, released: float) -> tuple[datetime, datetime]:
    return (t(60 * minute), t(released))


def test_before_the_gap_is_known_nothing_changes() -> None:
    canal = gap_channel()
    assert progreso(canal, t(11), L, V) == t(9), "S29 | before d, the proofs: min(11, 30) - 2"


def test_the_progress_freezes_at_what_it_had_reached_when_the_gap_is_known() -> None:
    """a = 10, V = 20, L = 2, d = 12: it stays at 10, never at a + V - L = 28 (F5E3-03)."""
    canal = gap_channel(velas=(candle(0, 80), candle(1, 140)))
    assert progreso(canal, t(12), L, V) == t(10), "S29 | frozen at P_d = min(12, 30) - 2"
    assert progreso(canal, t(79), L, V) == t(10), "S29 | no candle yet: it does not move"


def test_each_resolved_minute_moves_it_and_the_last_gives_it_back_to_the_proofs() -> None:
    canal = gap_channel(velas=(candle(0, 80), candle(1, 140)))
    assert progreso(canal, t(80), L, V) == t(60), "S29 | the candle of minute 0: to 60"
    assert progreso(canal, t(139), L, V) == t(60), "S29 | minute 1 not resolved yet"
    assert progreso(canal, t(140), L, V) == t(138), "S29 | resolved: the proofs again"


def test_a_minute_resolved_out_of_order_does_not_jump() -> None:
    canal = gap_channel(velas=(candle(1, 90), candle(0, 150)))
    assert progreso(canal, t(100), L, V) == t(10), "S29 | minute 1 alone does not move it"
    assert progreso(canal, t(150), L, V) == t(148), "S29 | both resolved"


def test_known_late_it_freezes_at_a_plus_v_minus_l() -> None:
    canal = gap_channel(d=40, r=70)
    assert progreso(canal, t(40), L, V) == t(28), "S29 | P_d = min(40, 30) - 2"


def test_while_it_lasts_the_candles_do_not_give_it_back() -> None:
    canal = gap_channel(r=None, velas=(candle(0, 80), candle(1, 140), candle(2, 200)))
    assert progreso(canal, t(300), L, V) == t(180), "S29 | the resolved minutes, no further"


def test_a_candle_after_24_hours_never_resolves_its_minute() -> None:
    """§7.2.8 rules the simulator: after 24 h only the owner resolves it (F5E3-06)."""
    late = 60 + 24 * 3600 + 1
    canal = gap_channel(velas=(candle(0, late), candle(1, 140)))
    assert progreso(canal, t(late + 10), L, V) == t(10), "S29 | a candle at 24 h and 1 s"
    on_time = gap_channel(velas=(candle(0, 60 + 24 * 3600), candle(1, 140)))
    assert progreso(on_time, t(60 + 24 * 3600), L, V) is not None
    assert progreso(on_time, t(60 + 24 * 3600), L, V) > t(60), "S29 | at 24 h it resolves"


def test_a_gap_is_known_after_its_last_proof_and_reconnected_after_that() -> None:
    with pytest.raises(MarcaError):
        Hueco(t(10), t(9))
    with pytest.raises(MarcaError):
        Hueco(t(10), t(12), t(11))
    with pytest.raises(MarcaError):
        Hueco(t(10), t(12), t(70), ((t(30), t(80)),))


@settings(max_examples=300, deadline=None)
@given(
    a=st.integers(5, 100),
    known=st.integers(0, 60),
    back=st.one_of(st.none(), st.integers(0, 200)),
    delays=st.lists(st.one_of(st.none(), st.integers(15, 400)), min_size=6, max_size=6),
)
def test_the_progress_never_goes_back_and_never_skips_an_unresolved_minute(
    a: int, known: int, back: int | None, delays: list[int | None]
) -> None:
    d = a + known
    r = None if back is None else d + back
    first = (a - 2) // 60
    velas = tuple(
        candle(first + i, 60 * (first + i + 1) + delay)
        for i, delay in enumerate(delays)
        if delay is not None
    )
    proofs = [t(s) for s in range(0, a + 1)]
    if r is not None:
        proofs += [t(s) for s in range(r, r + 600)]
    canal = CanalSucesos("last", tuple(proofs), (Hueco(t(a), t(d), t(r) if r else None, velas),))
    previous = None
    for second in range(0, (r or d) + 700, 7):
        now = t(second)
        value = progreso(canal, now, L, V)
        if value is None:
            continue
        assert value <= now - L, "S29 | never ahead of t - L"
        if previous is not None:
            assert value >= previous, "S29 | it never goes back"
        previous = value
        if now >= t(d):
            hueco = canal.huecos[0]
            if not hueco.resuelto(now, L):
                end = hueco.resuelto_hasta(now, L)
                limit = max(min(t(d), t(a) + V) - L, end or T0)
                assert value <= limit, "S29 | it never passes an unresolved minute"


# One source per minute (S30) ------------------------------------------------------------------


def gapped(ops, velas, d: float, r: float | None, a: float = 90):
    """The market of test_motor with a gap of its last: proofs up to a and from r on. With
    a = 90 and L = 2 the gap starts in minute 1, after the supervision began (1.7 s)."""
    proofs = [at(s) for s in range(0, int(a) + 1)]
    if r is not None:
        proofs += [at(s) for s in range(int(r), 400)]
    resolved = tuple((v.minuto, v.disponible_en) for v in velas)
    hueco = Hueco(at(a), at(d), None if r is None else at(r), resolved)
    canal = CanalSucesos("last", tuple(proofs), (hueco,))
    return replace(market(ops), velas=tuple(velas), canales=(canal,))


def test_the_minutes_of_a_known_gap_take_their_candle() -> None:
    m = gapped(
        [op(1, 100, "96")], [vela(1, "100", "94", 135), vela(3, "100", "99", 250)], d=100, r=130
    )
    assert minutos_vela(m, at(99), TIEMPOS.L) == frozenset(), "S30 | before d, no candle minute"
    assert minutos_vela(m, at(100), TIEMPOS.L) == frozenset({at(60), at(120)}), (
        "S30 | from the minute of a - L to that of r"
    )
    ops, velas = fuentes(m, at(260), TIEMPOS.L)
    assert ops == [] and [v.minuto for v in velas] == [at(60)], (
        "S30 | the operation of a candle minute is not taken, nor a candle outside the gap"
    )


def test_an_open_gap_takes_the_candle_up_to_now() -> None:
    m = gapped([], [], d=100, r=None)
    assert minutos_vela(m, at(250), TIEMPOS.L) == frozenset({at(60), at(120), at(180), at(240)}), (
        "S30 | while it lasts, up to the minute of hasta"
    )


def test_the_stop_of_a_gap_minute_triggers_with_its_candle() -> None:
    """The stop at 95 crossed only in the gap (the low of minute 1, 94): the candle triggers
    it at its release."""
    velas = [vela(1, "100", "94", 135), vela(2, "99", "96", 195)]
    sim = run(position(), plan(), gapped([op(1, 10, "96")], velas, d=100, r=130))
    assert sim.disparo is not None and sim.disparo.instante == at(135), (
        "S30 | the candle of minute 1 triggers it at its release"
    )


def test_an_operation_used_before_the_gap_was_known_gives_way_to_the_candle_after() -> None:
    """a = 95, so a - L = 93 is in minute 1. Before d = 100 the operation of 92 s (received at
    94, before a) triggers the stop; once the gap is known, minute 1 takes its candle."""
    m = gapped([op(1, 92, "94")], [vela(1, "100", "93", 135)], d=100, r=130, a=95)
    before = run(position(), plan(), m, until=99)
    assert before.disparo is not None and before.disparo.cruce == at(92), (
        "S30 | before d, the operation"
    )
    after = run(position(), plan(), m, until=200)
    assert after.disparo is not None and after.disparo.instante == at(135), (
        "S30 | after d, the candle of its minute"
    )


def test_the_target_of_a_gap_minute_executes_with_its_candle() -> None:
    m = gapped([], [vela(2, "111", "99", 195)], d=100, r=150)
    sim = run(position(), plan(), m, until=300)
    targets = [s for s in sim.asentados if s.suceso.startswith("objetivo:")]
    assert targets and targets[0].suceso.startswith("objetivo:vela:"), (
        "S30 | the candle of the gap minute 2 executes the target"
    )


def test_both_sources_without_a_gap_are_still_refused() -> None:
    m = replace(candles([vela(0, "100", "99", 61)]), operaciones=(op(1, 10, "96"),))
    with pytest.raises(MotorError):
        run(position(), plan(), m)


def test_the_first_released_crossing_triggers_the_stop() -> None:
    """An operation of minute 0 crosses at 50 s, before the gap; the candle of minute 1 too,
    released later: the operation triggers it. And the other way round after the gap."""
    first = gapped([op(1, 50, "94")], [vela(1, "100", "93", 135)], d=100, r=130)
    sim = run(position(), plan(), first)
    assert sim.disparo is not None and sim.disparo.cruce == at(50), "S30 | the operation first"
    later = gapped([op(1, 200, "94")], [vela(1, "100", "93", 135)], d=100, r=130)
    sim = run(position(), plan(), later)
    assert sim.disparo is not None and sim.disparo.instante == at(135), "S30 | the candle first"


def test_the_first_released_crossing_executes_the_target() -> None:
    m = gapped([op(1, 50, "111")], [vela(2, "112", "99", 195)], d=100, r=150)
    sim = run(position(), plan(), m, until=300)
    targets = [s for s in sim.asentados if s.suceso.startswith("objetivo:")]
    assert targets and targets[0].suceso == "objetivo:op:1", "S30 | the operation of 50 s first"
