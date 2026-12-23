"""The fault model of the management (02 §7.4.10): late candles, lost evaluations and
restarts. Rules P5 (the stop only gets closer, to the closest of all) and P6 (each cause is
recorded once and gives at most one effect, with the same key after a restart)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.puente.gestion import Vida, gestionar
from tests.unit.puente.datos import at, estados, fila, velas
from tests.unit.puente.test_gestion import Gestora, leida

CANDLES = [at(5 + 5 * i) for i in range(6)]  # 12:05 to 12:30, all after the entry
STEPS = 28  # evaluations at 12:08:30 to 12:35:30
ROWS = [fila(m, "100") for m in range(41)]
STATES = estados(41)


@st.composite
def worlds(draw):
    invalid = draw(st.sets(st.sampled_from(CANDLES), max_size=2))
    trail = draw(
        st.dictionaries(st.sampled_from(CANDLES), st.sampled_from([85.0, 92.0, 95.0, 97.5, 101.0]))
    )
    limit = draw(st.none() | st.sampled_from([at(20), at(33)]))
    evaluated = draw(st.lists(st.booleans(), min_size=STEPS, max_size=STEPS))
    delays = draw(st.lists(st.integers(0, 3), min_size=STEPS, max_size=STEPS))
    return invalid, trail, limit, evaluated, delays


@settings(max_examples=200, deadline=None)
@given(worlds())
def test_the_management_under_faults(world) -> None:
    invalid, trail, limit, evaluated, delays = world
    ficha = Gestora(invalid=invalid, trail=trail, limit=limit)
    vida, stop, visible = Vida("p1", leida(), at(7)), D("90"), 0
    keys: set[str] = set()
    seen: set[tuple[str, object]] = set()
    cierres = 0
    schedule = [(at(8 + k, 30), delays[k]) for k in range(STEPS) if evaluated[k]]
    for e, delay in [*schedule, (at(40, 30), 0)]:
        corte = e - timedelta(seconds=15)
        # The minutes visible at the cut, late by ``delay`` and never forgotten.
        visible = max(visible, (e - at()) // timedelta(minutes=1) - delay)
        held = velas(ROWS[:visible], STATES[:visible], corte)
        args = (ficha, D("1"), stop, held, e, e, corte)
        g = gestionar(vida, *args)
        assert gestionar(vida, *args) == g, "P6 | a restart gives the same effects and keys"
        for causa in g.causas:
            if causa.vela is not None:
                assert (causa.tipo, causa.vela) not in seen, "P6 | each candle is one cause"
                seen.add((causa.tipo, causa.vela))
        for efecto in g.efectos:
            assert efecto.clave not in keys, "P6 | one effect per key"
            keys.add(efecto.clave)
            if efecto.intent.kind == "acercar_stop":
                assert efecto.intent.new_stop > stop, "P5 | only closer"
                stop = efecto.intent.new_stop
            else:
                cierres += 1
        vida = g.vida
    assert cierres <= 1, "P6 | one cierre per life"
    assert {v for t, v in seen if t == "invalidacion"} == invalid, "P6 | no invalidation lost"
    best = max([D("90"), *(D(str(v)) for v in trail.values())])
    if cierres == 0:
        assert stop == best, "P5 | the closest of all, whatever the evaluations"
    else:
        assert stop <= best, "P5 | never beyond what was proposed"
