"""Stop against liquidation, with the liquidation model of the simulation (§6.3, §6.8, §6.9.9).

The model is not a bound of KuCoin's real liquidation (B9 a): it is the one the F5 simulator uses,
``r^mod = MMR + LFR^mod`` with the MMR of the tier table that governs the position. The condition
is a price separation under the stress of the evaluation, not the order of events (F4E1-04).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from kbot.risk.quantize import DOWN, UP, Trace, directed_quotient, exact, quantize
from kbot.risk.snapshot import RiskTier, RiskTierTable

LFR_EXAMPLE = Decimal("0.0006")  # the 0,06 % of KuCoin's official examples (§6.8, S1 and S2)


def tier_for(table: RiskTierTable, value: Decimal) -> RiskTier | None:
    """The tier whose range holds ``value``; None beyond the last one."""
    for tier in table.tiers:
        if value <= tier.max_risk_limit:
            return tier
    return None


@exact
def lfr_model(taker_fee_rate: Decimal, leverage: Decimal) -> Decimal:
    """``LFR^mod = max(0,0006, (1 + 1/λ)·takerFeeRate)``; with λ = 1, twice the taker fee."""
    if leverage != 1:
        raise ValueError("the risk library only uses λ = 1 (M1)")
    return max(LFR_EXAMPLE, 2 * taker_fee_rate)


@dataclass(frozen=True)
class LiquidationCheck:
    """The condition of §6.3. ``holds`` is None when it cannot be evaluated (it then counts as
    failed), with the names of what was missing."""

    holds: bool | None
    missing: tuple[str, ...]
    tier_level: int | None
    mmr: Decimal | None
    lfr_model: Decimal | None
    r_model: Decimal | None
    stress_liquidation: Decimal | None
    barrier: Decimal | None
    worst_exit: Decimal | None


@exact
def check(
    *,
    direction: int,
    entry_notional: Decimal,
    quantity: Decimal,
    margin: Decimal,
    projected_funding: Decimal,
    stop: Decimal,
    tier_value: Decimal,
    tiers: RiskTierTable | None,
    taker_fee_rate: Decimal | None,
    b_d: Decimal | None,
    g: Decimal | None,
    s_x_est: Decimal | None,
    m_safe: Decimal,
    tick: Decimal,
    trace: Trace,
) -> LiquidationCheck:
    """``d·[P^peor_x - P^est_liq·(1 + d·m_safe)] ≥ 0`` with every value at its tick (§6.9.4)."""
    missing = [
        name
        for name, value in (
            ("tabla_de_tramos", tiers),
            ("takerFeeRate", taker_fee_rate),
            ("b_d", b_d),
            ("g", g),
            ("s_x_est", s_x_est),
        )
        if value is None
    ]
    tier = tier_for(tiers, tier_value) if tiers is not None else None
    if tiers is not None and tier is None:
        missing.append("tramo")
    if missing:
        return LiquidationCheck(None, tuple(missing), None, None, None, None, None, None, None)
    if not (tier is not None and taker_fee_rate is not None):
        raise RuntimeError("broken invariant: tier is not None and taker_fee_rate is not None")
    if not (b_d is not None and g is not None and s_x_est is not None):
        raise RuntimeError(
            "broken invariant: b_d is not None and g is not None and s_x_est is not None"
        )
    lfr = lfr_model(taker_fee_rate, Decimal(1))
    r_model = tier.maintain_margin + lfr
    denominator = quantity * (1 - direction * r_model)
    if denominator <= 0:
        return LiquidationCheck(
            None, ("r_mod>=1",), tier.level, tier.maintain_margin, lfr, r_model, None, None, None
        )
    numerator = entry_notional - direction * (margin - projected_funding)
    toward_entry = UP if direction == 1 else DOWN
    stress = directed_quotient(
        numerator, denominator, tick, toward_entry, reason="p_liq_est", trace=trace
    )
    barrier = quantize(
        stress * (1 + direction * m_safe), tick, toward_entry, reason="barrera", trace=trace
    )
    away_from_stop = DOWN if direction == 1 else UP
    worst = quantize(
        stop * (1 - direction * (b_d + g + s_x_est)),
        tick,
        away_from_stop,
        reason="p_peor",
        trace=trace,
    )
    holds = direction * (worst - barrier) >= 0
    return LiquidationCheck(
        holds, (), tier.level, tier.maintain_margin, lfr, r_model, stress, barrier, worst
    )


@exact
def official_price(
    direction: int,
    opening_value: Decimal,
    margin: Decimal,
    quantity: Decimal,
    mmr: Decimal,
    lfr: Decimal,
    tick: Decimal,
    trace: Trace,
) -> Decimal:
    """KuCoin's formula with the side applied to the margin too (§6.3): only to reproduce RC13."""
    rounding = UP if direction == 1 else DOWN
    return directed_quotient(
        opening_value - direction * margin,
        quantity * (1 - direction * (mmr + lfr)),
        tick,
        rounding,
        reason="p_liq_oficial",
        trace=trace,
    )
