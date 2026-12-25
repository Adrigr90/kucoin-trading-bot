"""The releases of many observations, looked up (``marca.Liberador``), against ``marca.t_lib`` one
by one: rule S18."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.sim.marca import Canal, CanalPeriodico, CanalSucesos, Hueco, Liberador, t_lib

T0 = datetime(2026, 12, 25, 10, tzinfo=UTC)
S = timedelta(seconds=1)
L = 2 * S

instants = st.integers(0, 600).map(lambda n: T0 + n * S / 2)


@st.composite
def channels(draw: st.DrawFn) -> tuple[Canal, ...]:
    proofs = tuple(sorted(draw(st.sets(instants, max_size=40))))
    gaps: list[Hueco] = []
    for _ in range(draw(st.integers(0, 2))):
        after = gaps[-1].r if gaps else T0
        if after is None:
            break
        a = after + draw(st.integers(0, 60)) * S
        d = a + draw(st.integers(0, 40)) * S
        r = draw(st.none() | st.integers(0, 60).map(lambda n, d=d: d + n * S))
        candles: tuple[tuple[datetime, datetime], ...] = ()
        if r is not None:
            first, final = Hueco(a, d, r).minutos(L)
            assert final is not None
            count = (final - first) // timedelta(minutes=1) + 1
            came = draw(st.lists(st.none() | st.integers(0, 200), min_size=count, max_size=count))
            minutes = [first + n * timedelta(minutes=1) for n in range(count)]
            candles = tuple(
                (m, m + timedelta(minutes=1) + n * S)
                for m, n in zip(minutes, came, strict=True)
                if n is not None
            )
        gaps.append(Hueco(a, d, r, candles))
    # the last proof of a cut connection is that of its gap, and the next one comes with ``r``
    kept = tuple(p for p in proofs if not any(g.a < p and (g.r is None or p < g.r) for g in gaps))
    last = CanalSucesos("last", kept, tuple(gaps))
    if not draw(st.booleans()):
        return (last,)
    values = draw(st.lists(st.tuples(instants, st.integers(0, 60)), max_size=30))
    arrived = sorted(((tau, tau + n * S / 2) for tau, n in values), key=lambda v: v[1])
    return last, CanalPeriodico("mark", tuple(arrived))


@settings(max_examples=400, deadline=None)
@given(
    channels(),
    st.lists(st.tuples(instants, st.integers(0, 60)), min_size=1, max_size=20),
    st.sampled_from([(2, 20), (2, 3), (1, 60)]),
)
def test_the_releases_are_those_of_the_mark(
    canales: tuple[Canal, ...], seen: list[tuple[datetime, int]], times: tuple[int, int]
) -> None:
    L, V = (n * S for n in times)
    liberar = Liberador(canales, L, V)
    for tau, n in seen:
        came = tau + n * S / 2
        want = t_lib(tau, came, canales, L, V)
        got = liberar(tau, came)
        assert got == want, f"S18 | {tau} received at {came}: {got}, not {want}"


def test_the_candle_of_a_gap_releases_before_the_proofs_do() -> None:
    """The last minute of the gap ends in its candle: what happened just before is known with it,
    and not ``L`` after it happened."""
    minutes = tuple((T0 + 60 * k * S, T0 + 60 * (k + 1) * S) for k in (-1, 0, 1))
    gap = Hueco(T0, T0 + 3 * S, T0 + 63 * S, minutes)
    proofs = (T0, *(T0 + n * S for n in range(63, 200)))
    channel = CanalSucesos("last", proofs, (gap,))
    liberar = Liberador((channel,), L, 20 * S)
    for tau, want in ((119, 120), (120, 120), (121, 123)):
        got = liberar(T0 + tau * S, T0 + tau * S)
        assert got == T0 + want * S, f"S18 | of {tau} s: {got}, and not at {want} s"
        one = t_lib(T0 + tau * S, T0 + tau * S, (channel,), L, 20 * S)
        assert got == one, f"S18 | of {tau} s: {got}, and one by one {one}"
