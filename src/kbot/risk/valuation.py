"""Valuation and equity (spec 02 §5.2 and §6.9.7).

Equity is computed exactly from the snapshot. A prudent price is a quantized primitive, rounded to
the tick in its adverse direction. A negative prudent equity is still ``determinable`` (F4E2-08);
only an accounting inconsistency proved by F5 makes it ``invalida``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal

from kbot.limits import RiskLimits
from kbot.risk.costs import Quality, exit_cost, exit_side, slippage, stress_exit, taker_fee
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import DOWN, UP, Trace, down18, exact, quantize
from kbot.risk.snapshot import FuturesMetadata, FuturesPosition, Instrument, Quote, Snapshot

Regime = Literal["fresco", "antiguo", "contingencia", "indeterminado"]
EquityState = Literal["determinable", "no_determinable", "invalida"]


def regime(quote: Quote | None, at: datetime, params: RiskParameters) -> Regime:
    if quote is None:
        return "indeterminado"
    age = (at - quote.observed_at).total_seconds()
    if age <= params.tau_fresh_seconds:
        return "fresco"
    if age <= params.tau_max_seconds:
        return "antiguo"
    if age <= params.tau_indet_seconds:
        return "contingencia"
    return "indeterminado"


@dataclass(frozen=True)
class PricePoint:
    """The valuation price of an instrument for one side, and its regime."""

    observed: Decimal | None
    value: Decimal | None
    regime: Regime


@exact
def valuation_price(
    instrument: Instrument, direction: int, at: datetime, params: RiskParameters, trace: Trace
) -> PricePoint:
    """``P^val``: bid in Spot, mark in Futures, or its prudent version by age (§5.2).

    ``value`` is None only for a Futures short beyond ``τ_indet`` (not determinable); a long or a
    spot holding without price is valued at 0 (its full value is already a loss).
    """
    quote = instrument.quotes.bid if instrument.market == "SPOT" else instrument.quotes.mark
    observed = quote.price if quote is not None else None
    kind = regime(quote, at, params)
    if kind == "fresco":
        return PricePoint(observed, observed, kind)
    if kind == "indeterminado":
        if instrument.market == "FUTURES" and direction == -1:
            return PricePoint(observed, None, kind)
        return PricePoint(observed, Decimal(0), kind)
    if not (observed is not None):
        raise RuntimeError("broken invariant: observed is not None")
    g = params.g_val if kind == "antiguo" else params.g_cont
    tick = instrument.metadata.tick_size
    prudent = observed * (1 - direction * g)
    rounding = DOWN if direction == 1 else UP
    value = quantize(prudent, tick, rounding, reason=f"precio_prudente.{kind}", trace=trace)
    return PricePoint(observed, max(value, Decimal(0)), kind)


def futures_value(position: FuturesPosition, multiplier: Decimal, price: Decimal) -> Decimal:
    """``M_act + U`` with ``U = d·(N·m·P - K)``: no division by P̄ (§6.9.4)."""
    exposure_value = position.contracts * multiplier * price
    return position.margin + position.direction * (exposure_value - position.entry_notional)


@dataclass(frozen=True)
class PositionValue:
    position_id: str
    symbol: str
    quantity: Decimal
    price: PricePoint
    closing_cost: Decimal
    quality: Quality
    flags: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class Valuation:
    state: EquityState
    e_market: Decimal | None
    e_prudent: Decimal | None
    e_liq: Decimal | None
    r_max: Decimal | None
    positions: tuple[PositionValue, ...]
    all_fresh: bool
    quality: Quality
    flags: tuple[str, ...]


@exact
def closing_cost(
    instrument: Instrument,
    direction: int,
    quantity: Decimal,
    price: Decimal,
    at: datetime,
    params: RiskParameters,
    trace: Trace,
) -> tuple[Decimal, Quality, tuple[str, ...]]:
    """``C^est = C^salida(X, P^val)``, exact, with its quality."""
    if price == 0:
        return Decimal(0), "completa", ()
    fee = taker_fee(instrument, params)
    slip = slippage(
        instrument, quantity, price, exit_side(direction), at, params, trace, for_entry=False
    )
    flags = list(slip.flags)
    quality: Quality = slip.quality
    rate = fee.rate
    if rate is None:
        flags.append(fee.reason or "comision_no_verificada")
        quality = "cota_inferior"
        rate = Decimal(0)
    s_x = stress_exit(slip.value or Decimal(0), params, trace)
    return exit_cost(quantity, price, rate, s_x), quality, tuple(flags)


@exact
def value_account(
    snapshot: Snapshot, params: RiskParameters, limits: RiskLimits, trace: Trace
) -> Valuation:
    """``E_mercado``, ``E_prudente`` and its state, ``C^est``, ``E_liq`` and ``R_max`` (§6.9.7)."""
    at = snapshot.at
    flags: list[str] = []
    quality: Quality = "completa"
    market_known = True
    determinable = True
    all_fresh = True
    e_market = snapshot.account.cash_free - snapshot.account.deficit
    e_prudent = e_market
    for reservation in snapshot.reservations:
        e_market += reservation.cash_reserved
        e_prudent += reservation.cash_reserved
    values: list[PositionValue] = []
    closing_total = Decimal(0)

    for spot in snapshot.spot_positions:
        instrument = snapshot.instrument(spot.symbol)
        point = valuation_price(instrument, 1, at, params, trace)
        all_fresh &= point.regime == "fresco"
        if point.observed is None:
            market_known = False
        else:
            e_market += spot.q * point.observed
        if not (point.value is not None):
            raise RuntimeError("broken invariant: point.value is not None")
        e_prudent += spot.q * point.value
        cost, cost_quality, cost_flags = closing_cost(
            instrument, 1, spot.q, point.value, at, params, trace
        )
        closing_total += cost
        if cost_quality == "cota_inferior":
            quality = "cota_inferior"
        values.append(
            PositionValue(
                spot.position_id, spot.symbol, spot.q, point, cost, cost_quality, cost_flags
            )
        )

    for dust in snapshot.dust:
        instrument = snapshot.instrument(dust.symbol)
        point = valuation_price(instrument, 1, at, params, trace)
        all_fresh &= point.regime == "fresco"
        if point.observed is None:
            market_known = False
        else:
            e_market += dust.q_dust * point.observed
        if not (point.value is not None):
            raise RuntimeError("broken invariant: point.value is not None")
        e_prudent += dust.q_dust * point.value

    for position in snapshot.futures_positions:
        instrument = snapshot.instrument(position.symbol)
        metadata = instrument.metadata
        if not (isinstance(metadata, FuturesMetadata)):
            raise RuntimeError("broken invariant: isinstance(metadata, FuturesMetadata)")
        point = valuation_price(instrument, position.direction, at, params, trace)
        all_fresh &= point.regime == "fresco"
        if point.observed is None:
            market_known = False
        else:
            e_market += futures_value(position, metadata.multiplier, point.observed)
        quantity = position.contracts * metadata.multiplier
        if point.value is None:
            determinable = False
            flags.append(f"no_determinable:{position.symbol}")
            values.append(
                PositionValue(
                    position.position_id,
                    position.symbol,
                    quantity,
                    point,
                    Decimal(0),
                    "cota_inferior",
                    ("no_determinable",),
                )
            )
            continue
        e_prudent += futures_value(position, metadata.multiplier, point.value)
        cost, cost_quality, cost_flags = closing_cost(
            instrument, position.direction, quantity, point.value, at, params, trace
        )
        closing_total += cost
        if cost_quality == "cota_inferior":
            quality = "cota_inferior"
        values.append(
            PositionValue(
                position.position_id,
                position.symbol,
                quantity,
                point,
                cost,
                cost_quality,
                cost_flags,
            )
        )

    if not snapshot.health.ledger_consistent:
        state: EquityState = "invalida"
    elif not determinable:
        state = "no_determinable"
    else:
        state = "determinable"

    if state != "determinable":
        return Valuation(
            state,
            e_market if market_known else None,
            None,
            None,
            None,
            tuple(values),
            all_fresh,
            quality,
            tuple(flags),
        )
    e_liq_exact = e_prudent - closing_total
    e_liq = down18(e_liq_exact, reason="e_liq", trace=trace)
    r_max = down18(e_liq_exact * limits.max_risk_per_trade_pct / 100, reason="r_max", trace=trace)
    return Valuation(
        state,
        e_market if market_known else None,
        e_prudent,
        e_liq,
        r_max,
        tuple(values),
        all_fresh,
        quality,
        tuple(flags),
    )
