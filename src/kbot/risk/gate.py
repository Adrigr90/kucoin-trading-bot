"""The risk gate: the decision on an intent (spec 02 §6.10.4).

``decidir`` is exactly ``evaluar`` with the same inputs followed by the decision on the next state
(F4E3-13). An intent that breaks its form is rejected with ``intencion_invalida``; it never raises.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, ClassVar, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError, model_validator

from kbot.limits import RiskLimits
from kbot.risk.closes import close_quantity
from kbot.risk.measures import Coupling, couplings, exposure_by_base
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import DOWN, UP, Trace, exact, quantize
from kbot.risk.sizing import Sizing, size_entry
from kbot.risk.snapshot import (
    FuturesMetadata,
    FuturesPosition,
    Instant,
    Snapshot,
    SpotMetadata,
    SpotPosition,
)
from kbot.risk.states import Evaluation, InvalidSnapshot, OwnerAction, RiskState, evaluar
from kbot.risk.valuation import futures_value

Kind = Literal["entrada", "acercar_stop", "alejar_stop", "cierre", "ampliacion"]
Result = Literal["aprobada", "reducida", "rechazada"]

# the order in which a block is reported when several are active (§6.10.3)
ACCOUNT_ORDER = (
    "foto_invalida",
    "estado_no_fiable",
    "arranque",
    "no_reconciliado",
    "parada_general",
    "halt_dd",
    "limite_diario",
    "equity_invalida",
    "equity_no_determinable",
    "estimacion_incompleta",
    "sin_watchdog",
    "stops_sin_supervisar",
    "limites_alterados",
    "e0_pendiente",
)


def _positive_finite(value: Decimal) -> Decimal:
    """A source price or quantity: finite and > 0, of any scale (F4E3-11)."""
    if not value.is_finite() or value <= 0:
        raise ValueError("must be finite and > 0")
    return value


PositiveSource = Annotated[Decimal, AfterValidator(_positive_finite)]


class Intent(BaseModel):
    """The intent of `svc-strategy` or of the owner's panel (§6.10.4)."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    # exact sources of any scale: the record keeps them as exact text (F4E3-11)
    EXACT_FIELDS: ClassVar[frozenset[str]] = frozenset({"stop", "new_stop", "quantity"})

    intent_id: str
    kind: Kind
    created_at: Instant
    family: str | None = None
    strategy_version: str | None = None
    signal_id: str | None = None
    symbol: str | None = None
    direction: Literal[1, -1] | None = None
    stop: PositiveSource | None = None
    position_id: str | None = None
    new_stop: PositiveSource | None = None
    quantity: PositiveSource | None = None

    @model_validator(mode="after")
    def _fields_of_its_kind(self) -> Intent:
        if not self.intent_id:
            raise ValueError("intent_id is empty")
        needed = {
            "entrada": ("family", "symbol", "direction", "stop"),
            "acercar_stop": ("position_id", "new_stop"),
            "alejar_stop": ("position_id", "new_stop"),
            "cierre": ("position_id", "quantity"),
            "ampliacion": ("position_id",),
        }[self.kind]
        missing = [name for name in needed if getattr(self, name) is None]
        if missing:
            raise ValueError(f"{self.kind} needs {', '.join(missing)}")
        return self


@dataclass(frozen=True)
class Decision:
    """The decision and everything that produced it, ready for ``to_record`` (F4-A11)."""

    result: Result
    reason: str
    intent: Intent | None
    stop_source_exact: Decimal | None = None
    stop: Decimal | None = None
    quantity: Decimal | None = None
    sizing_dm: Sizing | None = None
    sizing_b2: Sizing | None = None
    r_total_before: Decimal | None = None
    cap_b1_before: Decimal | None = None
    cap_b2_before: Decimal | None = None
    cap_b2_after: Decimal | None = None
    budget: Decimal | None = None
    # V_p of each position D20 looked at, exact (§6.9.4): the record keeps it as exact text
    d20_checked_exact: tuple[tuple[str, Decimal], ...] = ()
    couplings: tuple[Coupling, ...] = ()
    exposure_by_base: tuple[tuple[str, int, Decimal], ...] = ()
    blocks: tuple[str, ...] = ()
    reservation_expires_at: datetime | None = None
    flags: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class GateResult:
    evaluation: Evaluation
    decision: Decision


@exact
def decidir(
    foto: Snapshot | InvalidSnapshot,
    estado: RiskState | Literal["cuenta_nueva", "estado_perdido"],
    acciones: tuple[OwnerAction, ...],
    intencion: Intent | Mapping[str, object],
    params: RiskParameters,
    limits: RiskLimits,
) -> GateResult:
    trace = Trace()
    evaluation = evaluar(foto, estado, acciones, params, limits, trace)
    try:
        intent = intencion if isinstance(intencion, Intent) else Intent.model_validate(intencion)
    except ValidationError as error:
        first = error.errors()[0]
        reason = f"intencion_invalida: {'.'.join(map(str, first['loc']))}: {first['msg']}"
        return GateResult(evaluation, Decision("rechazada", reason, None))
    if isinstance(foto, InvalidSnapshot):
        # an entry meets the block; a close or a stop move cannot even be checked against a
        # snapshot without form: it is not evaluable, and the stops in force keep running in F5
        reason = "foto_invalida" if intent.kind == "entrada" else "no_evaluable: foto_invalida"
        return GateResult(evaluation, _reject(intent, reason, evaluation))
    return GateResult(evaluation, _decide(foto, evaluation, intent, params, limits, trace))


def _account_block(evaluation: Evaluation) -> str | None:
    active = set(evaluation.account_blocks)
    for code in ACCOUNT_ORDER:
        if code in active:
            return code
    return None


def _reject(intent: Intent, reason: str, evaluation: Evaluation, **extra: object) -> Decision:
    return Decision(  # type: ignore[arg-type]
        "rechazada", reason, intent, blocks=tuple(evaluation.account_blocks), **extra
    )


def _decide(
    foto: Snapshot,
    evaluation: Evaluation,
    intent: Intent,
    params: RiskParameters,
    limits: RiskLimits,
    trace: Trace,
) -> Decision:
    if intent.created_at > foto.at:
        return _reject(intent, "intencion_invalida: created_at posterior a la foto", evaluation)
    if intent.kind == "ampliacion":
        return _reject(intent, "ampliacion_no_admitida", evaluation)
    if intent.kind == "entrada":
        return _entry(foto, evaluation, intent, params, limits, trace)
    position = _position(foto, intent.position_id)
    if position is None:
        return _reject(intent, "intencion_invalida: position_id no está en la foto", evaluation)
    direction = position.direction if isinstance(position, FuturesPosition) else 1
    instrument = foto.instrument(position.symbol)
    if intent.kind == "cierre":
        metadata = instrument.metadata
        step = (
            metadata.base_order_step
            if isinstance(metadata, SpotMetadata)
            else Decimal(metadata.lot_size)
        )
        open_quantity = (
            position.q if isinstance(position, SpotPosition) else Decimal(position.contracts)
        )
        reserved = (
            position.close_reserved
            if isinstance(position, SpotPosition)
            else Decimal(position.close_reserved)
        )
        assert intent.quantity is not None  # noqa: S101 - the model requires it for a close
        quantity = close_quantity(intent.quantity, open_quantity, reserved, step, trace)
        if quantity == 0:
            return _reject(intent, "nada_que_cerrar", evaluation)
        flags = ("stop_disparado_prioritario",) if position.stop_triggered_at else ()
        return Decision(
            "aprobada",
            "cierre_reduce_only",
            intent,
            quantity=quantity,
            blocks=tuple(evaluation.account_blocks),
            flags=flags,
        )
    # a stop move: the final stop, on the tick, in the conservative direction (F4E3-11)
    assert intent.new_stop is not None  # noqa: S101 - the model requires it for a stop move
    new_stop = quantize(
        intent.new_stop,
        instrument.metadata.tick_size,
        DOWN if direction == 1 else UP,
        reason="stop_nuevo",
        trace=trace,
    )
    if new_stop <= 0:
        return _reject(
            intent,
            "intencion_invalida: stop_cero_tras_tick",
            evaluation,
            stop_source_exact=intent.new_stop,
        )
    if intent.kind == "alejar_stop" or direction * (new_stop - position.stop) <= 0:
        return _reject(
            intent,
            "alejar_stop_prohibido",
            evaluation,
            stop_source_exact=intent.new_stop,
            stop=new_stop,
        )
    price = (
        next(
            (
                v.price.value
                for v in evaluation.valuation.positions
                if v.position_id == position.position_id
            ),
            None,
        )
        if evaluation.valuation is not None
        else None
    )
    flags = (
        ("stop_atravesado_al_mover",)
        if price is not None and direction * (price - new_stop) <= 0
        else ()
    )
    return Decision(
        "aprobada",
        "stop_acercado",
        intent,
        stop_source_exact=intent.new_stop,
        stop=new_stop,
        blocks=tuple(evaluation.account_blocks),
        flags=flags,
    )


def _position(foto: Snapshot, position_id: str | None) -> SpotPosition | FuturesPosition | None:
    for position in (*foto.spot_positions, *foto.futures_positions):
        if position.position_id == position_id:
            return position
    return None


def _entry(
    foto: Snapshot,
    evaluation: Evaluation,
    intent: Intent,
    params: RiskParameters,
    limits: RiskLimits,
    trace: Trace,
) -> Decision:
    symbols = {instrument.symbol for instrument in foto.instruments}
    if intent.symbol not in symbols:
        return _reject(intent, "intencion_invalida: symbol no está en la foto", evaluation)
    instrument = foto.instrument(intent.symbol)  # type: ignore[arg-type]
    direction = intent.direction
    if instrument.market == "SPOT" and direction != 1:
        return _reject(intent, "intencion_invalida: Spot solo admite largos", evaluation)
    assert intent.stop is not None and direction is not None  # noqa: S101 - required for an entry
    stop = quantize(
        intent.stop,
        instrument.metadata.tick_size,
        DOWN if direction == 1 else UP,
        reason="stop_entrada",
        trace=trace,
    )
    if stop <= 0:
        return _reject(
            intent,
            "intencion_invalida: stop_cero_tras_tick",
            evaluation,
            stop_source_exact=intent.stop,
        )
    common = {"stop_source_exact": intent.stop, "stop": stop}

    # 1. blocks of the account and of the instrument (also "ocupado")
    block = _account_block(evaluation)
    if block is not None:
        return _reject(intent, block, evaluation, **common)
    instrument_codes = evaluation.blocks_for(instrument.symbol)
    if instrument_codes:
        return _reject(intent, instrument_codes[0], evaluation, **common)
    # 2. the mode of the strategies
    if evaluation.state.strategy_mode != "normal":
        return _reject(intent, f"modo_{evaluation.state.strategy_mode}", evaluation, **common)
    valuation = evaluation.valuation
    measures = evaluation.measures
    if valuation is None or measures.capacities is None or valuation.r_max is None:
        return _reject(intent, "e0_pendiente", evaluation, **common)
    # 3. D20: no averaging down by base asset and direction, Spot and Futures together
    checked = _d20(foto, valuation, instrument.base_asset, direction)
    if any(value < 0 for _, value in checked):
        return _reject(
            intent, "promediar_a_la_baja", evaluation, d20_checked_exact=checked, **common
        )
    # 4. the quantity with B2 as the budget (D27): two complete searches
    cap_b2 = measures.capacities.b2
    budget = min(valuation.r_max, cap_b2)
    family = intent.family or ""
    sizing_dm = size_entry(
        foto,
        valuation,
        symbol=instrument.symbol,
        direction=direction,
        stop=stop,
        family=family,
        params=params,
        limits=limits,
        trace=Trace(),
    )
    sizing_b2 = size_entry(
        foto,
        valuation,
        symbol=instrument.symbol,
        direction=direction,
        stop=stop,
        family=family,
        params=params,
        limits=limits,
        trace=trace,
        budget=budget,
    )
    record = {
        **common,
        "sizing_dm": sizing_dm,
        "sizing_b2": sizing_b2,
        "r_total_before": measures.r_total,
        "cap_b1_before": measures.capacities.b1,
        "cap_b2_before": cap_b2,
        "budget": budget,
        "d20_checked_exact": checked,
        "couplings": couplings(foto),
        "exposure_by_base": tuple(
            (base, side, value)
            for (base, side), value in sorted(exposure_by_base(foto, valuation).items())
        ),
    }
    candidate_dm = sizing_dm.candidate or Decimal(0)
    candidate_b2 = sizing_b2.candidate or Decimal(0)
    if candidate_dm == 0:
        return _reject(intent, sizing_dm.reason, evaluation, **record)
    if candidate_b2 == 0:
        return _reject(intent, "sin_capacidad_b2", evaluation, **record)
    # 5. the condition of §6.3 on the final quantity, q_B2
    if sizing_b2.quantity is None or sizing_b2.r_plan is None:
        return _reject(intent, sizing_b2.reason, evaluation, **record)
    result: Result = "reducida" if candidate_b2 < candidate_dm else "aprobada"
    return Decision(  # type: ignore[arg-type]
        result,
        "b2_limita" if result == "reducida" else "aprobable",
        intent,
        quantity=sizing_b2.quantity,
        cap_b2_after=cap_b2 - sizing_b2.r_plan,
        blocks=tuple(evaluation.account_blocks),
        reservation_expires_at=foto.at + timedelta(seconds=params.reservation_ttl_seconds),
        **record,
    )


def _d20(
    foto: Snapshot,
    valuation,
    base: str,
    direction: int,  # type: ignore[no-untyped-def]
) -> tuple[tuple[str, Decimal], ...]:
    """``V_p = U - C^est`` (§5.6), exact, of every open position with the same base asset and the
    same direction (P-F4-4)."""
    values = {v.position_id: v for v in valuation.positions}
    out = []
    for spot in foto.spot_positions:
        if direction != 1 or foto.instrument(spot.symbol).base_asset != base:
            continue
        value = values[spot.position_id]
        if value.price.value is None:
            continue
        out.append(
            (
                spot.position_id,
                spot.q * value.price.value - spot.spot_cost - value.closing_cost_exact,
            )
        )
    for position in foto.futures_positions:
        instrument = foto.instrument(position.symbol)
        if position.direction != direction or instrument.base_asset != base:
            continue
        metadata = instrument.metadata
        if not isinstance(metadata, FuturesMetadata):
            raise RuntimeError("broken invariant: futures metadata")
        value = values[position.position_id]
        if value.price.value is None:
            continue
        unrealized = (
            futures_value(position, metadata.multiplier, value.price.value) - position.margin
        )
        out.append((position.position_id, unrealized - value.closing_cost_exact))
    return tuple(out)
