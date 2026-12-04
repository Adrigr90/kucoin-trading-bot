"""The references of the limits: E0, the peak, PnL, daily loss and drawdown (§6.5.1, §6.9.11).

E0 and the peak are kept exact; everything that uses them starts from the exact value and is
rounded once in its conservative direction (F4E2-04).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from kbot.limits import RiskLimits
from kbot.risk.quantize import SCALE_18, UP, Trace, directed_quotient, down18, exact, up18
from kbot.risk.valuation import Valuation


def cutoff_e0(valuation: Valuation) -> Decimal | None:
    """E0: the exact ``E_mercado`` of the cutoff snapshot (00:00 UTC, D08)."""
    return valuation.e_market


def next_peak(previous: Decimal | None, valuation: Valuation, limits: RiskLimits) -> Decimal:
    """``max(10.000, previous peak, E_mercado)``; the snapshot counts only if all its prices are
    fresh, so a stale price can never create an artificial peak."""
    peak = limits.initial_capital_usdt
    if previous is not None:
        peak = max(peak, previous)
    if valuation.all_fresh and valuation.e_market is not None:
        peak = max(peak, valuation.e_market)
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
