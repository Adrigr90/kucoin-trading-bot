"""The quantity of an entry (spec 02 §6.2.5 and §6.9.8).

The quantity is the largest multiple of the step that meets, at once, the planned risk, the money,
the maxima and the visible depth, with the costs evaluated for that same quantity. The conditions
are monotone, so a bisection over the number of steps finds it. Entries are immediate-or-cancel
(F4E2-12) and use λ = 1 (M1). The result is the full typed record that F4-E3 stores (F4E2-23).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from kbot.limits import RiskLimits
from kbot.risk import funding as funding_mod
from kbot.risk import liquidation
from kbot.risk.costs import (
    Slippage,
    entry_side,
    exit_side,
    fresh,
    slippage,
    stress_exit,
    taker_fee,
)
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import (
    DOWN,
    UP,
    Trace,
    TraceRounding,
    directed_quotient,
    exact,
    quantize,
    up18,
)
from kbot.risk.snapshot import FuturesMetadata, Snapshot, SpotMetadata
from kbot.risk.valuation import Valuation

LEVERAGE = Decimal(1)
ONE = Decimal(1)


@dataclass(frozen=True)
class Sizing:
    """An entry size, or the reason why there is none (``quantity`` None), with everything that
    produced it."""

    quantity: Decimal | None
    reason: str
    symbol: str
    direction: int
    family: str
    params_version: str
    params_fingerprint: str
    limits_fingerprint: str
    metadata_version: str | None = None
    risk_tiers_id: str | None = None
    limiting: tuple[str, ...] = ()
    caps: tuple[tuple[str, Decimal], ...] = ()
    contracts: int | None = None
    exposure: Decimal | None = None
    entry_price: Decimal | None = None
    stop: Decimal | None = None
    fee: Decimal | None = None
    entry_slippage: Slippage | None = None
    exit_slippage: Slippage | None = None
    s_e: Decimal | None = None
    s_x_est: Decimal | None = None
    n_f: int | None = None
    rho_proy: Decimal | None = None
    rate_reason: str | None = None
    r_plan: Decimal | None = None
    l_est: Decimal | None = None
    worst_exit: Decimal | None = None
    r_max: Decimal | None = None
    budget: Decimal | None = None
    candidate: Decimal | None = None
    liquidation: liquidation.LiquidationCheck | None = None
    next_step_fits: bool | None = None
    flags: tuple[str, ...] = field(default=())
    roundings: tuple[TraceRounding, ...] = ()


@exact
def size_entry(
    snapshot: Snapshot,
    valuation: Valuation,
    *,
    symbol: str,
    direction: int,
    stop: Decimal,
    family: str,
    strategy_version: str | None,
    params: RiskParameters,
    limits: RiskLimits,
    trace: Trace,
    budget: Decimal | None = None,
) -> Sizing:
    """``budget`` is the effective budget of F4-E3, min(R_max, Cap_B2); by default R_max.

    ``candidate`` is the quantity the search found before the condition of §6.3, also when that
    condition then fails (F4E3-07)."""
    at = snapshot.at
    instrument = snapshot.instrument(symbol)
    metadata = instrument.metadata
    spot = isinstance(metadata, SpotMetadata)
    base = {
        "symbol": symbol,
        "direction": direction,
        "family": family,
        "params_version": params.version,
        "params_fingerprint": params.fingerprint(),
        "limits_fingerprint": limits.fingerprint(),
        "metadata_version": metadata.version,
        "risk_tiers_id": (
            metadata.risk_tiers.table_id
            if isinstance(metadata, FuturesMetadata) and metadata.risk_tiers is not None
            else None
        ),
        "stop": stop,
    }

    def reject(reason: str, **extra: object) -> Sizing:
        return Sizing(  # type: ignore[arg-type]
            None, reason, **base, **extra, roundings=tuple(trace.roundings)
        )

    if spot and direction != 1:
        return reject("spot_sin_cortos")
    if valuation.state != "determinable" or valuation.r_max is None:
        return reject(f"equity_{valuation.state}")
    if valuation.quality != "completa":
        return reject("estimacion_incompleta", flags=valuation.flags)
    r_max = valuation.r_max
    effective = r_max if budget is None else min(r_max, budget)
    if effective <= 0:
        return reject(
            "sin_presupuesto_de_riesgo", r_max=r_max, budget=effective, candidate=Decimal(0)
        )

    quote = instrument.quotes.ask if direction == 1 else instrument.quotes.bid
    if quote is None or not fresh(quote.observed_at, at, params):
        return reject("precio_no_fresco", r_max=r_max)
    entry = quote.price
    if direction * (entry - stop) <= 0:
        return reject("stop_del_lado_equivocado", entry_price=entry, r_max=r_max)
    fee = taker_fee(instrument, params)
    if fee.rate is None:
        return reject(fee.reason or "comision_no_verificada", r_max=r_max)
    f = fee.rate
    # an instrument outside the set has none of its parameters (§6.11.4, §6.11.9)
    for name in ("g_1m", "s_min", "kappa", "k_atr"):
        if symbol not in getattr(params, name):
            return reject(f"parametro_ausente: {name}", r_max=r_max)
    g = params.g_1m[symbol]

    flags: list[str] = []
    funding_cost_per_unit = Decimal(0)
    n_f: int | None = None
    rho: Decimal | None = None
    rate_reason: str | None = None
    b_d: Decimal | None = Decimal(0)
    caps: list[tuple[str, Decimal]]
    if isinstance(metadata, FuturesMetadata):
        if instrument.funding is None:
            return reject("funding_ausente", r_max=r_max)
        # the funding horizon only exists in Futures; Spot never needs it (F4E4-13)
        t_max = params.t_max_for(family, strategy_version)
        if t_max is None:
            return reject(f"parametro_ausente: t_max[{family} {strategy_version}]", r_max=r_max)
        rate = funding_mod.projected_rate(instrument.funding, metadata, direction, at, params)
        rate_reason = rate.reason
        if rate.rate is None:
            return reject(rate.reason, r_max=r_max, rate_reason=rate.reason)
        if rate.reason != "normal":
            flags.append(f"rho_proy={rate.reason}")
        count = funding_mod.settlement_count(
            instrument.funding, at, at, timedelta(seconds=t_max), booked_through=None
        )
        if count.quality != "completa":
            return reject("estimacion_incompleta", flags=count.flags, r_max=r_max)
        n_f, rho = count.n_f, rate.rate
        funding_cost_per_unit = n_f * rho * max(entry, stop)
        sides = params.b_d.get(symbol)
        b_d = sides.for_direction(direction) if sides is not None else None
        if b_d is None:
            return reject("parametro_ausente: b_d", r_max=r_max)
        if metadata.risk_tiers is None:
            return reject("parametro_ausente: tabla_de_tramos", r_max=r_max)
        multiplier = metadata.multiplier
        step = Decimal(metadata.lot_size)
        level_one = metadata.risk_tiers.tiers[0].max_risk_limit
        caps = [
            (
                "max_order_qty",
                quantize(
                    Decimal(metadata.max_order_qty), step, DOWN, reason="cota.n4", trace=trace
                ),
            ),
            (
                "nivel_1",
                directed_quotient(
                    level_one, multiplier * entry, step, DOWN, reason="cota.n3", trace=trace
                ),
            ),
            (
                "margen",
                directed_quotient(
                    snapshot.account.cash_free,
                    multiplier * entry,
                    step,
                    DOWN,
                    reason="cota.n2",
                    trace=trace,
                ),
            ),
        ]
    else:
        if not isinstance(metadata, SpotMetadata):
            raise RuntimeError("broken invariant: spot metadata")
        multiplier = ONE
        step = metadata.base_order_step
        caps = [
            (
                "max_base_order_size",
                quantize(metadata.max_base_order_size, step, DOWN, reason="cota.max", trace=trace),
            ),
            (
                "efectivo",
                directed_quotient(
                    snapshot.account.cash_free, entry, step, DOWN, reason="cota.q2", trace=trace
                ),
            ),
        ]

    def costs(units: Decimal, probe: Trace) -> tuple[Slippage, Slippage, Decimal] | None:
        exposure = units * multiplier
        s_in = slippage(
            instrument, exposure, entry, entry_side(direction), at, params, probe, for_entry=True
        )
        s_out = slippage(
            instrument, exposure, stop, exit_side(direction), at, params, probe, for_entry=True
        )
        if s_in.value is None or s_out.value is None:
            return None
        s_x, _ = stress_exit(s_out.value, instrument.symbol, params, probe)
        return s_in, s_out, s_x

    def per_unit(s_e: Decimal, s_x: Decimal) -> Decimal:
        price_part = direction * (entry - stop) + entry * (f + s_e) + stop * (f + s_x)
        return multiplier * (price_part + (funding_cost_per_unit if not spot else 0))

    def failing(k: int) -> tuple[str, ...]:
        """The conditions that ``k`` steps break: risk, money or depth (the caps are checked
        apart)."""
        if k == 0:
            return ()
        units = k * step
        probe = Trace()
        found = costs(units, probe)
        if found is None:
            return ("profundidad_o_datos",)
        s_in, _, s_x = found
        broken = []
        if up18(units * per_unit(s_in.value, s_x), reason="r_plan", trace=probe) > effective:  # type: ignore[arg-type]
            broken.append("riesgo")
        money = units * multiplier * entry * (1 / LEVERAGE + f + s_in.value)  # type: ignore[operator]
        if money > snapshot.account.cash_free:
            broken.append("dinero")
        return tuple(broken)

    cap_value = min(value for _, value in caps)
    # exact floor of the number of steps, also for steps that are not powers of ten (F4E2-21)
    cap_steps = int(directed_quotient(cap_value, step, ONE, DOWN, reason="pasos", trace=Trace()))
    if cap_steps <= 0:
        return reject(
            "por_debajo_del_minimo",
            r_max=r_max,
            budget=effective,
            caps=tuple(caps),
            candidate=Decimal(0),
        )
    lo, hi = 0, cap_steps
    while lo < hi:
        middle = (lo + hi + 1) // 2
        if not failing(middle):
            lo = middle
        else:
            hi = middle - 1
    if lo < cap_steps:
        limiting = failing(lo + 1)
        next_step_fits = not limiting
    else:
        limiting = tuple(name for name, value in caps if value == cap_value)
        next_step_fits = False
    units = lo * step
    exposure = units * multiplier
    if spot:
        if not isinstance(metadata, SpotMetadata):
            raise RuntimeError("broken invariant: spot metadata")
        if units < metadata.min_base_order_size or units * entry < metadata.min_funds:
            return reject(
                "por_debajo_del_minimo",
                r_max=r_max,
                budget=effective,
                caps=tuple(caps),
                candidate=Decimal(0),
                limiting=limiting,
            )
    elif units < step:
        return reject(
            "por_debajo_del_minimo",
            r_max=r_max,
            budget=effective,
            caps=tuple(caps),
            candidate=Decimal(0),
            limiting=limiting,
        )

    found = costs(units, trace)
    if found is None:
        raise RuntimeError("broken invariant: the chosen quantity has costs")
    s_in, s_out, s_x = found
    s_e = s_in.value
    if s_e is None:
        raise RuntimeError("broken invariant: entry slippage")
    r_plan = up18(units * per_unit(s_e, s_x), reason="r_plan", trace=trace)
    tick = metadata.tick_size
    toward_loss = DOWN if direction == 1 else UP
    worst = quantize(
        stop * (1 - direction * (b_d + g + s_x)), tick, toward_loss, reason="p_peor", trace=trace
    )
    funding_total = exposure * funding_cost_per_unit if not spot else Decimal(0)
    # the stress slippage is in the worst exit price; only the fee is added there (§6.9.17)
    l_est = up18(
        exposure * (direction * (entry - worst) + entry * (f + s_e) + worst * f) + funding_total,
        reason="l_est",
        trace=trace,
    )
    common = {
        "caps": tuple(caps),
        "limiting": limiting,
        "contracts": int(units) if not spot else None,
        "exposure": exposure,
        "entry_price": entry,
        "fee": f,
        "entry_slippage": s_in,
        "exit_slippage": s_out,
        "s_e": s_e,
        "s_x_est": s_x,
        "n_f": n_f,
        "rho_proy": rho,
        "rate_reason": rate_reason,
        "r_plan": r_plan,
        "l_est": l_est,
        "worst_exit": worst,
        "r_max": r_max,
        "budget": effective,
        "candidate": units,
        "next_step_fits": next_step_fits,
    }
    check: liquidation.LiquidationCheck | None = None
    if isinstance(metadata, FuturesMetadata):
        check = liquidation.check(
            direction=direction,
            entry_notional=exposure * entry,
            quantity=exposure,
            margin=exposure * entry / LEVERAGE,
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
            reason = "liquidacion_antes_que_el_stop" if check.holds is False else "no_evaluable"
            return Sizing(  # type: ignore[arg-type]
                None,
                reason,
                **base,
                **common,
                liquidation=check,
                flags=tuple(flags),
                roundings=tuple(trace.roundings),
            )
    return Sizing(  # type: ignore[arg-type]
        units,
        "aprobable",
        **base,
        **common,
        liquidation=check,
        flags=tuple(flags),
        roundings=tuple(trace.roundings),
    )
