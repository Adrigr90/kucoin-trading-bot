"""Measures without effect: correlation couplings and exposure by base asset (§6.4.4, D14, D34).

They go into the trace only, as diagnostics rounded to 18 decimals (half even). Nothing here enters
the total risk, a quantity or a capacity (§6.9.13).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from kbot.core.decimal import quantize_scale
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import Trace, exact
from kbot.risk.snapshot import FuturesMetadata, HourlyClose, Snapshot
from kbot.risk.valuation import PricePoint, Valuation, valuation_price

HOUR = timedelta(hours=1)
WINDOWS = ((30, 576), (7, 134))  # days and the minimum of aligned hours (C38, C42)


def diagnostic(value: float) -> Decimal:
    return quantize_scale(Decimal.from_float(value), 18, ROUND_HALF_EVEN, reason="medida")


def _returns(closes: tuple[HourlyClose, ...]) -> dict[object, float]:
    by_hour = {close.hour: float(close.close) for close in closes}
    out: dict[object, float] = {}
    for hour, close in by_hour.items():
        before = by_hour.get(hour - HOUR)
        if before is not None:
            out[hour] = math.log(close / before)
    return out


def _pearson(a: list[float], b: list[float]) -> float:
    mean_a = sum(a) / len(a)
    mean_b = sum(b) / len(b)
    cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(a, b, strict=True))
    var_a = sum((x - mean_a) ** 2 for x in a)
    var_b = sum((y - mean_b) ** 2 for y in b)
    if var_a == 0 or var_b == 0:
        return 1.0
    return cov / math.sqrt(var_a * var_b)


@dataclass(frozen=True)
class Coupling:
    first: str
    second: str
    c30: Decimal
    c7: Decimal
    effective: Decimal


def _live_entries(snapshot: Snapshot):  # type: ignore[no-untyped-def]
    """The entry reservations still in force at ``at`` (§6.10.3: ``expires_at`` > ``at``)."""
    return [r for r in snapshot.reservations if r.kind == "entrada" and r.expires_at > snapshot.at]


def couplings(snapshot: Snapshot) -> tuple[Coupling, ...]:
    """``c_ij = rho_ij·d_i·d_j`` over 30 and 7 days of aligned hourly returns.

    Without enough aligned hours, rho = 1 with the market group."""
    exposures: dict[str, int] = {}
    for spot in snapshot.spot_positions:
        exposures[spot.symbol] = 1
    for position in snapshot.futures_positions:
        exposures[position.symbol] = position.direction
    for reservation in _live_entries(snapshot):
        exposures[reservation.symbol] = reservation.direction
    symbols = sorted(exposures)
    returns = {s: _returns(snapshot.instrument(s).hourly_closes) for s in symbols}
    out: list[Coupling] = []
    for i, first in enumerate(symbols):
        for second in symbols[i + 1 :]:
            sign = exposures[first] * exposures[second]
            values: list[float] = []
            for days, minimum in WINDOWS:
                start = snapshot.at - timedelta(days=days)
                hours = sorted(
                    h
                    for h in returns[first].keys() & returns[second].keys()
                    if start <= h <= snapshot.at  # type: ignore[operator]
                )
                if len(hours) < minimum:
                    rho = 1.0
                else:
                    rho = _pearson(
                        [returns[first][h] for h in hours], [returns[second][h] for h in hours]
                    )
                values.append(rho * sign)
            out.append(
                Coupling(
                    first,
                    second,
                    diagnostic(values[0]),
                    diagnostic(values[1]),
                    diagnostic(max(values)),
                )
            )
    return tuple(out)


@exact  # independent of the caller's decimal context (F4E2-24)
def exposure_by_base(
    snapshot: Snapshot, valuation: Valuation, params: RiskParameters
) -> dict[tuple[str, int], Decimal]:
    """The sum of ``X·P^val`` by base asset and direction (D34), as a diagnostic. A live
    entry reservation counts with its exposure at the valuation price of its side (§6.9.13,
    F4E3-26); an expired one no longer counts (F4E3-25)."""
    prices = {value.position_id: value.price.value for value in valuation.positions}
    totals: dict[tuple[str, int], Decimal] = {}

    def add(base: str, direction: int, amount: Decimal) -> None:
        key = (base, direction)
        totals[key] = totals.get(key, Decimal(0)) + amount

    for spot in snapshot.spot_positions:
        price = prices.get(spot.position_id)
        if price is not None:
            add(snapshot.instrument(spot.symbol).base_asset, 1, spot.q * price)
    for position in snapshot.futures_positions:
        instrument = snapshot.instrument(position.symbol)
        metadata = instrument.metadata
        if not (isinstance(metadata, FuturesMetadata)):
            raise RuntimeError("broken invariant: isinstance(metadata, FuturesMetadata)")
        price = prices.get(position.position_id)
        if price is not None:
            quantity = position.contracts * metadata.multiplier
            add(instrument.base_asset, position.direction, quantity * price)
    for reservation in _live_entries(snapshot):
        instrument = snapshot.instrument(reservation.symbol)
        point = valuation_price(instrument, reservation.direction, snapshot.at, params, Trace())
        if point.value is not None:
            add(instrument.base_asset, reservation.direction, reservation.exposure * point.value)
    return {
        key: quantize_scale(value, 18, ROUND_HALF_EVEN, reason="medida")
        for key, value in totals.items()
    }


def _unknown(point: PricePoint | None) -> str | None:
    """Why the exposure of one part is not known, or None if it is."""
    if point is None:
        return "sin_valoracion"
    if point.regime != "indeterminado":
        return None
    return "sin_precio" if point.observed is None else "precio_indeterminado"


def exposure_unknown(
    snapshot: Snapshot, valuation: Valuation, params: RiskParameters
) -> tuple[tuple[str, int, str, str], ...]:
    """The parts of the exposure by base whose ``P^val`` is not known, as (base, direction,
    position or reservation, reason), F4E3-26: without a price (``sin_precio``), with one
    older than ``τ_indet`` (``precio_indeterminado``) or, for a position, without its
    valuation (``sin_valoracion``). ``exposure_by_base`` counts them at the value of §5.2, 0
    for a long or a Spot holding and nothing for a Futures short, so the diagnostic names
    them instead of hiding them. Informative, like D34; it changes no result."""
    points = {value.position_id: value.price for value in valuation.positions}
    out: list[tuple[str, int, str, str]] = []

    def note(base: str, direction: int, source: str, point: PricePoint | None) -> None:
        reason = _unknown(point)
        if reason is not None:
            out.append((base, direction, source, reason))

    for spot in snapshot.spot_positions:
        base = snapshot.instrument(spot.symbol).base_asset
        note(base, 1, spot.position_id, points.get(spot.position_id))
    for position in snapshot.futures_positions:
        base = snapshot.instrument(position.symbol).base_asset
        note(base, position.direction, position.position_id, points.get(position.position_id))
    for reservation in _live_entries(snapshot):
        instrument = snapshot.instrument(reservation.symbol)
        point = valuation_price(instrument, reservation.direction, snapshot.at, params, Trace())
        note(instrument.base_asset, reservation.direction, reservation.reservation_id, point)
    return tuple(sorted(out))
