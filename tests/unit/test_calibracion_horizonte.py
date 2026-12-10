"""T_max per family and version (02 §6.11.6), checked against an independent oracle."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta

import pytest

from tools.calibracion.horizonte import Operacion, duration, t_max

T0 = datetime(2025, 3, 1, tzinfo=UTC)


def _trade(
    minutes: int, reason: str = "stop", market: str = "FUTURES", start: int = 0
) -> Operacion:
    entry = T0 + timedelta(minutes=start)
    return Operacion(market, entry, entry + timedelta(minutes=minutes), reason)


def _oracle(trades: list[Operacion]) -> int | None:
    """Sort by occupied minutes with the forced exits last; take the ceil(0.99 n)-th."""
    if len(trades) < 100:
        return None
    keyed = sorted(
        (
            math.inf
            if t.exit_reason == "liquidacion_fin_de_ventana"
            else (t.exit_minute - t.entry_minute).total_seconds() + 60
        )
        for t in trades
    )
    chosen = keyed[math.ceil(len(trades) * 99 / 100) - 1]
    return None if chosen == math.inf else math.ceil(chosen / 3600) * 3600


def test_the_same_minute_lasts_sixty_seconds_never_zero() -> None:
    assert duration(_trade(0)) == 60
    assert duration(_trade(59, "objetivo")) == 3600
    with pytest.raises(ValueError):
        duration(_trade(-1))
    with pytest.raises(ValueError):
        duration(_trade(1, "otra"))


def test_natural_and_forced_exits() -> None:
    natural = [
        _trade(m, reason)
        for m, reason in zip(
            range(1, 100), ["stop", "objetivo", "invalidacion", "tiempo"] * 25, strict=False
        )
    ]
    result = t_max([*natural, _trade(5000, "liquidacion_fin_de_ventana")])
    # the 99th of 100 is the natural exit of 99 minutes: 6000 s, up to 2 h
    assert (result.seconds, result.trades, result.censored) == (7200, 100, 1)
    two_forced = t_max([*natural[:98], *[_trade(1, "liquidacion_fin_de_ventana")] * 2])
    assert (two_forced.seconds, two_forced.reason) == (None, "cuantil_en_censurada")


def test_too_few_trades_give_no_horizon() -> None:
    assert t_max([]).reason == "menos_de_100_operaciones"
    assert t_max([_trade(10)] * 99).reason == "menos_de_100_operaciones"
    assert t_max([_trade(10)] * 100).seconds == 3600
    with pytest.raises(ValueError):
        t_max([_trade(10, market="SPOT")] * 100)


def test_two_spans_with_a_position_open_at_the_cut_of_each() -> None:
    first = [_trade(30 + i, start=i) for i in range(60)] + [
        _trade(600, "liquidacion_fin_de_ventana", start=59)
    ]
    second = [_trade(200 + i, start=10_000 + i) for i in range(60)] + [
        _trade(900, "liquidacion_fin_de_ventana", start=10_059)
    ]
    result = t_max([*first, *second])
    assert result.censored == 2 and result.seconds == _oracle([*first, *second])


@pytest.mark.parametrize("seed", range(30))
def test_an_independent_oracle_gives_the_same_result_or_the_same_absence(seed: int) -> None:
    rng = random.Random(seed)
    trades = [
        _trade(
            rng.randrange(0, 3000),
            rng.choice(
                ["stop", "objetivo", "tiempo", "liquidacion_fin_de_ventana"]
                if rng.random() < 0.3
                else ["stop"]
            ),
        )
        for _ in range(rng.randrange(90, 400))
    ]
    assert t_max(trades).seconds == _oracle(trades)
