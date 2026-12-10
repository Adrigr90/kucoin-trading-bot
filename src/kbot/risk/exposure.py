"""Open risk, total risk and the capacities B1 and B2 (spec 02 §6.4 and §6.9.10).

Each ``R^ab`` carries its quality. Any lower bound (thin book, stale spread, missing ATR, changed
calendar, history that does not reach the booking mark, τ beyond the g(τ) table, or a fee that is
not verified) makes ``R_total`` and the capacities a lower bound of the whole account too, and
F4-E3 then authorizes no increase of risk anywhere until the cause is gone (F4E2-01, F4E2-15).
Exact values (``*_exact``) feed the derived magnitudes; the operating amounts are rounded up to
18 decimals (F4E2-16).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from kbot.limits import RiskLimits
from kbot.risk import funding as funding_mod
from kbot.risk.costs import (
    Quality,
    Slippage,
    exit_cost,
    exit_side,
    slippage,
    stress_exit,
    taker_fee,
)
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import Trace, down18, exact, up18
from kbot.risk.snapshot import FuturesMetadata, FuturesPosition, Snapshot, SpotPosition
from kbot.risk.valuation import Valuation, valuation_price


@dataclass(frozen=True)
class ProjectedFunding:
    value_exact: Decimal
    value: Decimal
    n_f: int | None
    rho_proy: Decimal | None
    rate_reason: str | None
    quality: Quality
    flags: tuple[str, ...] = ()


NO_FUNDING = ProjectedFunding(Decimal(0), Decimal(0), None, None, None, "completa")


@dataclass(frozen=True)
class OpenRisk:
    """``R^ab`` of one position with what produced it."""

    position_id: str
    symbol: str
    value_exact: Decimal | None
    value: Decimal | None
    crossed: bool
    price: Decimal | None
    stop: Decimal
    fee: Decimal | None
    exit_slippage: Slippage | None
    s_x_est: Decimal | None
    g: Decimal | None
    tau_seconds: int | None
    funding: ProjectedFunding
    quality: Quality
    flags: tuple[str, ...] = field(default=())
    metadata_version: str = ""


@dataclass(frozen=True)
class TotalRisk:
    positions: tuple[OpenRisk, ...]
    reservations: Decimal
    dust_exact: Decimal
    dust: Decimal
    total_exact: Decimal | None
    total: Decimal | None
    quality: Quality
    flags: tuple[str, ...]
    params_version: str
    params_fingerprint: str


def _open_risk(
    snapshot: Snapshot,
    position: SpotPosition | FuturesPosition,
    direction: int,
    quantity: Decimal,
    valuation: Valuation,
    params: RiskParameters,
    trace: Trace,
) -> OpenRisk:
    at = snapshot.at
    instrument = snapshot.instrument(position.symbol)
    point = next(v.price for v in valuation.positions if v.position_id == position.position_id)
    flags: list[str] = []
    quality: Quality = "completa"
    if point.value is None:
        return OpenRisk(
            position.position_id,
            position.symbol,
            None,
            None,
            False,
            None,
            position.stop,
            None,
            None,
            None,
            None,
            None,
            NO_FUNDING,
            "cota_inferior",
            ("no_determinable",),
            metadata_version=instrument.metadata.version,
        )
    price = point.value
    fee = taker_fee(instrument, params)
    rate = fee.rate
    if rate is None:
        flags.append(fee.reason or "comision_no_verificada")
        quality = "cota_inferior"
    projected = NO_FUNDING
    if isinstance(position, FuturesPosition):
        projected = _position_funding(snapshot, position, quantity, price, params, trace)
        flags.extend(projected.flags)
        if projected.quality == "cota_inferior":
            quality = "cota_inferior"
    f_proy = projected.value_exact
    crossed = position.stop_triggered_at is not None or direction * (price - position.stop) <= 0

    def done(value: Decimal, **extra: object) -> OpenRisk:
        return OpenRisk(  # type: ignore[arg-type]
            position.position_id,
            position.symbol,
            value,
            up18(value, reason="r_ab", trace=trace),
            crossed,
            price,
            position.stop,
            rate,
            funding=projected,
            quality=quality,
            flags=tuple(flags),
            metadata_version=instrument.metadata.version,
            **extra,
        )

    if price == 0:
        # Spot beyond τ_indet (§5.2): the whole value is already a loss in E_prudente, and no
        # price is invented to make the future risk positive (F4-AL-05).
        flags.append("precio_de_valoracion_0")
        return done(f_proy, exit_slippage=None, s_x_est=None, g=None, tau_seconds=None)
    evaluated_at = position.stop if not crossed else price
    slip = slippage(
        instrument, quantity, evaluated_at, exit_side(direction), at, params, trace, for_entry=False
    )
    flags.extend(slip.flags)
    if slip.quality == "cota_inferior":
        quality = "cota_inferior"
    s_x, missing = stress_exit(slip.value or Decimal(0), position.symbol, params, trace)
    if missing is not None:
        flags.append(missing)
        quality = "cota_inferior"
    fee_rate = rate if rate is not None else Decimal(0)
    if not crossed:
        value = (
            direction * quantity * (price - position.stop)
            + exit_cost(quantity, position.stop, fee_rate, s_x)
            + f_proy
        )
        return done(value, exit_slippage=slip, s_x_est=s_x, g=None, tau_seconds=None)
    started = position.stop_triggered_at if position.stop_triggered_at is not None else at
    elapsed = -((started - at) // timedelta(seconds=1))  # whole seconds, up
    tau = max(params.tau_exec_seconds, elapsed)
    g, inside = params.g_of_tau(tau)
    if not inside:
        flags.append("tau_fuera_de_tabla")
        quality = "cota_inferior"
    value = quantity * price * (fee_rate + s_x + g) + f_proy
    return done(value, exit_slippage=slip, s_x_est=s_x, g=g, tau_seconds=tau)


@exact
def total_risk(
    snapshot: Snapshot, valuation: Valuation, params: RiskParameters, trace: Trace
) -> TotalRisk:
    """``R_total = Σ R^ab + Σ R^res + Σ q_dust·P^val`` (§6.4.2), rounded up once."""
    at = snapshot.at
    risks: list[OpenRisk] = []
    for spot in snapshot.spot_positions:
        risks.append(_open_risk(snapshot, spot, 1, spot.q, valuation, params, trace))
    for position in snapshot.futures_positions:
        metadata = snapshot.instrument(position.symbol).metadata
        if not isinstance(metadata, FuturesMetadata):
            raise RuntimeError("broken invariant: futures metadata")
        quantity = position.contracts * metadata.multiplier
        risks.append(
            _open_risk(snapshot, position, position.direction, quantity, valuation, params, trace)
        )
    quality: Quality = "completa"
    flags: list[str] = []
    for risk in risks:
        if risk.quality == "cota_inferior":
            quality = "cota_inferior"
        flags.extend(f"{risk.symbol}:{flag}" for flag in risk.flags)
    known = all(risk.value_exact is not None for risk in risks)
    reserved = sum(
        (
            r.planned_risk
            for r in snapshot.reservations
            if r.kind == "entrada" and r.expires_at > at
        ),
        Decimal(0),
    )
    dust_exact = Decimal(0)
    for dust in snapshot.dust:
        point = valuation_price(snapshot.instrument(dust.symbol), 1, at, params, trace)
        if point.value is None:
            raise RuntimeError("broken invariant: spot price")
        dust_exact += dust.q_dust * point.value
    total_exact = (
        sum((risk.value_exact for risk in risks), Decimal(0)) + reserved + dust_exact  # type: ignore[misc]
        if known
        else None
    )
    return TotalRisk(
        tuple(risks),
        reserved,
        dust_exact,
        up18(dust_exact, reason="r_polvo", trace=trace),
        total_exact,
        up18(total_exact, reason="r_total", trace=trace) if total_exact is not None else None,
        quality,
        tuple(flags),
        params.version,
        params.fingerprint(),
    )


def _position_funding(
    snapshot: Snapshot,
    position: FuturesPosition,
    quantity: Decimal,
    price: Decimal,
    params: RiskParameters,
    trace: Trace,
) -> ProjectedFunding:
    instrument = snapshot.instrument(position.symbol)
    metadata = instrument.metadata
    if not isinstance(metadata, FuturesMetadata):
        raise RuntimeError("broken invariant: futures metadata")
    if instrument.funding is None:
        return ProjectedFunding(
            Decimal(0), Decimal(0), None, None, None, "cota_inferior", ("funding_ausente",)
        )
    t_max = params.t_max_for(position.family, position.strategy_version)
    if t_max is None:
        flag = f"parametro_ausente: t_max[{position.family} {position.strategy_version}]"
        return ProjectedFunding(Decimal(0), Decimal(0), None, None, None, "cota_inferior", (flag,))
    rate = funding_mod.projected_rate(
        instrument.funding, metadata, position.direction, snapshot.at, params
    )
    if rate.rate is None:
        return ProjectedFunding(
            Decimal(0), Decimal(0), None, None, rate.reason, "cota_inferior", (rate.reason,)
        )
    count = funding_mod.settlement_count(
        instrument.funding,
        snapshot.at,
        position.opened_at,
        timedelta(seconds=t_max),
        position.funding_booked_through,
    )
    value = funding_mod.projected_funding(count.n_f, rate.rate, quantity, max(price, position.stop))
    flags = count.flags + ((f"rho_proy={rate.reason}",) if rate.reason != "normal" else ())
    rounded = up18(value, reason="f_proy", trace=trace)
    return ProjectedFunding(value, rounded, count.n_f, rate.rate, rate.reason, count.quality, flags)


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
