"""The quantity of an entry (spec 02 §6.2.5 and §6.9.8).

The quantity is the largest multiple of the step that meets, at once, the planned risk, the money,
the maxima and the visible depth, with the costs evaluated for that same quantity. The four
conditions are monotone, so a bisection over the number of steps finds it. Entries are
immediate-or-cancel (F4E2-12) and use λ = 1 (M1).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from kbot.limits import RiskLimits
from kbot.risk import funding as funding_mod
from kbot.risk import liquidation
from kbot.risk.costs import entry_side, exit_side, fresh, slippage, stress_exit, taker_fee
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import DOWN, UP, Trace, directed_quotient, exact, quantize, up18
from kbot.risk.snapshot import FuturesMetadata, Snapshot, SpotMetadata
from kbot.risk.valuation import Valuation

LEVERAGE = Decimal(1)


@dataclass(frozen=True)
class Sizing:
    """An entry size, or the reason why there is none (``quantity`` None)."""

    quantity: Decimal | None
    reason: str
    binding: str | None = None
    contracts: int | None = None
    exposure: Decimal | None = None
    entry_price: Decimal | None = None
    fee: Decimal | None = None
    s_e: Decimal | None = None
    s_x_est: Decimal | None = None
    n_f: int | None = None
    rho_proy: Decimal | None = None
    r_plan: Decimal | None = None
    l_est: Decimal | None = None
    r_max: Decimal | None = None
    liquidation: liquidation.LiquidationCheck | None = None
    next_step_fits: bool | None = None
    flags: tuple[str, ...] = field(default=())


def _reject(reason: str, **extra: object) -> Sizing:
    return Sizing(None, reason, **extra)  # type: ignore[arg-type]


@exact
def size_entry(
    snapshot: Snapshot,
    valuation: Valuation,
    *,
    symbol: str,
    direction: int,
    stop: Decimal,
    family: str,
    params: RiskParameters,
    limits: RiskLimits,
    trace: Trace,
) -> Sizing:
    at = snapshot.at
    instrument = snapshot.instrument(symbol)
    metadata = instrument.metadata
    spot = isinstance(metadata, SpotMetadata)
    if spot and direction != 1:
        return _reject("spot_sin_cortos")
    if valuation.state != "determinable" or valuation.r_max is None:
        return _reject(f"equity_{valuation.state}")
    if valuation.quality != "completa":
        return _reject("estimacion_incompleta")
    r_max = valuation.r_max
    if r_max <= 0:
        return _reject("sin_presupuesto_de_riesgo", r_max=r_max)

    quote = instrument.quotes.ask if direction == 1 else instrument.quotes.bid
    if quote is None or not fresh(quote.observed_at, at, params):
        return _reject("precio_no_fresco")
    entry = quote.price
    if direction * (entry - stop) <= 0:
        return _reject("stop_del_lado_equivocado", entry_price=entry)
    fee = taker_fee(instrument, params)
    if fee.rate is None:
        return _reject(fee.reason or "comision_no_verificada")
    f = fee.rate
    g = params.g_1m.get(symbol)
    if g is None:
        return _reject("parametro_ausente: g_1m")
    t_max = params.t_max_seconds.get(family)
    if t_max is None:
        return _reject(f"parametro_ausente: t_max[{family}]")

    funding_cost_per_unit = Decimal(0)
    n_f: int | None = None
    rho: Decimal | None = None
    b_d: Decimal | None = Decimal(0)
    if isinstance(metadata, FuturesMetadata):
        if instrument.funding is None:
            return _reject("funding_ausente")
        rate = funding_mod.projected_rate(instrument.funding, metadata, direction, at, params)
        if rate.rate is None:
            return _reject(rate.reason)
        count = funding_mod.settlement_count(
            instrument.funding, at, at, timedelta(seconds=t_max), booked_through=None
        )
        if count.quality != "completa":
            return _reject("estimacion_incompleta", flags=count.flags)
        n_f, rho = count.n_f, rate.rate
        funding_cost_per_unit = n_f * rho * max(entry, stop)
        sides = params.b_d.get(symbol)
        b_d = sides.for_direction(direction) if sides is not None else None
        if b_d is None:
            return _reject("parametro_ausente: b_d")
        if metadata.risk_tiers is None:
            return _reject("parametro_ausente: tabla_de_tramos")
        multiplier = metadata.multiplier
        step = Decimal(metadata.lot_size)
        level_one = metadata.risk_tiers.tiers[0].max_risk_limit
        caps = [
            Decimal(metadata.max_order_qty),
            directed_quotient(
                level_one, multiplier * entry, step, DOWN, reason="n3", trace=Trace()
            ),
            directed_quotient(
                snapshot.account.cash_free,
                multiplier * entry,
                step,
                DOWN,
                reason="n2",
                trace=Trace(),
            ),
        ]
    else:
        if not (isinstance(metadata, SpotMetadata)):
            raise RuntimeError("broken invariant: isinstance(metadata, SpotMetadata)")
        multiplier = Decimal(1)
        step = metadata.base_order_step
        caps = [
            quantize(metadata.max_base_order_size, step, DOWN, reason="max", trace=Trace()),
            directed_quotient(
                snapshot.account.cash_free, entry, step, DOWN, reason="q2", trace=Trace()
            ),
        ]

    def costs(units: Decimal, probe: Trace) -> tuple[Decimal, Decimal] | None:
        exposure = units * multiplier
        s_in = slippage(
            instrument, exposure, entry, entry_side(direction), at, params, probe, for_entry=True
        )
        s_out = slippage(
            instrument, exposure, stop, exit_side(direction), at, params, probe, for_entry=True
        )
        if s_in.value is None or s_out.value is None:
            return None
        return s_in.value, stress_exit(s_out.value, params, probe)

    def per_unit(s_e: Decimal, s_x: Decimal) -> Decimal:
        price_part = direction * (entry - stop) + entry * (f + s_e) + stop * (f + s_x)
        return multiplier * (price_part + (funding_cost_per_unit if not spot else 0))

    def fits(k: int) -> bool:
        if k == 0:
            return True
        units = k * step
        probe = Trace()
        found = costs(units, probe)
        if found is None:
            return False
        s_e, s_x = found
        r_plan = up18(units * per_unit(s_e, s_x), reason="r_plan", trace=probe)
        money = units * multiplier * entry * (1 / LEVERAGE + f + s_e)
        return r_plan <= r_max and money <= snapshot.account.cash_free

    cap_steps = int(min(caps) / step)
    if cap_steps <= 0:
        return _reject("por_debajo_del_minimo", r_max=r_max)
    lo, hi = 0, cap_steps
    while lo < hi:
        middle = (lo + hi + 1) // 2
        if fits(middle):
            lo = middle
        else:
            hi = middle - 1
    # the next step must not fit: it breaks a condition or a cap (checked by the tests)
    next_step_fits = lo < cap_steps and fits(lo + 1)
    units = lo * step
    exposure = units * multiplier
    if spot:
        if not (isinstance(metadata, SpotMetadata)):
            raise RuntimeError("broken invariant: isinstance(metadata, SpotMetadata)")
        if units < metadata.min_base_order_size or units * entry < metadata.min_funds:
            return _reject("por_debajo_del_minimo", r_max=r_max)
    elif units < step:
        return _reject("por_debajo_del_minimo", r_max=r_max)

    found = costs(units, trace)
    if not (found is not None):
        raise RuntimeError("broken invariant: found is not None")
    s_e, s_x = found
    r_plan = up18(units * per_unit(s_e, s_x), reason="r_plan", trace=trace)
    tick = metadata.tick_size
    toward_loss = DOWN if direction == 1 else UP
    worst = quantize(
        stop * (1 - direction * (b_d + g + s_x)), tick, toward_loss, reason="p_peor", trace=trace
    )
    funding_total = exposure * funding_cost_per_unit if not spot else Decimal(0)
    l_est = up18(
        exposure * (direction * (entry - worst) + entry * (f + s_e) + worst * f) + funding_total,
        reason="l_est",
        trace=trace,
    )
    binding = "riesgo_dinero_o_profundidad" if lo < cap_steps else "maximos"
    check: liquidation.LiquidationCheck | None = None
    if isinstance(metadata, FuturesMetadata):
        margin = exposure * entry / LEVERAGE
        check = liquidation.check(
            direction=direction,
            entry_notional=exposure * entry,
            quantity=exposure,
            margin=margin,
            projected_funding=funding_total,
            stop=stop,
            tier_value=exposure * entry,
            tiers=metadata.risk_tiers,
            taker_fee_rate=metadata.taker_fee_rate,
            b_d=b_d,
            g=g,
            s_x_est=s_x,
            m_safe=params.m_safe,
            tick=tick,
            trace=trace,
        )
        if check.holds is not True:
            return Sizing(
                None,
                "liquidacion_antes_que_el_stop" if check.holds is False else "no_evaluable",
                liquidation=check,
                r_max=r_max,
            )
    return Sizing(
        quantity=units,
        reason="aprobable",
        binding=binding,
        contracts=int(units) if not spot else None,
        exposure=exposure,
        entry_price=entry,
        fee=f,
        s_e=s_e,
        s_x_est=s_x,
        n_f=n_f,
        rho_proy=rho,
        r_plan=r_plan,
        l_est=l_est,
        r_max=r_max,
        liquidation=check,
        next_step_fits=next_step_fits,
    )
