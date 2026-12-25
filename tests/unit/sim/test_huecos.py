"""The gaps of the feed in the simulator (02 §7.3.6, F5-E3). Rule S29: the mark never skips a
gap; rule S30: each minute takes its last from one source, its operations or its candle."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.sim.alternativas import mundos
from kbot.sim.marca import CanalSucesos, Hueco, MarcaError, admitida, progreso
from kbot.sim.motor import MotorError, TasaFunding, ValorMark, fuentes, minutos_vela
from kbot.sim.ordenes import Operacion
from tests.unit.sim.reglas import admite
from tests.unit.sim.test_alternativas import _tagged, discrepant
from tests.unit.sim.test_motor import (
    TIEMPOS,
    Q,
    at,
    candles,
    market,
    op,
    plan,
    position,
    received,
    run,
    vela,
)
from tests.unit.sim.test_resultado import minute, series
from tests.unit.sim.test_vivo import first, step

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
    # As the feed gives them: a candle of the gap is released at d at the earliest.
    velas = [replace(v, t_lib=max(v.t_lib, at(d))) for v in velas]
    canal = CanalSucesos("last", tuple(proofs), (hueco,))
    return replace(market(ops), velas=tuple(velas), canales=(canal,))


def test_the_minutes_of_a_known_gap_take_their_candle() -> None:
    m = gapped(
        [op(1, 100, "96")], [vela(1, "100", "94", 135), vela(3, "100", "99", 250)], d=100, r=130
    )
    assert minutos_vela(m, at(99), TIEMPOS.L) == {}, "S30 | before d, no candle minute"
    assert minutos_vela(m, at(100), TIEMPOS.L) == {at(60): at(100), at(120): at(100)}, (
        "S30 | from the minute of a - L to that of r, each with its d"
    )
    ops, velas = fuentes(m, at(260), TIEMPOS.L)
    assert ops == [] and [v.minuto for v in velas] == [at(60)], (
        "S30 | the operation of a candle minute is not taken, nor a candle outside the gap"
    )


def test_an_open_gap_takes_the_candle_up_to_now() -> None:
    m = gapped([], [], d=100, r=None)
    assert set(minutos_vela(m, at(250), TIEMPOS.L) or ()) == {at(60), at(120), at(180), at(240)}, (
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


def released_at(seq: int, tau: float, price: str, released: float) -> Operacion:
    return Operacion(at(tau), D(price), seq, at(released), at(released))


def test_an_operation_processed_before_the_gap_was_known_stays_after_it() -> None:
    """a = 95, so a - L = 93 is in minute 1. Before d = 100 the operation of 92 s (released at
    94) triggers the stop; once the gap is known it stays (C1), and the candle of minute 1,
    compatible, changes nothing (02 §7.3.6)."""
    m = gapped([op(1, 92, "94")], [vela(1, "100", "93", 135)], d=100, r=130, a=95)
    before = run(position(), plan(), m, until=99)
    assert before.disparo is not None and before.disparo.cruce == at(92), (
        "S30 | before d, the operation"
    )
    after = run(position(), plan(), m, until=200)
    assert after.disparo is not None and after.disparo.cruce == at(92), (
        "S30 | what was processed before d stays: the operation still triggers it"
    )


def test_an_operation_released_at_d_stays_and_one_released_after_gives_way() -> None:
    """Released at d itself it was processed with the progress of d (P_d); released after,
    its minute takes the candle."""
    velas = [vela(1, "100", "93", 135)]
    at_d = gapped([released_at(1, 92, "94", 100)], velas, d=100, r=130, a=95)
    sim = run(position(), plan(), at_d, until=200)
    assert sim.disparo is not None and sim.disparo.cruce == at(92), (
        "S30 | released at d: it was processed then and stays"
    )
    after_d = gapped([released_at(1, 92, "94", 101)], velas, d=100, r=130, a=95)
    sim = run(position(), plan(), after_d, until=200)
    assert sim.disparo is not None and sim.disparo.instante == at(135), (
        "S30 | released after d: not taken, the candle of its minute triggers it"
    )


def test_a_minute_of_two_gaps_takes_the_d_of_the_first() -> None:
    """Two gaps share minute 2: its operations stay only if released by the first d."""
    proofs = [at(s) for s in range(0, 96)] + [at(s) for s in range(130, 141)]
    proofs += [at(s) for s in range(170, 400)]
    one = Hueco(at(95), at(100), at(130), ())
    two = Hueco(at(140), at(150), at(170), ())
    canal = CanalSucesos("last", tuple(proofs), (one, two))
    m = replace(market([op(1, 10, "96")]), velas=(vela(1, "100", "96", 135),), canales=(canal,))
    assert minutos_vela(m, at(200), TIEMPOS.L) == {
        at(60): at(100),
        at(120): at(100),
    }, "S30 | each minute with the d of the first gap that covers it"


def test_the_live_line_keeps_what_was_settled_before_the_gap() -> None:
    """The live engine (§7.2.3) through d: the trigger settled with the operation before the
    gap was known is never undone (C1); a candle that shows a crossing the operations did not
    have triggers it at its release, without touching what is settled (F5E3-03)."""
    p, pl = position(), plan()
    kept = gapped([op(1, 92, "94")], [vela(1, "100", "93", 135)], d=100, r=130, a=95)
    two = live(p, pl, kept, (99, 200))
    assert two.revision is None and two.linea.disparo is not None, (
        "S30 | a compatible candle opens no revision"
    )
    assert two.linea.disparo.cruce == at(92), "S30 | the settled trigger stays"
    new = gapped([op(1, 92, "97")], [vela(1, "100", "93", 135)], d=100, r=130, a=95)
    one = live(p, pl, new, (99,))
    assert one.linea.disparo is None, "S30 | before d the operations did not cross it"
    two = live(p, pl, new, (99, 200))
    assert two.revision is None and two.linea.disparo is not None, (
        "S30 | the crossing only the candle has triggers it"
    )
    assert two.linea.disparo.instante == at(135), "S30 | at the release of the candle"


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
    sim = _tagged("S30", lambda: run(position(), plan(), m, until=300))
    targets = [s for s in sim.asentados if s.suceso.startswith("objetivo:")]
    assert targets and targets[0].suceso == "objetivo:op:1", "S30 | the operation of 50 s first"


def live(p, pl, m, steps):
    """The live engine stepped at each instant; undoing what is settled is a broken S30."""
    try:
        paso = first(p, pl, m, steps[0])
        for until in steps[1:]:
            paso = step(paso, p, pl, m, until)
    except (MotorError, ValueError) as error:
        raise AssertionError(f"S30 | the live engine through a gap: {error}") from error
    return paso


@st.composite
def gap_worlds(draw):
    """A gap of the last with its candles and the operations around it, as plain numbers (a
    short example when it fails): what the feed would give. The operations after r are
    released once the gap is resolved (S29); every candle covers the operations of its
    minute, and may show more (what the gap hid)."""
    a = draw(st.integers(62, 170))
    d = a + draw(st.integers(0, 40))
    r = d + draw(st.integers(1, 60))
    taus = draw(st.sets(st.integers(2, 300), max_size=8))
    taus |= draw(st.sets(st.integers(max(2, a - 40), a), max_size=4))  # around the gap
    taus = sorted(x for x in taus if x <= a or x >= r)
    prices = {x: draw(st.integers(93, 112)) for x in taus}
    candles, resolved = [], 0
    for m in range((a - 2) // 60, r // 60 + 1):
        inside = [prices[x] for x in taus if x // 60 == m]
        extra = draw(st.lists(st.integers(92, 113), min_size=0 if inside else 1, max_size=2))
        released = 60 * (m + 1) + draw(st.integers(1, 30))
        resolved = max(resolved, released)
        candles.append((m, max(inside + extra), min(inside + extra), released))
    ops = [(x, prices[x], x + 2 if x <= a else max(x + 2, resolved)) for x in taus]
    steps = sorted(draw(st.sets(st.integers(3, 320), min_size=2, max_size=4)) | {d - 1})
    return a, d, r, tuple(ops), tuple(candles), tuple(steps)


def gap_market(a, d, r, ops, candles):
    return gapped(
        [released_at(i + 1, x, str(price), rel) for i, (x, price, rel) in enumerate(ops)],
        [vela(m, str(hi), str(lo), rel) for m, hi, lo, rel in candles],
        d=d,
        r=r,
        a=a,
    )


@settings(max_examples=60, deadline=None)
@given(gap_worlds())
def test_the_live_engine_goes_through_any_gap_without_undoing_what_is_settled(world) -> None:
    """Whatever the gap and the moments of the steps, the live engine never has to undo what
    it settled before the gap was known (C1, F5E3-03): each step books on what was booked."""
    a, d, r, ops, candles, steps = world
    live(position(), plan(), gap_market(a, d, r, ops, candles), steps)


def test_a_candle_of_a_gap_is_released_at_d_at_the_earliest() -> None:
    """The feed releases a candle of the gap at its disponible_en or at d, the later: released
    before, the live engine would meet at d a datum of an earlier step (S30)."""
    proofs = [at(s) for s in range(0, 98)] + [at(s) for s in range(123, 400)]
    hueco = Hueco(at(97), at(122), at(123), ((at(60), at(121)),))
    canal = CanalSucesos("last", tuple(proofs), (hueco,))
    m = replace(market([op(1, 57, "93")]), velas=(vela(1, "111", "111", 121),), canales=(canal,))
    try:
        fuentes(m, at(200), TIEMPOS.L)
    except MotorError:
        pass
    else:
        raise AssertionError("S30 | a candle of the gap released before d is refused")


def test_a_candle_written_before_the_gap_was_known_comes_at_d() -> None:
    """The example the random model found: the candle of minute 1, written at 121, crosses the
    target; the gap is known at 122. It comes to the live engine at 122, a datum of the step
    that knows it (122 + c), and never undoes the stop settled at 59 (C1)."""
    m = gap_market(97, 122, 123, ((57, 93, 59),), ((1, 111, 111, 121), (2, 92, 92, 181)))
    paso = live(position(), plan(), m, (3, 121, 122.5))
    assert paso.linea.disparo is not None and paso.linea.disparo.cruce == at(57), (
        "S30 | the stop settled at 59 stays"
    )
    assert paso.libre.sin_cota and paso.vivo.bloqueada, (
        "S30 | the candle may come before the stop, and nothing bounds that branch"
    )
    assert not paso.vivo.distinta and paso.revision is None, (
        "S38 | the free line does what is booked: only its evidence changes (S39)"
    )


# The first review of the code (F5E3A-01..04) ------------------------------------------------

DAY = 86400


def deadline_market(minute: int, low: str, high: str, came: float):
    """A gap from a = 10 to r = 70 (its minutes 0 and 1), the candle of ``minute`` come at
    ``came``, and a book for the stop then."""
    v = vela(minute, high, low, came)
    h = Hueco(at(10), at(12), at(70), ((v.minuto, v.disponible_en),))
    c = CanalSucesos("last", tuple(at(i) for i in (0, 10, 70, came)), (h,))
    books = [received("C1", 0), received("LATE", came)]
    m = replace(market([op(1, 3, "100")], books=books), velas=(v,), canales=(c,))
    return replace(m, pruebas_libro=(at(0), at(1), at(came))), h


@pytest.mark.parametrize("late", [-1, 0, 1])
def test_a_candle_come_after_24_hours_is_evidence_and_not_a_source(late: int) -> None:
    """F5E3A-01: the cursor and the engine share the deadline, that instant included."""
    came = 60 + DAY + late
    m, h = deadline_market(0, "94", "100", came)
    admitted = late <= 0
    assert admitida(at(0), at(came)) is admitted, "S29 | the deadline, that instant included"
    assert h.resuelto_hasta(at(came + 5), L) == (at(60) if admitted else None), (
        "S29 | the cursor takes the candle only within 24 h of its minute"
    )
    sim = run(position(), plan(target=None), m, came + 5)
    assert (sim.disparo is not None) is admitted and sim.posicion.cerrada is admitted, (
        "S30 | the stop with that candle only within 24 h: later it executes nothing"
    )
    m, _ = deadline_market(1, "99", "111", 60 + came)
    sim = run(position(), plan(), m, 60 + came + 5)
    targets = [s for s in sim.asentados if s.suceso.startswith("objetivo:vela:")]
    assert bool(targets) is admitted, "S30 | the target with that candle only within 24 h"
    assert m.velas, "S30 | the late candle stays in the market, evidence for the owner"


def test_a_candle_come_before_a_gap_known_late_counts_from_d() -> None:
    """F5E3A-01: the deadline is of its arrival; known more than 24 h after the minute, the
    gap releases the candle at d, and the cursor and the engine take it then."""
    d = 60 + DAY + 30
    v = replace(vela(0, "100", "94", 100), t_lib=at(d))
    h = Hueco(at(10), at(d), at(d + 10), ((v.minuto, v.disponible_en),))
    c = CanalSucesos("last", tuple(at(i) for i in (0, 10, d + 10)), (h,))
    books = [received("C1", 0), received("D", d)]
    m = replace(market([op(1, 3, "100")], books=books), velas=(v,), canales=(c,))
    m = replace(m, pruebas_libro=(at(0), at(1), at(d)))
    assert h.resuelto_hasta(at(d + 5), L) == at(60), "S29 | come in time, it resolves at d"
    sim = run(position(), plan(target=None), m, d + 5)
    assert sim.disparo is not None and sim.posicion.cerrada, "S30 | and it triggers the stop"


def test_a_gap_known_later_does_not_judge_the_candle_of_the_first() -> None:
    """F5E3A-02: two gaps share minute 0; its candle, released at 61 after the first d = 12,
    is the same source before the second is known (d = 70) and after."""
    v = vela(0, "100", "94", 61)
    h1 = Hueco(at(10), at(12), at(20), ((at(0), at(61)),))
    h2 = Hueco(at(58), at(70), at(75), ((at(0), at(61)),))
    proofs = tuple(at(i) for i in range(101))
    both = replace(
        market([op(1, 3, "100")]), velas=(v,), canales=(CanalSucesos("last", proofs, (h1, h2)),)
    )
    alone = replace(both, canales=(CanalSucesos("last", proofs, (h1,)),))
    for until in (65, 80, 100):
        try:
            got = fuentes(both, at(until), L)
        except MotorError as error:
            raise AssertionError(f"S30 | a candle released after its first d: {error}") from error
        assert got[1] == [v], "S30 | the candle of the minute, once"
        if until == 65:
            assert got == fuentes(alone, at(until), L), "S30 | the second gap, unknown, is nothing"


def late_target(rate: str, target: Operacion, came: float, steps: tuple[float, ...]):
    """F5E3A-03: a long of two contracts with its target at 110; a gap from a = 121.5 known
    at d = 125; the candle of minute 1 crosses the target and comes at ``came``; a funding at
    105 at ``rate``. The live line, stepped."""
    a, d = 121.5, 125
    v = vela(1, "111", "99", came)
    h = Hueco(at(a), at(d), at(130), ((at(60), at(came)), (at(120), at(190))))
    proofs = sorted({*(at(i) for i in range(122)), at(a), *(at(i) for i in range(130, 301))})
    c = CanalSucesos("last", tuple(proofs), (h,))
    m = market(
        [op(1, 3, "100"), target],
        books=[received("C1", 0), received("NEW", 200)],
        marks=[ValorMark(at(105), D(100), at(107))],
        funding=[TasaFunding(at(105), D(rate))],
    )
    return live(position(), plan(), replace(m, velas=(v,), canales=(c,)), steps)


def test_a_candle_known_later_with_an_earlier_target_crossing_opens_the_revision() -> None:
    """F5E3A-03: the target is a limit order in the market: the crossing of the candle stands
    in the economic order with the operation's, the line confirmed stays (C1), and the
    revision corrects only what is worse."""
    known = Operacion(at(121.2), D(111), 2, at(121.5), at(123.2))
    paid = late_target("-.001", known, 140, (124,))
    assert paid.linea.posicion.res == D("20.2"), "S30 | +20.2, the funding received"
    paso = late_target("-.001", known, 140, (124, 220))
    assert paso.revision is not None and paso.revision.desenlace == "corregida", (
        "S30 | the candle closes before the funding: +20, a correction of 0.2"
    )
    assert paso.revision.correccion is not None and paso.revision.correccion.funding == D("0.2"), (
        "S22 | the correction carries the funding of 0.2 with the sign of its difference"
    )
    paso = late_target(".001", known, 140, (124, 220))
    assert paso.revision is not None and paso.revision.desenlace == "confirmada", (
        "S30 | paying the funding the candle would be better: nothing is improved"
    )
    assert paso.linea.posicion.res == D("19.8"), "S30 | -0.2 paid, booked, stays"
    # The other order: the candle first, then an operation of minute 0 released at 300.
    earlier = Operacion(at(50), D(111), 2, at(299), at(300))
    paso = late_target("-.001", earlier, 140, (141, 320))
    assert paso.revision is not None and paso.revision.desenlace == "confirmada", (
        "S30 | both close before the funding: the same result"
    )
    paso = late_target(".001", earlier, 140, (141, 320))
    assert paso.revision is not None and paso.revision.desenlace == "conservada", (
        "S30 | booked the worst branch of the candle; the operation would be better: it stays"
    )
    assert paso.linea.posicion.res == D("19.8"), "S21 | -0.2 of funding paid, booked"


@pytest.mark.parametrize("late", [0, 1])
def test_a_candle_after_24_hours_opens_no_revision(late: int) -> None:
    """F5E3A-01 on the revision: at the deadline, the correction; a second after, nothing."""
    came = 120 + DAY + late
    known = Operacion(at(121.2), D(111), 2, at(121.5), at(123.2))
    paso = late_target("-.001", known, came, (124, came + 60))
    if late:
        assert paso.revision is None, "S30 | a candle come late corrects nothing by itself"
        assert paso.linea.posicion.res == D("20.2"), "S21 | +0.2 of funding received"
    else:
        assert paso.revision is not None and paso.revision.desenlace == "corregida", (
            "S30 | at the deadline it is still a source"
        )


@pytest.mark.parametrize("ops", [(), (op(1, 3, "100"),)])
def test_without_operations_the_gaps_still_choose_the_candles(ops) -> None:
    """F5E3A-04: a gap from a = 90 (minutes 1 and 2); the candle of minute 0, outside it,
    crosses the stop. With or without an operation that does nothing, only the candles of the
    gap are sources: before d none, after d the one of minute 1."""
    h = Hueco(at(90), at(100), at(130), ((at(60), at(135)),))
    c = CanalSucesos("last", tuple(at(i) for i in range(301)), (h,))
    outside = vela(0, "100", "94", 61)
    m = replace(market(list(ops)), velas=(outside, vela(1, "100", "99", 135)), canales=(c,))
    assert minutos_vela(m, at(200), L) == {at(60): at(100), at(120): at(100)}, (
        "S30 | the minutes of the gap, with or without operations"
    )
    sim = run(position(), plan(target=None), m, 200)
    assert sim.disparo is None and not sim.posicion.cerrada, (
        "S30 | the candle outside the gap is not a source"
    )
    m = replace(m, velas=(outside, vela(1, "100", "93", 135)))
    assert run(position(), plan(target=None), m, 99).disparo is None, "S30 | before d, nothing"
    sim = run(position(), plan(target=None), m, 200)
    assert sim.disparo is not None and sim.disparo.cruce >= at(60), (
        "S30 | after d, the candle of the gap"
    )


def test_candles_without_a_gap_need_the_replay_with_candles_only() -> None:
    m = replace(market([]), velas=(vela(0, "100", "94", 61),))
    try:
        run(position(), plan(target=None), m)
    except MotorError:
        pass
    else:
        raise AssertionError("S30 | candles without a gap, and not said to be the only source")
    assert run(position(), plan(target=None), replace(m, solo_velas=True)).disparo is not None, (
        "S30 | said expressly, every candle is a source"
    )


def test_a_candle_after_24_hours_gives_no_version_to_the_alternatives() -> None:
    """F5E3A-01 on the revisions: in a minute of a gap whose candle came after the deadline,
    the versions of a discrepancy are those of a minute without its candle, released at the
    end of the minute: the target could have sold at 110 there, and the position open at the
    end would be closed, another residual state without a bound."""
    came = 120 + DAY + 1
    h = Hueco(at(90), at(100), at(130), ((at(60), at(came)),))
    c = CanalSucesos("last", tuple(at(i) for i in range(301)), (h,))
    m = replace(market([op(1, 3, "100")]), velas=(vela(1, "100", "99", came),), canales=(c,))
    s = series({minute(1): discrepant(("99", "99"), ("101", "111"))})
    for until in (300, came + 10):  # before the late candle comes, and with it already there
        with admite("S30"):
            found = mundos(position(), plan(), m, TIEMPOS, Q, at(until), 24, s)
        assert found.dudosos == {(minute(1), "objetivo")} and not found.acotados, (
            f"S30 | {until}: the version of the minute without its late candle sells at 110"
        )
