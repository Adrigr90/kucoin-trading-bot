"""Open risk, total risk and the capacities B1 and B2 (spec 02 §6.4 and §6.9.10).

Each ``R^ab`` carries its quality. Any lower bound (thin book, changed calendar, history that does
not reach the booking mark, τ beyond the g(τ) table, or a fee that is not verified) makes
``R_total`` and the capacities a lower bound of the whole account too, and F4-E3 then authorizes
no increase of risk anywhere until the cause is gone (F4E2-01).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from kbot.limits import RiskLimits
from kbot.risk import funding as funding_mod
from kbot.risk.costs import Quality, exit_cost, exit_side, slippage, stress_exit, taker_fee
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import Trace, down18, exact, up18
from kbot.risk.snapshot import FuturesMetadata, Snapshot
from kbot.risk.valuation import Valuation, valuation_price


@dataclass(frozen=True)
class OpenRisk:
    position_id: str
    symbol: str
    value: Decimal | None
    crossed: bool
    projected_funding: Decimal
    quality: Quality
    flags: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class TotalRisk:
    positions: tuple[OpenRisk, ...]
    reservations: Decimal
    dust: Decimal
    exact_total: Decimal | None
    total: Decimal | None
    quality: Quality
    flags: tuple[str, ...]


@exact
def total_risk(
    snapshot: Snapshot, valuation: Valuation, params: RiskParameters, trace: Trace
) -> TotalRisk:
    """``R_total = Σ R^ab + Σ R^res + Σ q_dust·P^val`` (§6.4.2), rounded up once."""
    at = snapshot.at
    prices = {value.position_id: value.price for value in valuation.positions}
    risks: list[OpenRisk] = []
    flags: list[str] = []
    quality: Quality = "completa"
    exact_sum = Decimal(0)
    known = True

    positions: list[tuple[object, int, Decimal]] = [(p, 1, p.q) for p in snapshot.spot_positions]
    for position in snapshot.futures_positions:
        metadata = snapshot.instrument(position.symbol).metadata
        if not (isinstance(metadata, FuturesMetadata)):
            raise RuntimeError("broken invariant: isinstance(metadata, FuturesMetadata)")
        positions.append((position, position.direction, position.contracts * metadata.multiplier))

    for position, direction, quantity in positions:
        position_id = position.position_id  # type: ignore[attr-defined]
        symbol = position.symbol  # type: ignore[attr-defined]
        stop: Decimal = position.stop  # type: ignore[attr-defined]
        triggered = position.stop_triggered_at  # type: ignore[attr-defined]
        instrument = snapshot.instrument(symbol)
        point = prices[position_id]
        own_flags: list[str] = []
        own_quality: Quality = "completa"
        if point.value is None:
            risks.append(
                OpenRisk(
                    position_id,
                    symbol,
                    None,
                    False,
                    Decimal(0),
                    "cota_inferior",
                    ("no_determinable",),
                )
            )
            quality = "cota_inferior"
            known = False
            continue
        price = point.value
        fee = taker_fee(instrument, params)
        rate = fee.rate
        if rate is None:
            own_flags.append(fee.reason or "comision_no_verificada")
            own_quality = "cota_inferior"
            rate = Decimal(0)

        f_proy = Decimal(0)
        metadata = instrument.metadata
        if isinstance(metadata, FuturesMetadata):
            f_proy, f_quality, f_flags = _position_funding(
                snapshot, position, direction, quantity, price, stop, params
            )
            own_flags.extend(f_flags)
            if f_quality == "cota_inferior":
                own_quality = "cota_inferior"

        crossed = triggered is not None or direction * (price - stop) <= 0
        if price == 0:
            # Spot beyond τ_indet (§5.2): the whole value is already a loss in E_prudente, and
            # no price is invented to make the future risk positive (F4-AL-05).
            risks.append(
                OpenRisk(
                    position_id,
                    symbol,
                    f_proy,
                    crossed,
                    f_proy,
                    own_quality,
                    (*own_flags, "precio_de_valoracion_0"),
                )
            )
            exact_sum += f_proy
            if own_quality == "cota_inferior":
                quality = "cota_inferior"
            continue
        if not crossed:
            slip = slippage(
                instrument, quantity, stop, exit_side(direction), at, params, trace, for_entry=False
            )
            s_x = stress_exit(slip.value or Decimal(0), params, trace)
            value = (
                direction * quantity * (price - stop)
                + exit_cost(quantity, stop, rate, s_x)
                + f_proy
            )
        else:
            slip = slippage(
                instrument,
                quantity,
                price,
                exit_side(direction),
                at,
                params,
                trace,
                for_entry=False,
            )
            s_x = stress_exit(slip.value or Decimal(0), params, trace)
            started = triggered if triggered is not None else at
            elapsed = -((started - at) // timedelta(seconds=1))  # whole seconds, up
            tau = max(params.tau_exec_seconds, elapsed)
            g, inside = params.g_of_tau(tau)
            if not inside:
                own_flags.append("tau_fuera_de_tabla")
                own_quality = "cota_inferior"
            value = quantity * price * (rate + s_x + g) + f_proy
        own_flags.extend(slip.flags)
        if slip.quality == "cota_inferior":
            own_quality = "cota_inferior"
        if own_quality == "cota_inferior":
            quality = "cota_inferior"
        flags.extend(f"{symbol}:{flag}" for flag in own_flags)
        exact_sum += value
        risks.append(
            OpenRisk(position_id, symbol, value, crossed, f_proy, own_quality, tuple(own_flags))
        )

    reserved = sum(
        (
            r.planned_risk
            for r in snapshot.reservations
            if r.kind == "entrada" and r.expires_at > at
        ),
        Decimal(0),
    )
    dust_risk = Decimal(0)
    for dust in snapshot.dust:
        instrument = snapshot.instrument(dust.symbol)
        point = valuation_price(instrument, 1, at, params, trace)
        if not (point.value is not None):
            raise RuntimeError("broken invariant: point.value is not None")
        dust_risk += dust.q_dust * point.value
    exact_sum += reserved + dust_risk
    total = up18(exact_sum, reason="r_total", trace=trace) if known else None
    return TotalRisk(
        tuple(risks),
        reserved,
        dust_risk,
        exact_sum if known else None,
        total,
        quality,
        tuple(flags),
    )


def _position_funding(
    snapshot: Snapshot,
    position: object,
    direction: int,
    quantity: Decimal,
    price: Decimal,
    stop: Decimal,
    params: RiskParameters,
) -> tuple[Decimal, Quality, tuple[str, ...]]:
    instrument = snapshot.instrument(position.symbol)  # type: ignore[attr-defined]
    metadata = instrument.metadata
    if not (isinstance(metadata, FuturesMetadata)):
        raise RuntimeError("broken invariant: isinstance(metadata, FuturesMetadata)")
    if instrument.funding is None:
        return Decimal(0), "cota_inferior", ("funding_ausente",)
    family = position.family  # type: ignore[attr-defined]
    t_max = params.t_max_seconds.get(family)
    if t_max is None:
        return Decimal(0), "cota_inferior", (f"parametro_ausente: t_max[{family}]",)
    rate = funding_mod.projected_rate(instrument.funding, metadata, direction, snapshot.at, params)
    if rate.rate is None:
        return Decimal(0), "cota_inferior", (rate.reason,)
    count = funding_mod.settlement_count(
        instrument.funding,
        snapshot.at,
        position.opened_at,  # type: ignore[attr-defined]
        timedelta(seconds=t_max),
        position.funding_booked_through,  # type: ignore[attr-defined]
    )
    value = funding_mod.projected_funding(count.n_f, rate.rate, quantity, max(price, stop))
    return value, count.quality, count.flags


@dataclass(frozen=True)
class Capacities:
    b1: Decimal
    b2: Decimal
    quality: Quality


@exact
def capacities(
    e0: Decimal,
    e_prudent: Decimal,
    r_total_exact: Decimal,
    quality: Quality,
    limits: RiskLimits,
    trace: Trace,
) -> Capacities:
    """``Cap_B1 = 0,02·E0 - L_día - R_total`` and ``Cap_B2 = 0,02·E0 + PnL_día - R_total``,
    from the exact values and rounded down once (§6.9.10 and §6.9.11)."""
    budget = e0 * limits.max_daily_loss_pct / 100
    pnl = e_prudent - e0
    loss = max(Decimal(0), -pnl)
    b1 = down18(budget - loss - r_total_exact, reason="cap_b1", trace=trace)
    b2 = down18(budget + pnl - r_total_exact, reason="cap_b2", trace=trace)
    return Capacities(b1, b2, quality)
