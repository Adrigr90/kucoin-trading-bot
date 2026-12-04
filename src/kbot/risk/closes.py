"""The quantity of a reduce-only close (spec 02 §6.6 and §6.9.12).

The open quantity of a spot position need not be a multiple of the order step (a purchase of 1
with a base-currency fee of 0,001 leaves 0,999); only the order is rounded, down, to the step in
force. Nothing below the step is lost: it stays in the position (F4E2-06).
"""

from __future__ import annotations

from decimal import Decimal

from kbot.risk.quantize import DOWN, Trace, exact, quantize


@exact
def close_quantity(
    requested: Decimal, open_quantity: Decimal, close_reserved: Decimal, step: Decimal, trace: Trace
) -> Decimal:
    """``min(q_pedida, q_ab - close_reserved)``, rounded down to ``step``; never below 0."""
    if requested < 0 or open_quantity < 0 or close_reserved < 0 or step <= 0:
        raise ValueError("quantities must be >= 0 and the step > 0")
    available = max(Decimal(0), open_quantity - close_reserved)
    return quantize(min(requested, available), step, DOWN, reason="cierre", trace=trace)
