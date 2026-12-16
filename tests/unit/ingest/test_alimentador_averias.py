"""The fault model of the recorder's adapter (02 §7.3.13, F5-E3c c2): proofs and messages
that make no row, disconnections told late and from any last proof, reconnections, stalls of
the process and batches, of both markets, combined on a clock that only goes forward.
Whatever the order, the feed never refuses what the adapter gives it, every message that
makes no row is an anomaly, and the disconnections written are exactly one per fall of a
connection that was up, from its last proof since it came up (rules R7 to R9, as in
``test_alimentador.py``). The model never reads the code: it keeps its own state."""

from __future__ import annotations

import os
from typing import Any

from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from kbot.ingest.alimentador import Alimentador
from kbot.ingest.alimento import Alimento, Desconexion
from tests.unit.ingest.alimento_comun import T0, UNIVERSO, at

SHRINK = os.environ.get("KBOT_SIM_SHRINK", "1") == "1"
SETTINGS = settings(
    max_examples=int(os.environ.get("KBOT_SIM_EXAMPLES", "300")),
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    phases=tuple(p for p in Phase if SHRINK or p not in (Phase.shrink, Phase.explain)),
)
MARKETS = ["SPOT", "FUTURES"]

STEP = st.one_of(
    st.tuples(st.just("proof"), st.sampled_from(MARKETS), st.booleans()),
    # the stream's last proof, some time back: before it came up, or before the last fall
    st.tuples(st.just("down"), st.sampled_from(MARKETS), st.sampled_from([0, 1, 30, 300, 9000])),
    st.tuples(st.just("up"), st.sampled_from(MARKETS)),
    st.tuples(st.just("stall"), st.integers(1, 1000)),
    st.tuples(st.just("batch")),
)
# centiseconds forward, never zero: two events of the streams never share their instant
STEPS = st.lists(st.tuples(st.integers(1, 200), STEP), max_size=60)


def _t(cs: int) -> Any:
    return at(cs / 100)


@SETTINGS
@given(STEPS)
def test_r7_r8_r9_the_adapter_in_any_order_of_its_streams(
    steps: list[tuple[int, tuple[Any, ...]]],
) -> None:
    feed = Alimento(T0)
    feed.universo(UNIVERSO)
    a = Alimentador(feed)
    up: dict[str, int | None] = dict.fromkeys(MARKETS)  # when it came up, in the model
    alive: dict[str, int | None] = dict.fromkeys(MARKETS)  # its last proof since then
    expected: list[Desconexion] = []
    written: list[Desconexion] = []
    junk = 0
    now = 0

    def flush() -> None:
        a.frontera(_t(now))
        lote = feed.lote()
        if lote is not None:
            feed.escrito(lote)
            written.extend(lote.desconexiones)

    for dt, step in [*steps, (1, ("batch", "the last"))]:
        now += dt
        try:
            if step[0] == "proof":
                _, market, makes_no_row = step
                if makes_no_row:
                    a.mensaje(market, {"T": f"kline.{market}", "d": {"s": "BTC-USDT"}}, _t(now))
                    junk += 1
                else:
                    a.control(market, _t(now))
                alive[market] = now
            elif step[0] == "down":
                _, market, back = step
                last = max(now - back, -100)  # never before the start of the model
                a.estado(market, "disconnected", _t(last), "ConnectionClosed: x", _t(now))
                came_up = up[market]
                if came_up is not None:
                    began = max(last, came_up)
                    expected.append(Desconexion(market, _t(began), _t(now), "desconexion"))
                    up[market] = None
            elif step[0] == "up":
                market = step[1]
                a.estado(market, "connected", _t(now), "wss://", _t(now))
                up[market] = alive[market] = now
            elif step[0] == "stall":
                end = now + step[1]
                a.parada(_t(now), _t(end))
                for market in MARKETS:
                    came_up, proof = up[market], alive[market]
                    if came_up is None or proof is None:
                        continue
                    began = max(min(now, proof), came_up)
                    expected.append(Desconexion(market, _t(began), _t(end), "proceso_detenido"))
                    up[market] = alive[market] = end
                now = end
            else:
                if len(step) > 1:  # past the next whole second: everything sealed
                    now = (now // 100 + 2) * 100
                flush()
        except Exception as exc:
            raise AssertionError(
                f"R8, R9 | {step} at {now} cs refused: {type(exc).__name__}: {exc}"
            ) from exc
    assert a.anomalias == junk, f"R7 | anomalies {a.anomalias}, messages with no row {junk}"
    for market in MARKETS:
        mine = [d for d in expected if d.market == market]
        got = [d for d in written if d.market == market]
        assert got == mine, f"R8 | {market}: written {got}, expected {mine}"
