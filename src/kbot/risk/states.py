"""The risk states and the evaluation without an intent (spec 02 §6.10.1 to §6.10.7).

``evaluar`` is pure: it takes the snapshot, the saved state (or the declared absence of one), the
owner's pending actions, the parameters and the limits, and returns the next state, the active
blocks, the day's measures, the result of each action and the effects for F5. F5 saves the state
and carries out the effects in the same transaction; this module saves nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError, model_validator

from kbot.limits import RiskLimits
from kbot.risk import funding as funding_mod
from kbot.risk import liquidation
from kbot.risk.costs import taker_fee
from kbot.risk.exposure import Capacities, TotalRisk, capacities, total_risk
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import Trace, TraceRounding, exact, up18
from kbot.risk.references import day_measures, drawdown, next_peak
from kbot.risk.snapshot import FuturesMetadata, Instant, Snapshot
from kbot.risk.valuation import Valuation, regime, value_account

Mode = Literal["normal", "sombra", "suspendidas", "detenidas"]
ActionKind = Literal["reiniciar_pico", "reanudar_tras_dd", "reanudar_parada", "restablecer_estado"]

WATCHDOG_LIMIT = timedelta(seconds=60)  # 02 §4.2
DAY = timedelta(days=1)


def _finite(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("must be finite")
    return value


ExactAmount = Annotated[Decimal, AfterValidator(_finite)]


class RiskState(BaseModel):
    """What persists between evaluations (§6.10.2). F5 saves it and gives it back."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    cutoff_at: Instant | None
    e0_exact: ExactAmount | None
    e0_at: Instant | None
    e0_degraded: bool
    peak_exact: ExactAmount | None
    peak_at: Instant | None
    peak_floor_exact: ExactAmount | None
    daily_limit_until: Instant | None
    halt_dd_since: Instant | None
    general_stop_since: Instant | None
    pending_owner_request: str | None
    unreliable: bool
    run_id: str | None
    active_blocks: tuple[str, ...]
    strategy_mode: Mode
    liquidation_failing: tuple[str, ...]
    version: int

    @model_validator(mode="after")
    def _coherent(self) -> RiskState:
        """The invariants that hold at any instant; a reliable state carries its references
        (F4E3-17). The instants are checked against the snapshot in ``evaluar``."""
        cutoff = self.cutoff_at
        if cutoff is not None and cutoff != last_midnight(cutoff):
            raise ValueError("cutoff_at must be 00:00 UTC (D08)")
        if (self.e0_exact is None) != (self.e0_at is None):
            raise ValueError("e0_exact and e0_at go together")
        if self.e0_degraded and self.e0_at is None:
            raise ValueError("a degraded E0 needs its instant")
        if self.e0_at is not None and (cutoff is None or not cutoff <= self.e0_at < cutoff + DAY):
            raise ValueError("e0_at must be in the day of cutoff_at")
        if self.daily_limit_until is not None and (
            cutoff is None or self.daily_limit_until != cutoff + DAY
        ):
            raise ValueError("daily_limit_until must be the cutoff after cutoff_at")
        if self.version < 0:
            raise ValueError("version must be >= 0")
        if self.unreliable:
            return self
        if cutoff is None or None in (self.peak_exact, self.peak_at, self.peak_floor_exact):
            raise ValueError("a reliable state carries its cutoff, its peak and its floor")
        if self.peak_floor_exact <= 0 or self.peak_floor_exact > self.peak_exact:  # type: ignore[operator]
            raise ValueError("the floor must be > 0 and not above the peak")
        return self


class OwnerAction(BaseModel):
    """An action of the owner, already authenticated and audited by F5 and F7 (§6.10.6)."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    kind: ActionKind
    audit_id: str
    restored: RiskState | None = None


@dataclass(frozen=True)
class InvalidSnapshot:
    """A snapshot that F5 could not build with its form (``SnapshotError``). It names the
    process that tried and the evaluation, as a snapshot's ``Health`` does (F4E3-20)."""

    at: datetime
    reason: str
    run_id: str
    evaluation_id: str

    def __post_init__(self) -> None:
        if not self.evaluation_id.strip():
            raise ValueError("evaluation_id must not be empty")


@dataclass(frozen=True)
class Effect:
    kind: str
    identity: str
    data: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ActionResult:
    audit_id: str
    kind: str
    applied: bool
    reason: str


@dataclass(frozen=True)
class Measures:
    drawdown: Decimal | None
    pnl: Decimal | None
    loss: Decimal | None
    excess_over_daily_limit: Decimal | None
    r_total: Decimal | None
    capacities: Capacities | None


@dataclass(frozen=True)
class Evaluation:
    at: datetime
    state: RiskState
    account_blocks: tuple[str, ...]
    instrument_blocks: tuple[tuple[str, tuple[str, ...]], ...]
    measures: Measures
    actions: tuple[ActionResult, ...]
    effects: tuple[Effect, ...]
    liquidation_checks: tuple[tuple[str, liquidation.LiquidationCheck], ...]
    valuation: Valuation | None
    risk: TotalRisk | None
    flags: tuple[str, ...] = field(default=())
    roundings: tuple[TraceRounding, ...] = ()

    def blocks_for(self, symbol: str) -> tuple[str, ...]:
        for name, codes in self.instrument_blocks:
            if name == symbol:
                return codes
        return ()


def last_midnight(moment: datetime) -> datetime:
    return datetime.combine(moment.date(), time(0), tzinfo=UTC)


def initial_state(at: datetime, limits: RiskLimits) -> RiskState:
    """The state of an account that F5 proves new: no limits, the peak and its floor at the
    initial capital, and E0 pending."""
    return RiskState(
        cutoff_at=last_midnight(at),
        e0_exact=None,
        e0_at=None,
        e0_degraded=False,
        peak_exact=limits.initial_capital_usdt,
        peak_at=at,
        peak_floor_exact=limits.initial_capital_usdt,
        daily_limit_until=None,
        halt_dd_since=None,
        general_stop_since=None,
        pending_owner_request=None,
        unreliable=False,
        run_id=None,
        active_blocks=(),
        strategy_mode="normal",
        liquidation_failing=(),
        version=0,
    )


def lost_state(at: datetime) -> RiskState:
    """The state when the saved one is lost or broken: nothing is trusted (F4E3-01)."""
    return RiskState(
        cutoff_at=last_midnight(at),
        e0_exact=None,
        e0_at=None,
        e0_degraded=False,
        peak_exact=None,
        peak_at=None,
        peak_floor_exact=None,
        daily_limit_until=None,
        halt_dd_since=None,
        general_stop_since=None,
        pending_owner_request="estado_perdido",
        unreliable=True,
        run_id=None,
        active_blocks=(),
        strategy_mode="detenidas",
        liquidation_failing=(),
        version=0,
    )


def _mode(state: RiskState) -> Mode:
    """One effective mode, by precedence (F4E3-02)."""
    if state.general_stop_since is not None or state.unreliable:
        return "detenidas"
    if state.halt_dd_since is not None:
        return "suspendidas"
    if state.daily_limit_until is not None:
        return "sombra"
    return "normal"


def _fresh_instrument(instrument, at: datetime, params: RiskParameters) -> bool:  # type: ignore[no-untyped-def]
    quote = instrument.quotes.bid if instrument.market == "SPOT" else instrument.quotes.mark
    return regime(quote, at, params) == "fresco"


@exact
def evaluar(
    foto: Snapshot | InvalidSnapshot,
    estado: RiskState | Literal["cuenta_nueva", "estado_perdido"],
    acciones: tuple[OwnerAction, ...],
    params: RiskParameters,
    limits: RiskLimits,
    trace: Trace | None = None,
) -> Evaluation:
    """The evaluation of §6.10.3, in its order: form, state, cutoff, actions, valuation, peak,
    E0, measures, limits and blocks, transitions and effects. Its record keeps the roundings it
    made (F4E3-16)."""
    trace = trace if trace is not None else Trace()
    start = len(trace.roundings)
    evaluation = _evaluate(
        foto,
        estado,
        acciones,
        params,
        limits,
        trace,
        foto.health.evaluation_id if isinstance(foto, Snapshot) else foto.evaluation_id,
    )
    return replace(evaluation, roundings=tuple(trace.roundings[start:]))


def state_problem(state: RiskState, at: datetime, params: RiskParameters) -> str | None:
    """Why a state cannot be trusted at ``at``: its invariants, and no reference after the
    snapshot (F4E3-17). None when it can."""
    try:
        RiskState.model_validate(state.model_dump())
    except ValidationError as error:
        return str(error.errors()[0]["msg"])
    for name in ("cutoff_at", "e0_at", "peak_at", "halt_dd_since", "general_stop_since"):
        moment = getattr(state, name)
        if moment is not None and moment > at:
            return f"{name} posterior a la foto"
    if (
        state.e0_at is not None
        and state.cutoff_at is not None
        and state.e0_at > state.cutoff_at + timedelta(seconds=params.tau_max_seconds)
    ):
        return "e0_at fuera de la ventana del corte"
    return None


def _evaluate(  # type: ignore[no-untyped-def]
    foto: Snapshot | InvalidSnapshot,
    estado: RiskState | Literal["cuenta_nueva", "estado_perdido"],
    acciones: tuple[OwnerAction, ...],
    params: RiskParameters,
    limits: RiskLimits,
    trace: Trace,
    evaluation_id: str,
) -> Evaluation:
    at = foto.at
    flags: list[str] = []

    # 2. the state: saved, new (only if F5 proves it) or lost; a saved state that breaks its
    # invariants or holds a reference after the snapshot is a broken one (F4E3-17)
    problem = state_problem(estado, at, params) if isinstance(estado, RiskState) else None
    if isinstance(estado, RiskState) and problem is None:
        previous = estado
    elif estado == "cuenta_nueva" and isinstance(foto, Snapshot) and foto.health.account_new:
        previous = initial_state(at, limits)
    else:
        previous = lost_state(at)
        if estado == "cuenta_nueva":
            flags.append("cuenta_nueva_sin_acreditar")
        if problem is not None:
            flags.append(f"estado_guardado_no_valido: {problem}")
    # a state that does not come from a saved one: the strategies' mode is not known (F4E3-20)
    fresh_start = previous is not estado
    state = previous.model_dump()

    # 3. the cutoff: it needs only the instant, so it applies also to an invalid snapshot (G8)
    _apply_cutoff(state, at)

    # 1. an invalid snapshot: no valuation and no action; the persistent blocks stay
    if isinstance(foto, InvalidSnapshot):
        blocks = sorted({*_persistent_blocks(RiskState(**state)), "foto_invalida"})
        return _finish(
            at,
            previous,
            state,
            tuple(blocks),
            (),
            Measures(None, None, None, None, None, None),
            tuple(
                ActionResult(a.audit_id, a.kind, False, "foto_invalida")
                for a in sorted(acciones, key=lambda a: a.audit_id)
            ),
            (),
            None,
            None,
            [*flags, f"foto_invalida: {foto.reason}"],
            expired=(),
            fresh_start=fresh_start,
            evaluation_id=evaluation_id,
        )

    # 5. valuation and risk (they do not depend on the state, so they come first)
    valuation = value_account(foto, params, limits, trace)
    risk = total_risk(foto, valuation, params, trace) if valuation.state == "determinable" else None

    # G18: a valuation that mixes two moments, or that nobody supervises, moves no reference
    # and begins no financial limit (02 §7.7.1)
    suspended = _suspended(foto, params)

    # 4. the owner's actions, in the order of their audit id
    results: list[ActionResult] = []
    for action in sorted(acciones, key=lambda a: a.audit_id):
        results.append(_apply(action, state, foto, valuation, params, limits, trace, suspended))
    # a restored state may come from an earlier day: its cutoff applies now (G8)
    _apply_cutoff(state, at)

    # 6. the peak, only from a reliable one
    if state["peak_exact"] is not None and not state["unreliable"] and not suspended:
        new_peak = next_peak(
            state["peak_exact"], valuation, limits, floor=state["peak_floor_exact"]
        )
        if new_peak != state["peak_exact"]:
            state["peak_exact"], state["peak_at"] = new_peak, at

    # 7. E0 if pending: the first determinable snapshot of [cutoff, cutoff + τ_max]
    if state["e0_exact"] is None and not state["unreliable"] and not suspended:
        start = state["cutoff_at"]
        window_end = start + timedelta(seconds=params.tau_max_seconds)
        if (
            start <= at <= window_end
            and valuation.state == "determinable"
            and valuation.e_market_exact is not None
        ):
            state["e0_exact"] = valuation.e_market_exact
            state["e0_at"] = at
            state["e0_degraded"] = at > start + timedelta(seconds=params.tau_fresh_seconds)

    # 8. measures: the drawdown needs a reliable peak; the day's ones need E0 (F4E3-14)
    determinable = valuation.state == "determinable" and valuation.e_prudent_exact is not None
    dd = None
    if determinable and state["peak_exact"] is not None and not state["unreliable"]:
        dd = drawdown(state["peak_exact"], valuation.e_prudent_exact, trace)  # type: ignore[arg-type]
    pnl = loss = excess = None
    caps = None
    if determinable and state["e0_exact"] is not None:
        day = day_measures(state["e0_exact"], valuation.e_prudent_exact, trace)  # type: ignore[arg-type]
        pnl, loss = day.pnl, day.loss
        budget = state["e0_exact"] * limits.max_daily_loss_pct / 100
        # from the exact values, rounded once (F4E3-23)
        exact_loss = max(Decimal(0), state["e0_exact"] - valuation.e_prudent_exact)
        excess = up18(max(Decimal(0), exact_loss - budget), reason="exceso_diario", trace=trace)
        if risk is not None and risk.total_exact is not None:
            caps = capacities(
                state["e0_exact"],
                valuation.e_prudent_exact,
                risk.total_exact,  # type: ignore[arg-type]
                risk.quality,
                limits,
                trace,
            )
    measures = Measures(dd, pnl, loss, excess, risk.total if risk else None, caps)

    # 9. limits and blocks; ``began`` keeps the persistent ones that begin here, also when
    # the cutoff lifted yesterday's daily limit in this same evaluation (G6)
    began: list[str] = []
    # the operating loss (rounded up) against the exact budget: it triggers no later (G6)
    if (
        loss is not None
        and not suspended
        and loss >= state["e0_exact"] * limits.max_daily_loss_pct / 100
        and state["daily_limit_until"] is None
    ):
        state["daily_limit_until"] = state["cutoff_at"] + timedelta(days=1)
        began.append("limite_diario")
    if (
        dd is not None
        and not suspended
        and dd >= limits.max_drawdown_pct / 100
        and state["halt_dd_since"] is None
    ):
        state["halt_dd_since"] = at
        state["pending_owner_request"] = "halt_dd"
        began.append("halt_dd")
    if (not foto.health.invariants_ok or foto.account.deficit > 0) and state[
        "general_stop_since"
    ] is None:
        state["general_stop_since"] = at
        began.append("parada_general")

    account = {*_persistent_blocks(RiskState(**state)), *suspended}
    if foto.health.run_id != state["run_id"]:
        if foto.health.reconciled and valuation.all_fresh:
            state["run_id"] = foto.health.run_id
        else:
            account.add("arranque")
    if not foto.health.reconciled:
        account.add("no_reconciliado")
    if valuation.state == "no_determinable":
        account.add("equity_no_determinable")
    elif valuation.state == "invalida":
        account.add("equity_invalida")
    if valuation.quality != "completa" or (risk is not None and risk.quality != "completa"):
        account.add("estimacion_incompleta")
    heartbeat = foto.health.watchdog_heartbeat_at
    if heartbeat is None or at - heartbeat >= WATCHDOG_LIMIT:
        account.add("sin_watchdog")
    if foto.health.limits_fingerprint != limits.fingerprint():
        account.add("limites_alterados")
    if state["e0_exact"] is None:
        account.add("e0_pendiente")

    instrument_blocks = _instrument_blocks(foto, params)
    checks, failing = _liquidation_checks(foto, valuation, risk, params, trace)
    expired = tuple(r for r in foto.reservations if r.kind == "entrada" and r.expires_at <= at)
    return _finish(
        at,
        previous,
        state,
        tuple(sorted(account)),
        instrument_blocks,
        measures,
        tuple(results),
        checks,
        valuation,
        risk,
        flags,
        expired=expired,
        failing=failing,
        began=tuple(began),
        fresh_start=fresh_start,
        evaluation_id=evaluation_id,
    )


def _suspended(foto: Snapshot, params: RiskParameters) -> tuple[str, ...]:
    """The blocks with which a valuation does not move the financial state (G18): the account
    is half settled, or the stops are not supervised. The general stop does not depend on
    them: a deficit and a broken invariant are settled facts, not a valuation."""
    found = []
    if foto.health.cuenta_a_medias:
        found.append("cuenta_a_medias")
    watermark = foto.health.stops_watermark_at
    if watermark is None or foto.at - watermark >= timedelta(seconds=params.tau_exec_seconds):
        found.append("stops_sin_supervisar")
    return tuple(found)


def _apply_cutoff(state: dict, at: datetime) -> None:  # type: ignore[type-arg]
    """D08: in the first evaluation at or after the cutoff that follows ``cutoff_at``, the daily
    limit is lifted and E0 becomes pending. Several missed cutoffs apply once, the last one."""
    cutoff = state["cutoff_at"]
    if cutoff is None or at >= cutoff + timedelta(days=1):
        state["cutoff_at"] = last_midnight(at)
        state["daily_limit_until"] = None
        state["e0_exact"] = None
        state["e0_at"] = None
        state["e0_degraded"] = False


def _persistent_blocks(state: RiskState) -> tuple[str, ...]:
    blocks = []
    if state.unreliable:
        blocks.append("estado_no_fiable")
    if state.daily_limit_until is not None:
        blocks.append("limite_diario")
    if state.halt_dd_since is not None:
        blocks.append("halt_dd")
    if state.general_stop_since is not None:
        blocks.append("parada_general")
    return tuple(blocks)


def _apply(  # type: ignore[no-untyped-def]
    action: OwnerAction,
    state: dict,
    foto: Snapshot,
    valuation: Valuation,
    params: RiskParameters,
    limits: RiskLimits,
    trace: Trace,
    suspended: tuple[str, ...],
) -> ActionResult:
    def result(applied: bool, reason: str) -> ActionResult:
        return ActionResult(action.audit_id, action.kind, applied, reason)

    if action.kind == "restablecer_estado":
        if not state["unreliable"]:
            return result(False, "estado_fiable")
        if action.restored is None or action.restored.unreliable:
            return result(False, "estado_reconstruido_no_valido")
        # the same checks as a saved state: its invariants and no reference ahead (F4E3-17)
        problem = state_problem(action.restored, foto.at, params)
        if problem is not None:
            return result(False, f"estado_reconstruido_no_valido: {problem}")
        # it cannot have fewer persistent blocks than this state: a general stop that began
        # while the state was lost is in F5's audit too (§6.10.6)
        restored = action.restored.model_dump()
        if any(
            state[key] is not None and restored[key] is None
            for key in ("daily_limit_until", "halt_dd_since", "general_stop_since")
        ):
            return result(False, "estado_reconstruido_no_valido: faltan bloqueos persistentes")
        state.update(restored)
        return result(True, "aplicada")
    if action.kind == "reiniciar_pico":
        # a lost state has no peak to reset: restablecer_estado goes first, and would
        # otherwise overwrite this reset without saying so
        if state["unreliable"]:
            return result(False, "estado_no_fiable")
        if suspended:
            return result(False, suspended[0])
        market = valuation.e_market_exact
        if (
            valuation.state != "determinable"
            or not valuation.all_fresh
            or market is None
            or market <= 0
        ):
            return result(False, "pico_no_valido")
        state["peak_exact"] = state["peak_floor_exact"] = market
        state["peak_at"] = foto.at
        return result(True, "aplicada")
    if action.kind == "reanudar_tras_dd":
        if state["halt_dd_since"] is None:
            return result(False, "sin_halt_dd")
        if suspended:
            return result(False, suspended[0])
        if (
            state["unreliable"]
            or state["peak_exact"] is None
            or valuation.state != "determinable"
            or valuation.e_prudent_exact is None
        ):
            return result(False, "dd_no_evaluable")
        dd = drawdown(state["peak_exact"], valuation.e_prudent_exact, trace)
        if dd >= limits.max_drawdown_pct / 100:
            return result(False, "dd_aun_activo")
        state["halt_dd_since"] = None
        state["pending_owner_request"] = None
        return result(True, "aplicada")
    # reanudar_parada
    if state["general_stop_since"] is None:
        return result(False, "sin_parada")
    if not foto.health.invariants_ok or foto.account.deficit > 0:
        return result(False, "causa_no_resuelta")
    state["general_stop_since"] = None
    return result(True, "aplicada")


def _instrument_blocks(
    foto: Snapshot, params: RiskParameters
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    at = foto.at
    out = []
    held = {p.symbol for p in (*foto.spot_positions, *foto.futures_positions)}
    triggered = {
        p.symbol for p in (*foto.spot_positions, *foto.futures_positions) if p.stop_triggered_at
    }
    reserved = {r.symbol for r in foto.reservations if r.kind == "entrada" and r.expires_at > at}
    for instrument in foto.instruments:
        codes = []
        if not _fresh_instrument(instrument, at, params):
            codes.append("datos_antiguos")
        if instrument.symbol in triggered:
            codes.append("stop_atravesado_pendiente")
        if instrument.symbol in foto.health.failed_risk_events:
            codes.append("evento_de_riesgo_fallido")
        if instrument.funding is not None and funding_mod.calendar_changed(instrument.funding, at):
            codes.append("calendario_cambiado")
        if not instrument.book.valid:
            # without a valid book the depth is 0 (F4E2-26): «profundidad insuficiente» (§6.10.3)
            codes.append("profundidad_insuficiente")
        if taker_fee(instrument, params).rate is None:
            codes.append("comision_no_verificada")
        if instrument.symbol in held or instrument.symbol in reserved:
            codes.append("ocupado")
        if codes:
            out.append((instrument.symbol, tuple(codes)))
    return tuple(out)


def _liquidation_checks(  # type: ignore[no-untyped-def]
    foto: Snapshot,
    valuation: Valuation,
    risk: TotalRisk | None,
    params: RiskParameters,
    trace: Trace,
):
    """§6.10.7: the condition of §6.3 for each open Futures position, with its own table, its
    M_act, its F^proy and its s_x^est. Without them it cannot be evaluated, and it fails."""
    checks = []
    failing = []
    prices = {v.position_id: v.price.value for v in valuation.positions}
    open_risks = {r.position_id: r for r in risk.positions} if risk is not None else {}
    for position in foto.futures_positions:
        instrument = foto.instrument(position.symbol)
        metadata = instrument.metadata
        if not isinstance(metadata, FuturesMetadata):
            raise RuntimeError("broken invariant: futures metadata")
        quantity = position.contracts * metadata.multiplier
        price = prices.get(position.position_id)
        sides = params.b_d.get(position.symbol)
        g = params.g_1m.get(position.symbol)
        check = liquidation.check(
            direction=position.direction,
            entry_notional=position.entry_notional,
            quantity=quantity,
            margin=position.margin,
            projected_funding=(
                open_risks[position.position_id].funding.value_exact
                if position.position_id in open_risks
                else Decimal(0)
            ),
            stop=position.stop,
            tier_value=max(position.opening_value, quantity * price)
            if price
            else position.opening_value,
            tiers=position.risk_tiers,
            taker_fee_rate=metadata.taker_fee_rate,
            b_d=sides.for_direction(position.direction) if sides is not None else None,
            g=g,
            s_x_est=(
                open_risks[position.position_id].s_x_est
                if position.position_id in open_risks
                else None
            ),
            m_safe=params.m_safe,
            tick=metadata.tick_size,
            trace=trace,
        )
        # an input that is only a lower bound makes the condition not evaluable (F4E3-18)
        incomplete = _incomplete_inputs(open_risks.get(position.position_id))
        if incomplete:
            check = liquidation.LiquidationCheck(
                None, (*check.missing, *incomplete), None, None, None, None, None, None, None
            )
        checks.append((position.position_id, check))
        if check.holds is not True:
            failing.append(position.position_id)
    return tuple(checks), tuple(sorted(failing))


def _incomplete_inputs(open_risk) -> tuple[str, ...]:  # type: ignore[no-untyped-def]
    """The inputs of §6.3 that are only a lower bound: the projected funding and the exit
    slippage of the position (§6.9.10). An invalid book alone keeps the floor of §6.2.2, a
    complete estimate, so it is not one of them."""
    if open_risk is None:
        return ()
    out = []
    projected = open_risk.funding
    if projected.quality != "completa":
        out.append(f"funding: {', '.join(projected.flags) or projected.rate_reason}")
    slip = open_risk.exit_slippage
    if slip is not None and slip.quality != "completa":
        out.append(f"s_x_est: {', '.join(slip.flags)}")
    return tuple(out)


def _finish(  # type: ignore[no-untyped-def]
    at,
    previous: RiskState,
    state: dict,
    account_blocks,
    instrument_blocks,
    measures,
    results,
    checks,
    valuation,
    risk,
    flags,
    *,
    expired,
    failing=None,
    began=(),
    fresh_start=False,
    evaluation_id="",
) -> Evaluation:
    """Transitions and effects, from the difference between the previous state and the next."""
    if failing is None:
        failing = previous.liquidation_failing
    blocks_now = tuple(
        sorted({*account_blocks, *(f"{s}:{c}" for s, codes in instrument_blocks for c in codes)})
    )
    draft = RiskState(**{**state, "active_blocks": blocks_now, "liquidation_failing": failing})
    mode = _mode(draft)
    changed = (
        blocks_now != previous.active_blocks
        or mode != previous.strategy_mode
        or failing != previous.liquidation_failing
        or {
            k: v
            for k, v in state.items()
            if k not in ("active_blocks", "liquidation_failing", "strategy_mode", "version")
        }
        != {
            k: v
            for k, v in previous.model_dump().items()
            if k not in ("active_blocks", "liquidation_failing", "strategy_mode", "version")
        }
    )
    # a restored state brings its version: the sequence goes on from the larger one (F4E3-20)
    base = max(previous.version, state["version"])
    version = base + 1 if changed or base != previous.version else base
    # a transition's identity carries the version and the evaluation's id from F5's audit: a
    # version comes back after a lost state, and two evaluations may share an instant and
    # their inputs, but never their id; the same evaluation repeated keeps it (F4E3-20)
    tag = f"{version}#{evaluation_id}"
    next_state = RiskState(
        **{
            **state,
            "active_blocks": blocks_now,
            "liquidation_failing": failing,
            "strategy_mode": mode,
            "version": version,
        }
    )
    effects: list[Effect] = []
    before, after = set(previous.active_blocks), set(blocks_now)
    # a block that begins again in this evaluation (a new day's limit right after the cutoff
    # lifted yesterday's) appears again, although it was already in the previous state
    for code in sorted((after - before) | (set(began) & after)):
        effects.append(Effect("alerta", f"alerta:{code}:aparece:{tag}", (("bloqueo", code),)))
    for code in sorted(before - after):
        effects.append(Effect("alerta", f"alerta:{code}:desaparece:{tag}", (("bloqueo", code),)))
    # the identity is the block and the instant it began (§6.10.5); the state keeps only the end
    # of the daily limit, which begins in the evaluation that sees it appear
    for code, started in (
        ("limite_diario", at),
        ("halt_dd", next_state.halt_dd_since),
        ("parada_general", next_state.general_stop_since),
    ):
        if code in after and (code not in before or code in began) and started is not None:
            effects.append(
                Effect("cancelar_reservas", f"cancelar_reservas:{code}:{started.isoformat()}")
            )
    if next_state.halt_dd_since is not None and previous.halt_dd_since is None:
        effects.append(
            Effect(
                "peticion_propietario",
                f"peticion:halt_dd:{next_state.halt_dd_since.isoformat()}",
                (("opciones", "mantener|cerrar_todo|cerrar_parte"),),
            )
        )
    if fresh_start and next_state.unreliable:
        effects.append(Effect("peticion_propietario", f"peticion:estado_perdido:{evaluation_id}"))
    # without a saved state, the mode the strategies are in is not known: it is sent (F4E3-20)
    if mode != previous.strategy_mode or fresh_start:
        effects.append(Effect("modo_estrategias", f"modo:{mode}:{tag}", (("modo", mode),)))
    for position_id in sorted(set(failing) - set(previous.liquidation_failing)):
        effects.append(Effect("alerta_liquidacion", f"liquidacion:{position_id}:incumple:{tag}"))
    for position_id in sorted(set(previous.liquidation_failing) - set(failing)):
        effects.append(Effect("alerta_liquidacion", f"liquidacion:{position_id}:cumple:{tag}"))
    for reservation in expired:
        effects.append(
            Effect(
                "caducar_reserva",
                f"caducar:{reservation.reservation_id}:{reservation.expires_at.isoformat()}",
            )
        )
    return Evaluation(
        at=at,
        state=next_state,
        account_blocks=tuple(account_blocks),
        instrument_blocks=tuple(instrument_blocks),
        measures=measures,
        actions=tuple(results),
        effects=tuple(effects),
        liquidation_checks=tuple(checks),
        valuation=valuation,
        risk=risk,
        flags=tuple(flags),
    )
