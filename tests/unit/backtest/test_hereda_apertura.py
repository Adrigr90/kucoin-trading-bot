"""KS3 in the engine of the F3 (02 §7.12.5 and §7.12.6, F5K2-03): where the open of a candle is the
close of the one before, an extreme that is not past it proves no trade. Up to what the calibration
of ``T_max`` takes of it: the duration, and whether it is censored."""

from __future__ import annotations

from datetime import timedelta
from fractions import Fraction

import pytest

from kbot.backtest.position import ExitReason, Trade, simulate
from kbot.strategies.rules import LONG, SHORT, LevelExit, level_exit
from tests.unit.backtest.support import MINUTE, at, decision, flat
from tests.unit.backtest.test_position import EXAMPLE, Stub, frames_of
from tools.calibracion.estadisticos import CENSURADA
from tools.calibracion.horizonte import Operacion, duration

# The candle of the design, and its mirror: it opens where the last one closed, past the target, and
# all its trades are on this side of it.
TRAZAS = {LONG: (120.0, 120.0, 100.0, 100.0), SHORT: (80.0, 100.0, 80.0, 100.0)}


@pytest.mark.parametrize("d", [LONG, SHORT])
@pytest.mark.parametrize(
    ("extreme", "target", "inherited", "touched"),
    [
        (20, 10, 20, False),  # it only comes from there
        (20, 10, 21, False),  # nor if the extreme is not even the open
        (20, 10, 19, True),  # a trade past the open, and past the target
        (20, 20, 19, True),  # touching the target is enough
        (20, 21, 19, False),
        (20, 10, None, True),  # KuCoin's: its open is its first trade
        (20, None, 19, False),
    ],
)
def test_the_extreme_has_to_be_past_the_open(
    d: int, extreme: int, target: int | None, inherited: int | None, touched: bool
) -> None:
    def price(distance: int | None) -> float | None:
        return None if distance is None else 100.0 + d * distance

    top, near = price(extreme), price(-1)
    assert top is not None and near is not None
    low, high = min(top, near), max(top, near)
    stop = 100.0 - d * 50
    found = level_exit(d, low, high, stop, price(target), price(inherited))
    assert found is (LevelExit.TARGET if touched else None), "KS3"
    stopped = level_exit(d, low, high, near, price(target), price(inherited))
    assert stopped is LevelExit.STOP, "KS3: the stop does not change, and it goes first"


def played(d: int, hereda: bool, after: bool) -> Trade:
    """In at 100 with the target at 10. The trace an hour later, and ``after`` a real crossing."""
    calm = (100.0, 101.0, 99.0, 100.0)
    changes = {at(10) + i * MINUTE: calm for i in range(180)}
    changes[at(11)] = TRAZAS[d]
    if after:
        far = 100.0 + d * 12
        changes[at(12)] = (100.0, max(100.0, far), min(100.0, far), 100.0)
    minutes = flat(at(10), 180, changes=changes)
    chosen = decision("tendencia", d, at(10, 20, 15), opened=at(10), stop=100.0 - d * 60)
    stub = Stub(target=100.0 + d * 10)
    done = simulate(
        stub, frames_of(minutes, at(13)), chosen, at(13), EXAMPLE, hereda_apertura=hereda
    )
    assert done.trade is not None
    return done.trade


@pytest.mark.parametrize("d", [LONG, SHORT])
def test_a_crossing_that_was_not_one_does_not_shorten_the_trade(d: int) -> None:
    def said(trade: Trade) -> Operacion:
        return Operacion(
            trade.market, trade.entry_minute, trade.exit_minute, trade.exit_reason.value
        )

    before = played(d, hereda=False, after=True)
    assert (before.exit_reason, before.exit_minute) == (ExitReason.TARGET, at(11)), "KS1"
    real = played(d, hereda=True, after=True)
    assert (real.exit_reason, real.exit_minute) == (ExitReason.TARGET, at(12)), "KS3"
    minutes = (at(12) - real.entry_minute + MINUTE) / timedelta(seconds=1)
    assert duration(said(real)) == Fraction(int(minutes)), "KS3"
    never = played(d, hereda=True, after=False)
    assert never.exit_reason is ExitReason.LIQUIDATION, "KS3"
    assert duration(said(never)) is CENSURADA, "KS3"
