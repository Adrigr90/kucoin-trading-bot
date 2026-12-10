"""Missing data gives a named reason and no number; the governing tier table; capacity borders."""

from __future__ import annotations

from decimal import Decimal

import pytest

from kbot.risk import liquidation
from kbot.risk.exposure import capacities
from kbot.risk.quantize import Trace
from kbot.risk.sizing import size_entry
from kbot.risk.snapshot import RiskTier, RiskTierTable
from kbot.risk.valuation import value_account
from tests.unit.risk.support import (
    LIMITS,
    TIERS,
    D,
    futures_instrument,
    futures_position,
    params,
    snapshot,
    spot_instrument,
)


def _size(instrument, direction=1, stop="59100", family="tendencia", **changes):
    p = params(**changes)
    snap = snapshot((instrument,))
    valuation = value_account(snap, p, LIMITS, Trace())
    return size_entry(
        snap,
        valuation,
        symbol=instrument.symbol,
        direction=direction,
        stop=D(stop),
        family=family,
        strategy_version="v",
        params=p,
        limits=LIMITS,
        trace=Trace(),
    )


@pytest.mark.parametrize(
    ("instrument", "changes", "family", "reason"),
    [
        (futures_instrument(), {"g_1m": {}, "b_d": {}}, "tendencia", "parametro_ausente: g_1m"),
        (futures_instrument(), {"b_d": {}}, "tendencia", "parametro_ausente: b_d"),
        (futures_instrument(), {}, "scalping", "parametro_ausente: t_max[scalping v]"),
        (futures_instrument(tiers=None), {}, "tendencia", "parametro_ausente: tabla_de_tramos"),
        (futures_instrument(cap=None), {}, "tendencia", "tope_funding_ausente"),
        (futures_instrument(taker=None), {}, "tendencia", "comision_no_verificada"),
        (futures_instrument(atr=None), {}, "tendencia", None),
        (futures_instrument(age=120), {}, "tendencia", "precio_no_fresco"),
    ],
)
def test_missing_data_gives_a_reason_and_no_quantity(instrument, changes, family, reason) -> None:
    result = _size(instrument, family=family, **changes)
    assert result.quantity is None
    if reason is not None:
        assert result.reason.startswith(reason)


def test_spot_has_no_shorts_and_the_stop_must_be_on_the_loss_side() -> None:
    assert _size(spot_instrument(), direction=-1, stop="3100").reason == "spot_sin_cortos"
    assert _size(spot_instrument(), stop="3100").reason == "stop_del_lado_equivocado"


def test_the_quantity_is_maximal() -> None:
    result = _size(futures_instrument())
    assert result.quantity == D("48") and result.next_step_fits is False
    spot = _size(spot_instrument(), stop="2940")
    assert spot.quantity == D("0.7337") and spot.next_step_fits is False


def _check(tiers, taker="0.0006"):
    return liquidation.check(
        direction=1,
        entry_notional=D("30000"),
        quantity=D("1"),
        margin=D("600"),
        projected_funding=D("0"),
        stop=D("29723.6"),
        tier_value=D("30000"),
        tiers=tiers,
        taker_fee_rate=D(taker) if taker is not None else None,
        b_d=D("0.001"),
        g=D("0.002"),
        s_x_est=D("0.002"),
        m_safe=D("0.001"),
        tick=D("0.1"),
        trace=Trace(),
    )


def test_the_tier_table_of_the_position_governs_and_missing_data_is_not_evaluable() -> None:
    older = RiskTierTable(
        table_id="xbt-0",
        tiers=(
            RiskTier(
                level=1,
                min_risk_limit=D("0"),
                max_risk_limit=D("250000"),
                maintain_margin=D("0.002"),
            ),
        ),
    )
    position = futures_position(risk_tiers=older)
    with_own = _check(position.risk_tiers)
    with_current = _check(TIERS)
    assert with_own.mmr == D("0.002") and with_current.mmr == D("0.004")
    assert with_own.holds is True and with_current.holds is False
    for missing in (_check(None), _check(TIERS, taker=None)):
        assert missing.holds is None and missing.missing


def test_the_b2_capacity_at_its_border() -> None:
    e0, tiny = D("10000"), D("1E-18")
    # budget 200 and PnL -50: R_total of 150 leaves exactly 0
    for r_total, expected in (
        (D("150"), D("0")),
        (D("150") - tiny, tiny),
        (D("150") + tiny, -tiny),
    ):
        caps = capacities(e0, e0 - D("50"), r_total, "completa", LIMITS, Trace())
        assert caps.b2 == expected
    exact_r = D("150") - D("1E-19")
    assert capacities(e0, e0 - D("50"), exact_r, "completa", LIMITS, Trace()).b2 == D("0")
    assert isinstance(caps.b1, Decimal)
