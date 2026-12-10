"""The references of the limits: E0, the peak, PnL, daily loss and drawdown (§6.5.1, §6.9.11).

E0 and the peak are kept exact; everything that uses them starts from the exact value and is
rounded once in its conservative direction (F4E2-04). Only a determinable valuation can set or
raise them (F4E2-22).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from kbot.limits import RiskLimits
from kbot.risk.quantize import SCALE_18, UP, Trace, directed_quotient, down18, exact, up18
from kbot.risk.valuation import Valuation


def cutoff_e0(valuation: Valuation) -> Decimal | None:
    """E0: the exact ``E_mercado`` of the cutoff snapshot (00:00 UTC, D08), or None when the
    valuation is not determinable: no reference is taken from an invalid account."""
    if valuation.state != "determinable":
        return None
    return valuation.e_market_exact


def next_peak(
    previous: Decimal | None,
    valuation: Valuation,
    limits: RiskLimits,
    floor: Decimal | None = None,
) -> Decimal:
    """``max(10.000, previous peak, E_mercado)``. The snapshot counts only if its valuation is
    determinable and all its prices are fresh, so neither a stale price nor an inconsistent
    ledger can create an artificial peak."""
    # the floor is the initial capital until an owner's reset replaces it (F4E3-05)
    peak = limits.initial_capital_usdt if floor is None else floor
    if previous is not None:
        peak = max(peak, previous)
    if (
        valuation.state == "determinable"
        and valuation.all_fresh
        and valuation.e_market_exact is not None
    ):
        peak = max(peak, valuation.e_market_exact)
    return peak


@dataclass(frozen=True)
class DailyMeasures:
    pnl: Decimal
    loss: Decimal
    drawdown: Decimal


@exact
def measures(e0: Decimal, peak: Decimal, e_prudent: Decimal, trace: Trace) -> DailyMeasures:
    """``PnL_día`` down, ``L_día`` up and ``DD`` up, each from the exact values."""
    exact_pnl = e_prudent - e0
    pnl = down18(exact_pnl, reason="pnl_dia", trace=trace)
    loss = up18(max(Decimal(0), -exact_pnl), reason="l_dia", trace=trace)
    drawdown = directed_quotient(peak - e_prudent, peak, SCALE_18, UP, reason="dd", trace=trace)
    return DailyMeasures(pnl, loss, drawdown)


@exact
def drawdown(peak: Decimal, e_prudent: Decimal, trace: Trace) -> Decimal:
    """``DD`` up from the exact values. It needs a reliable peak and no E0 (F4E3-14)."""
    if peak <= 0:
        raise ValueError("the peak must be positive")
    return directed_quotient(peak - e_prudent, peak, SCALE_18, UP, reason="dd", trace=trace)


@dataclass(frozen=True)
class DayMeasures:
    pnl: Decimal
    loss: Decimal


@exact
def day_measures(e0: Decimal, e_prudent: Decimal, trace: Trace) -> DayMeasures:
    """``PnL_día`` down and ``L_día`` up, which need E0 (F4E3-14)."""
    exact_pnl = e_prudent - e0
    return DayMeasures(
        down18(exact_pnl, reason="pnl_dia", trace=trace),
        up18(max(Decimal(0), -exact_pnl), reason="l_dia", trace=trace),
    )
