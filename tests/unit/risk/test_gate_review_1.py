"""The first review of the code of F4-E3: F4E3-16 to F4E3-24 (02 §6.10.12)."""

from __future__ import annotations

import math
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction

import pytest
from pydantic import ValidationError

from kbot.core.jcs import canonicalize
from kbot.risk.quantize import Trace, to_record
from kbot.risk.snapshot import Book, Quote, Quotes
from kbot.risk.states import InvalidSnapshot, OwnerAction, evaluar
from tests.unit.risk.support import (
    AT,
    LIMITS,
    D,
    futures_instrument,
    futures_position,
    healthy,
    snapshot,
    spot_instrument,
    spot_position,
)
from tests.unit.risk.test_gate_and_states import MIDNIGHT, P, decide, entry, running

E18 = Fraction(1, 10**18)


def up18(value: Fraction) -> Fraction:
    return Fraction(math.ceil(value / E18)) * E18


def down18(value: Fraction) -> Fraction:
    return Fraction(math.floor(value / E18)) * E18


def owner_close(position_id: str, quantity: str = "1") -> dict:
    return {
        "intent_id": "c",
        "kind": "cierre",
        "origin": "propietario",
        "created_at": AT,
        "position_id": position_id,
        "quantity": D(quantity),
    }


def stop_move(position_id: str, new_stop: Decimal) -> dict:
    return {
        "intent_id": "m",
        "kind": "acercar_stop",
        "origin": "propietario",
        "created_at": AT,
        "position_id": position_id,
        "new_stop": new_stop,
    }


# -- F4E3-16: the record holds the whole contract -------------------------------------------------
def test_the_evaluation_keeps_its_roundings_and_serializes() -> None:
    foto = snapshot((spot_instrument(),), cash="7000", spot_positions=(spot_position(),))
    trace = Trace()
    evaluation = evaluar(foto, running(), (), P, LIMITS, trace)
    assert evaluation.roundings and evaluation.roundings == tuple(trace.roundings)
    canonicalize(to_record(evaluation))


def test_every_decision_path_keeps_its_roundings_and_its_amounts_before() -> None:
    foto = snapshot((spot_instrument(),), cash="7000", spot_positions=(spot_position(),))
    moved = decide(foto, stop_move("p-spot", Decimal.from_float(2950.1)))
    assert moved.decision.result == "aprobada" and moved.decision.stop == D("2950")
    assert any(r.reason == "stop_nuevo" for r in moved.decision.roundings)
    closed = decide(foto, owner_close("p-spot", "0.5"))
    blocked = decide(foto, entry(symbol="ETH-USDT", stop="2900"), state=running(halt_dd_since=AT))
    for result in (moved, closed, blocked):
        decision = result.decision
        assert decision.r_total_before is not None and decision.cap_b2_before is not None
        canonicalize(to_record(result))
    assert blocked.decision.reason == "halt_dd"


def test_an_approved_entry_carries_its_amounts_after_from_the_exact_values() -> None:
    spot = spot_position(q="0.9", cost="2700", stop="2900")
    foto = snapshot((spot_instrument(), futures_instrument()), cash="7300", spot_positions=(spot,))
    result = decide(foto, entry())
    decision, evaluation = result.decision, result.evaluation
    assert decision.result in ("aprobada", "reducida")
    e0 = Fraction(evaluation.state.e0_exact)
    prudent = Fraction(evaluation.valuation.e_prudent_exact)
    total = Fraction(evaluation.risk.total_exact)
    plan = Fraction(decision.sizing_b2.r_plan)
    budget = e0 * Fraction(LIMITS.max_daily_loss_pct) / 100
    assert Fraction(decision.r_total_after) == up18(total + plan)
    assert Fraction(decision.cap_b1_after) == down18(budget - max(0, e0 - prudent) - total - plan)
    assert Fraction(decision.cap_b2_after) == down18(budget + prudent - e0 - total - plan)
    # the measures without effect see the proposal: the new XBT exposure and its coupling
    assert any(base == "XBT" and side == 1 for base, side, _ in decision.exposure_by_base)
    assert any({c.first, c.second} == {"ETH-USDT", "XBTUSDTM"} for c in decision.couplings)
    canonicalize(to_record(result))


# -- F4E3-17: a reliable state carries a reliable peak, and no reference ahead -------------------
@pytest.mark.parametrize(
    "changes",
    [
        {"peak_exact": None},
        {"peak_at": None},
        {"peak_floor_exact": None},
        {"peak_exact": D("0"), "peak_floor_exact": D("0")},
        {"peak_exact": D("-1"), "peak_floor_exact": D("-1")},
        {"peak_floor_exact": D("10001")},
        {"cutoff_at": None},
        {"e0_at": None},
        {"daily_limit_until": MIDNIGHT},
    ],
)
def test_a_reliable_state_that_breaks_its_invariants_cannot_be_built(changes) -> None:
    with pytest.raises(ValidationError):
        running(**changes)
    with pytest.raises(ValidationError):
        OwnerAction(
            kind="restablecer_estado",
            audit_id="1",
            restored={**running().model_dump(), **changes},  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"peak_exact": None, "peak_at": None, "peak_floor_exact": None},
        {"peak_at": AT + timedelta(days=1)},
        {"e0_at": AT + timedelta(seconds=30)},
        {"halt_dd_since": AT + timedelta(seconds=1)},
        {"e0_at": MIDNIGHT + timedelta(minutes=11)},
    ],
)
def test_a_saved_state_that_cannot_be_trusted_is_a_lost_one(changes) -> None:
    broken = running().model_copy(update=changes)  # model_copy does not validate
    result = decide(snapshot((futures_instrument(),)), entry(), state=broken)
    assert "estado_no_fiable" in result.evaluation.account_blocks
    assert any(f.startswith("estado_guardado_no_valido") for f in result.evaluation.flags)
    assert result.decision.reason == "estado_no_fiable"
    assert result.evaluation.measures.drawdown is None


@pytest.mark.parametrize(
    "changes",
    [
        {"peak_at": AT + timedelta(days=1)},
        {"e0_at": AT + timedelta(seconds=30)},
        {"peak_exact": None, "peak_at": None, "peak_floor_exact": None},
    ],
)
def test_a_rebuilt_state_that_cannot_be_trusted_is_rejected(changes) -> None:
    foto = snapshot((futures_instrument(),))
    lost = evaluar(foto, "estado_perdido", (), P, LIMITS).state
    rebuilt = running().model_copy(update=changes)
    action = OwnerAction.model_construct(kind="restablecer_estado", audit_id="1", restored=rebuilt)
    result = decide(foto, entry(), state=lost, actions=(action,))
    applied = result.evaluation.actions[0]
    assert not applied.applied and applied.reason.startswith("estado_reconstruido_no_valido")
    assert result.decision.reason == "estado_no_fiable"


# -- F4E3-18: an input that is only a lower bound makes the condition not evaluable -------------
def _futures_with(direction: int, **changes: object):  # type: ignore[no-untyped-def]
    instrument = futures_instrument(**{k: v for k, v in changes.items() if k != "no_funding"})
    if changes.get("no_funding"):
        instrument = instrument.model_copy(update={"funding": None})
    stop = "59000" if direction == 1 else "61000"
    position = futures_position(direction=direction, stop=stop)
    return snapshot((instrument,), cash="9400", futures_positions=(position,))


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize(
    "changes",
    [{"no_funding": True}, {"cap": None}, {"atr": None}, {"age": 120.0}],
    ids=["sin_funding", "sin_tope", "sin_atr", "diferencial_no_fresco"],
)
def test_the_condition_with_a_lower_bound_input_is_not_evaluable_and_recovers(
    direction, changes
) -> None:
    complete = _futures_with(direction)
    healthy_check = evaluar(complete, running(), (), P, LIMITS)
    assert healthy_check.liquidation_checks[0][1].holds is True
    incomplete = evaluar(_futures_with(direction, **changes), healthy_check.state, (), P, LIMITS)
    check = incomplete.liquidation_checks[0][1]
    assert check.holds is None and check.missing
    assert incomplete.state.liquidation_failing == ("p-fut",)
    kinds = [e.identity.split(":")[2] for e in incomplete.effects if e.kind == "alerta_liquidacion"]
    assert kinds == ["incumple"]
    back = evaluar(complete, incomplete.state, (), P, LIMITS)
    assert back.liquidation_checks[0][1].holds is True and back.state.liquidation_failing == ()
    kinds = [e.identity.split(":")[2] for e in back.effects if e.kind == "alerta_liquidacion"]
    assert kinds == ["cumple"]
    again = evaluar(complete, back.state, (), P, LIMITS)
    assert not [e for e in again.effects if e.kind == "alerta_liquidacion"]


def test_an_invalid_book_alone_keeps_the_complete_floor() -> None:
    foto = _futures_with(1, instrument_book=Book(valid=False))
    assert evaluar(foto, running(), (), P, LIMITS).liquidation_checks[0][1].holds is True


# -- F4E3-19: the crossing of a moved stop is judged with last ------------------------------------
def _with_last(instrument, last: str | None, age: float = 1.0):  # type: ignore[no-untyped-def]
    quotes = instrument.quotes
    last_quote = (
        Quote(price=D(last), observed_at=AT - timedelta(seconds=age)) if last is not None else None
    )
    return instrument.model_copy(
        update={"quotes": Quotes(bid=quotes.bid, ask=quotes.ask, last=last_quote, mark=quotes.mark)}
    )


@pytest.mark.parametrize(
    ("direction", "mark", "last", "new_stop", "flags"),
    [
        (1, "60000", "59400", "59500", ("stop_atravesado_al_mover",)),
        (1, "59400", "60000", "59500", ()),
        (-1, "60000", "60600", "60500", ("stop_atravesado_al_mover",)),
        (-1, "60600", "60000", "60500", ()),
    ],
)
def test_a_moved_stop_crosses_by_last_not_by_the_valuation(
    direction, mark, last, new_stop, flags
) -> None:
    instrument = _with_last(futures_instrument(bid=mark, ask=str(D(mark) + 1)), last)
    stop = "59000" if direction == 1 else "61000"
    position = futures_position(direction=direction, stop=stop)
    foto = snapshot((instrument,), cash="9400", futures_positions=(position,))
    decision = decide(foto, stop_move("p-fut", D(new_stop))).decision
    assert (decision.result, decision.flags) == ("aprobada", flags)


def test_a_spot_stop_crosses_by_last_and_without_last_it_is_not_evaluable() -> None:
    position = spot_position(stop="2900")
    spread = spot_instrument(bid="2950", ask="2990")
    foto = snapshot((_with_last(spread, "2960"),), cash="7000", spot_positions=(position,))
    assert decide(foto, stop_move("p-spot", D("2955"))).decision.flags == ()
    for last, age in ((None, 1.0), ("2960", 120.0)):
        stale = snapshot((_with_last(spread, last, age),), cash="7000", spot_positions=(position,))
        decision = decide(stale, stop_move("p-spot", D("2955"))).decision
        assert (decision.result, decision.flags) == ("aprobada", ("cruce_no_evaluable",))


# -- F4E3-20: identities that a loss and a restoration cannot bring back --------------------------
def test_two_episodes_across_a_lost_state_have_distinct_identities() -> None:
    applied: set[str] = set()  # F5 applies each identity once, across everything
    seen: list[str] = []

    def step(foto, state):  # type: ignore[no-untyped-def]
        evaluation = evaluar(foto, state, (), P, LIMITS)
        for effect in evaluation.effects:
            assert effect.identity not in applied, effect.identity
            applied.add(effect.identity)
            seen.append(effect.identity)
        return evaluation

    def at(seconds: int, heartbeat: bool):  # type: ignore[no-untyped-def]
        moment = AT + timedelta(seconds=seconds)
        beat = moment - timedelta(seconds=1) if heartbeat else None
        return snapshot((spot_instrument(age=seconds + 1),)).model_copy(
            update={
                "at": moment,
                "health": healthy(
                    watchdog_heartbeat_at=beat,
                    stops_watermark_at=moment,
                    evaluation_id=f"ev-{seconds}",
                ),
            }
        )

    state = step(at(0, True), running(version=4)).state
    state = step(at(10, False), state).state  # the first loss of the watchdog
    state = step(at(20, True), state).state
    lost = step(at(30, True), "estado_perdido")
    assert any(e.kind == "modo_estrategias" for e in lost.effects)  # the mode is sent again
    restore = OwnerAction(kind="restablecer_estado", audit_id="1", restored=running(version=4))
    restored = evaluar(at(40, True), lost.state, (restore,), P, LIMITS)
    for effect in restored.effects:
        assert effect.identity not in applied
        applied.add(effect.identity)
    assert restored.state.version > 4
    step(at(50, False), restored.state)  # the second loss of the watchdog
    appear = [i for i in seen if i.startswith("alerta:sin_watchdog:aparece:")]
    assert len(appear) == 2 and appear[0] != appear[1]


def test_two_processes_that_lose_the_state_in_the_same_instant_are_two_evaluations() -> None:
    """Without a snapshot with form, the process is what tells the two losses apart; the same
    process and the same inputs are a replay, with the same identities."""
    first = InvalidSnapshot(at=AT, reason="x", run_id="run-1", evaluation_id="ev-1")
    second = InvalidSnapshot(at=AT, reason="x", run_id="run-2", evaluation_id="ev-2")
    one = {e.identity for e in evaluar(first, "estado_perdido", (), P, LIMITS).effects}
    two = {e.identity for e in evaluar(second, "estado_perdido", (), P, LIMITS).effects}
    replay = {e.identity for e in evaluar(first, "estado_perdido", (), P, LIMITS).effects}
    assert one and not one & two and replay == one


def test_a_new_account_sends_its_mode() -> None:
    foto = snapshot((futures_instrument(),)).model_copy(
        update={"health": healthy(account_new=True)}
    )
    new = evaluar(foto, "cuenta_nueva", (), P, LIMITS)
    assert [e.data for e in new.effects if e.kind == "modo_estrategias"] == [(("modo", "normal"),)]


# -- F4E3-23: the daily excess is rounded once, from the exact values -----------------------------
@pytest.mark.parametrize(
    ("cash", "excess"),
    [("9799", D("1.000000000000000001")), ("9800.000000000000000001", D("0"))],
)
def test_the_daily_excess_is_rounded_once(cash, excess) -> None:
    e0 = D("10000.00000000000000000101")
    evaluation = evaluar(
        snapshot((futures_instrument(),), cash=cash), running(e0_exact=e0), (), P, LIMITS
    )
    assert evaluation.measures.excess_over_daily_limit == excess
    exact = max(Fraction(0), Fraction(e0) - Fraction(D(cash)) - Fraction(e0) * 2 / 100)
    assert Fraction(excess) == up18(exact)
    record = canonicalize(to_record(evaluation)).decode()
    assert '"reason":"exceso_diario"' in record or excess == 0


# -- F4E3-24: an entry of a strategy names its version and its signal ----------------------------
@pytest.mark.parametrize(
    "changes",
    [
        {"strategy_version": None},
        {"strategy_version": ""},
        {"strategy_version": "  "},
        {"signal_id": None},
        {"signal_id": ""},
        {"origin": "propietario"},
        {"origin": None},
        {"family": ""},
    ],
)
def test_an_entry_without_its_provenance_is_invalid(changes) -> None:
    intent = {**entry(), **changes}
    intent = {k: v for k, v in intent.items() if v is not None}
    decision = decide(snapshot((futures_instrument(),)), intent).decision
    assert decision.result == "rechazada" and decision.reason.startswith("intencion_invalida")


def test_the_owner_closes_without_a_signal() -> None:
    foto = snapshot((spot_instrument(),), cash="7000", spot_positions=(spot_position(),))
    decision = decide(foto, owner_close("p-spot")).decision
    assert decision.result == "aprobada"
    strategy_close = {**owner_close("p-spot"), "origin": "estrategia"}
    assert decide(foto, strategy_close).decision.reason.startswith("intencion_invalida")
    signalled = {**strategy_close, "signal_id": "s-9"}
    assert decide(foto, signalled).decision.result == "aprobada"
