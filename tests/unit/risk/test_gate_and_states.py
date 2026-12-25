"""The gate and the risk states of F4-E3 (§6.10.9)."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import pytest

from kbot.core.jcs import canonicalize
from kbot.risk.gate import decidir
from kbot.risk.quantize import significant_scale, to_record
from kbot.risk.snapshot import Book, Reservation
from kbot.risk.states import InvalidSnapshot, OwnerAction, RiskState, evaluar
from tests.unit.risk.support import (
    AT,
    LIMITS,
    D,
    futures_instrument,
    futures_position,
    healthy,
    params,
    snapshot,
    spot_instrument,
    spot_position,
)

P = params()
MIDNIGHT = AT.replace(microsecond=0)


def running(**changes: object) -> RiskState:
    """A healthy running state of the day: E0 and the peak at 10.000."""
    values: dict[str, object] = {
        "cutoff_at": MIDNIGHT,
        "e0_exact": D("10000"),
        "e0_at": AT,
        "e0_degraded": False,
        "peak_exact": D("10000"),
        "peak_at": AT,
        "peak_floor_exact": D("10000"),
        "daily_limit_until": None,
        "halt_dd_since": None,
        "general_stop_since": None,
        "pending_owner_request": None,
        "unreliable": False,
        "run_id": "run-1",
        "active_blocks": (),
        "strategy_mode": "normal",
        "liquidation_failing": (),
        "version": 1,
    }
    values.update(changes)
    return RiskState(**values)  # type: ignore[arg-type]


def entry(
    symbol: str = "XBTUSDTM", direction: int = 1, stop: str = "59100", **extra: object
) -> dict:
    return {
        "intent_id": "i-1",
        "kind": "entrada",
        "origin": "estrategia",
        "signal_id": "s-1",
        "created_at": AT,
        "family": "tendencia",
        "strategy_version": "v",
        "symbol": symbol,
        "direction": direction,
        "stop": D(stop),
        **extra,
    }


def decide(foto, intent, state=None, actions=()):  # type: ignore[no-untyped-def]
    return decidir(foto, state or running(), actions, intent, P, LIMITS)


def test_a_healthy_entry_is_approved_with_its_reservation() -> None:
    result = decide(snapshot((futures_instrument(),)), entry())
    decision = result.decision
    assert (decision.result, decision.quantity) == ("aprobada", D("48"))
    assert decision.reservation_expires_at == AT + timedelta(seconds=P.reservation_ttl_seconds)
    assert decision.budget == D("50") and decision.cap_b2_before == D("200")
    canonicalize(to_record(result))


def _with_risk(q: str) -> object:
    spot = spot_instrument()
    cash = str(D("10000") - D(q) * D("3000"))
    return snapshot(
        (spot, futures_instrument()),
        cash=cash,
        spot_positions=(spot_position(q=q, cost=str(D(q) * D("3000")), stop="2900"),),
    )


def test_b2_reduces_or_leaves_no_capacity() -> None:
    reduced = decide(_with_risk("1.8"), entry()).decision
    assert reduced.result == "reducida" and reduced.reason == "b2_limita"
    assert reduced.sizing_dm.candidate == D("48")
    assert D("0") < reduced.quantity < D("48")
    assert reduced.budget == reduced.cap_b2_before < reduced.sizing_b2.r_max
    assert reduced.sizing_b2.r_plan <= reduced.budget
    none_left = decide(_with_risk("3"), entry()).decision
    assert (none_left.result, none_left.reason) == ("rechazada", "sin_capacidad_b2")


@pytest.mark.parametrize(
    ("health", "state", "code"),
    [
        ({"watchdog_heartbeat_at": AT - timedelta(seconds=60)}, None, "sin_watchdog"),
        ({"watchdog_heartbeat_at": None}, None, "sin_watchdog"),
        ({"stops_watermark_at": AT - timedelta(seconds=5)}, None, "stops_sin_supervisar"),
        ({"limits_fingerprint": "otra"}, None, "limites_alterados"),
        ({"reconciled": False}, None, "no_reconciliado"),
        ({"invariants_ok": False}, None, "parada_general"),
        ({"run_id": "run-2", "reconciled": False}, None, "no_reconciliado"),
        ({}, "estado_perdido", "estado_no_fiable"),
    ],
)
def test_each_account_block_rejects_entries(health, state, code) -> None:
    foto = snapshot((futures_instrument(),)).model_copy(update={"health": healthy(**health)})
    result = decidir(foto, state or running(), (), entry(), P, LIMITS)
    assert code in result.evaluation.account_blocks
    assert result.decision.result == "rechazada"


def test_the_watchdog_border_has_no_gap() -> None:
    for age, blocked in (
        (timedelta(seconds=60) - timedelta(microseconds=1), False),
        (timedelta(seconds=60), True),
        (timedelta(seconds=60, microseconds=1), True),
    ):
        foto = snapshot((futures_instrument(),)).model_copy(
            update={"health": healthy(watchdog_heartbeat_at=AT - age)}
        )
        evaluation = evaluar(foto, running(), (), P, LIMITS)
        assert ("sin_watchdog" in evaluation.account_blocks) is blocked


def test_a_new_run_starts_blocked_until_reconciled_and_fresh() -> None:
    foto = snapshot((futures_instrument(),)).model_copy(update={"health": healthy(run_id="run-2")})
    evaluation = evaluar(foto, running(), (), P, LIMITS)
    assert "arranque" not in evaluation.account_blocks and evaluation.state.run_id == "run-2"
    stale = snapshot(
        (futures_instrument(age=120),), futures_positions=(futures_position(),)
    ).model_copy(update={"health": healthy(run_id="run-3")})
    assert "arranque" in evaluar(stale, running(), (), P, LIMITS).account_blocks


def test_the_instrument_is_occupied_by_a_live_entry_reservation() -> None:
    live = Reservation(
        reservation_id="r",
        kind="entrada",
        family="tendencia",
        strategy_version="v",
        symbol="XBTUSDTM",
        direction=1,
        exposure=D("0.048"),
        planned_risk=D("49"),
        cash_reserved=D("2880"),
        expires_at=AT + timedelta(seconds=30),
    )
    occupied = decide(snapshot((futures_instrument(),), cash="7120", reservations=(live,)), entry())
    assert occupied.decision.reason == "ocupado"
    expired = live.model_copy(update={"expires_at": AT})
    free = decide(snapshot((futures_instrument(),), cash="7120", reservations=(expired,)), entry())
    assert free.decision.result in ("aprobada", "reducida")
    assert any(e.kind == "caducar_reserva" for e in free.evaluation.effects)


def test_d20_rejects_a_futures_long_on_a_losing_spot_base() -> None:
    eth_spot = spot_instrument(bid="2900", ask="2900.1")
    eth_futures = futures_instrument(
        symbol="ETHUSDTM", bid="2900", ask="2900.1", atr=1.53125, base_asset="ETH"
    )
    losing = spot_position(q="0.1", cost="300", stop="2800")
    foto = snapshot((eth_spot, eth_futures), cash="9700", spot_positions=(losing,))
    decision = decide(foto, entry(symbol="ETHUSDTM", stop="2800")).decision
    assert decision.reason == "promediar_a_la_baja"
    assert decision.d20_checked_exact[0][1] < 0


def test_a_d20_record_with_more_than_18_decimals_is_kept_exact() -> None:
    """V_p is exact and may need more than 18 decimals: the record keeps it as exact text (the
    state test found a D20 rejection whose record could not be written)."""
    eth_spot = spot_instrument(bid="2900", ask="2900.1")
    eth_futures = futures_instrument(
        symbol="ETHUSDTM", bid="2900", ask="2900.1", atr=1.53125, base_asset="ETH"
    )
    losing = spot_position(q="0.1234567", cost="370.123456789", stop="2800")
    foto = snapshot((eth_spot, eth_futures), cash="9600", spot_positions=(losing,))
    result = decide(foto, entry(symbol="ETHUSDTM", stop="2800"))
    value = result.decision.d20_checked_exact[0][1]
    assert result.decision.reason == "promediar_a_la_baja" and significant_scale(value) > 18
    text = canonicalize(to_record(result)).decode()
    assert json.loads(text)["decision"]["d20_checked_exact"][0][1] == format(value, "f").rstrip("0")


@pytest.mark.parametrize(
    ("kind", "new_stop", "reason"),
    [
        ("acercar_stop", "105", "stop_acercado"),
        ("alejar_stop", "80", "alejar_stop_prohibido"),
        ("acercar_stop", "90.05", "alejar_stop_prohibido"),  # 90,05 to the tick of 0,1 is 90
        ("acercar_stop", "0.05", "intencion_invalida: stop_cero_tras_tick"),
    ],
)
def test_stop_moves(kind, new_stop, reason) -> None:
    instrument = spot_instrument(bid="110", ask="110.1")
    position = spot_position(q="1", cost="100", stop="90")
    foto = snapshot((instrument,), spot_positions=(position,))
    intent = {
        "intent_id": "m",
        "kind": kind,
        "origin": "propietario",
        "created_at": AT,
        "position_id": "p-spot",
        "new_stop": D(new_stop),
    }
    assert decide(foto, intent).decision.reason == reason


def test_closes_pass_any_block_and_amplifications_never_pass() -> None:
    position = spot_position(q="0.999", cost="2997")
    foto = snapshot((spot_instrument(step="0.01"),), spot_positions=(position,)).model_copy(
        update={"health": healthy(watchdog_heartbeat_at=None)}
    )
    close = {
        "intent_id": "c",
        "kind": "cierre",
        "origin": "propietario",
        "created_at": AT,
        "position_id": "p-spot",
        "quantity": D("5"),
    }
    decision = decide(foto, close, state=running(halt_dd_since=AT)).decision
    assert (decision.result, decision.quantity) == ("aprobada", D("0.99"))
    widen = {
        "intent_id": "a",
        "kind": "ampliacion",
        "origin": "propietario",
        "created_at": AT,
        "position_id": "p-spot",
    }
    assert decide(foto, widen).decision.reason == "ampliacion_no_admitida"


@pytest.mark.parametrize(
    "intent",
    [
        entry(stop=Decimal("NaN")),
        entry(stop=D("-1")),
        {
            "intent_id": "c",
            "kind": "cierre",
            "origin": "propietario",
            "created_at": AT,
            "position_id": "p-spot",
            "quantity": D("-1"),
        },
        {
            "intent_id": "c",
            "kind": "cierre",
            "origin": "propietario",
            "created_at": AT,
            "position_id": "nadie",
            "quantity": D("1"),
        },
        entry(symbol="NOPE-USDT"),
    ],
)
def test_malformed_intents_are_rejected_without_raising(intent) -> None:
    foto = snapshot((futures_instrument(), spot_instrument()), spot_positions=(spot_position(),))
    decision = decide(foto, intent).decision
    assert decision.result == "rechazada" and decision.reason.startswith("intencion_invalida")


def test_a_stop_from_a_float_is_kept_exact_and_used_on_the_tick() -> None:
    source = Decimal.from_float(59100.1)
    decision = decide(snapshot((futures_instrument(),)), entry(stop=str(source))).decision
    # 59100,0999… on the tick of 0,1, down for a long: the conservative side
    assert decision.stop_source_exact == source and decision.stop == D("59100")


def _loss_snapshot(e_prudent: str):  # type: ignore[no-untyped-def]
    return snapshot((futures_instrument(),), cash=e_prudent)


@pytest.mark.parametrize(("cash", "limited"), [("9800", True), ("9800.000000000000000001", False)])
def test_the_daily_limit_starts_without_any_intent(cash, limited) -> None:
    reservation = Reservation(
        reservation_id="r",
        kind="entrada",
        family="tendencia",
        strategy_version="v",
        symbol="XBTUSDTM",
        direction=1,
        exposure=D("0.001"),
        planned_risk=D("1"),
        cash_reserved=D("0"),
        expires_at=AT + timedelta(seconds=30),
    )
    foto = snapshot((futures_instrument(),), cash=cash, reservations=(reservation,))
    evaluation = evaluar(foto, running(), (), P, LIMITS)
    assert ("limite_diario" in evaluation.account_blocks) is limited
    kinds = {e.kind for e in evaluation.effects}
    assert ("cancelar_reservas" in kinds) is limited
    assert (evaluation.state.strategy_mode == "sombra") is limited


def test_halt_dd_also_with_e0_pending_and_it_survives_restarts() -> None:
    # at noon, out of the window of E0: only cash, so the old quotes do not matter
    noon = MIDNIGHT + timedelta(hours=12)
    # its stops are watched: with an old watermark no limit begins (G18)
    health = healthy(stops_watermark_at=noon)
    foto = _loss_snapshot("8900").model_copy(update={"at": noon, "health": health})
    evaluation = evaluar(foto, running(e0_exact=None, e0_at=None), (), P, LIMITS)
    assert evaluation.state.e0_exact is None
    assert evaluation.measures.drawdown == D("0.11")
    assert "halt_dd" in evaluation.account_blocks
    assert {"cancelar_reservas", "peticion_propietario"} <= {e.kind for e in evaluation.effects}
    recovered = snapshot((futures_instrument(),)).model_copy(
        update={"at": noon + timedelta(seconds=1), "health": healthy(run_id="run-9")}
    )
    again = evaluar(recovered, evaluation.state, (), P, LIMITS)
    assert "halt_dd" in again.account_blocks and again.state.pending_owner_request == "halt_dd"


def test_resuming_after_dd_needs_dd_below_ten_and_a_peak_reset_is_not_undone() -> None:
    halted = running(halt_dd_since=AT, pending_owner_request="halt_dd")
    still = evaluar(
        _loss_snapshot("8900"),
        halted,
        (OwnerAction(kind="reanudar_tras_dd", audit_id="1"),),
        P,
        LIMITS,
    )
    assert still.actions[0].reason == "dd_aun_activo"
    batch = (
        OwnerAction(kind="reiniciar_pico", audit_id="1"),
        OwnerAction(kind="reanudar_tras_dd", audit_id="2"),
    )
    resumed = evaluar(_loss_snapshot("8900"), halted, batch, P, LIMITS)
    assert [a.applied for a in resumed.actions] == [True, True]
    assert resumed.state.peak_exact == D("8900") == resumed.state.peak_floor_exact
    assert "halt_dd" not in resumed.account_blocks
    later = evaluar(_loss_snapshot("8900"), resumed.state, (), P, LIMITS)
    assert later.state.peak_exact == D("8900") and later.measures.drawdown == 0


def test_a_lost_state_has_no_drawdown_until_restored() -> None:
    lost = evaluar(_loss_snapshot("8900"), "estado_perdido", (), P, LIMITS)
    assert lost.measures.drawdown is None and "estado_no_fiable" in lost.account_blocks
    again = evaluar(_loss_snapshot("8900"), lost.state, (), P, LIMITS)
    assert again.measures.drawdown is None
    for peak, halted in (("9000", False), ("10000", True)):
        restored = running(peak_exact=D(peak), peak_floor_exact=D(peak))
        action = OwnerAction(kind="restablecer_estado", audit_id="1", restored=restored)
        evaluation = evaluar(_loss_snapshot("8900"), lost.state, (action,), P, LIMITS)
        assert evaluation.actions[0].applied
        assert ("halt_dd" in evaluation.account_blocks) is halted


def test_a_new_account_needs_the_proof_of_f5() -> None:
    foto = snapshot((futures_instrument(),)).model_copy(
        update={"health": healthy(account_new=True)}
    )
    new = evaluar(foto, "cuenta_nueva", (), P, LIMITS)
    assert not new.state.unreliable and new.state.e0_exact == D("10000")
    unproved = evaluar(snapshot((futures_instrument(),)), "cuenta_nueva", (), P, LIMITS)
    assert unproved.state.unreliable


@pytest.mark.parametrize(
    ("delay", "degraded", "pending"),
    [
        (timedelta(seconds=30), False, False),
        (timedelta(minutes=5), True, False),
        (timedelta(minutes=20), False, True),
    ],
)
def test_the_cutoff_and_e0(delay, degraded, pending) -> None:
    yesterday = running(cutoff_at=MIDNIGHT - timedelta(days=1), e0_at=AT - timedelta(days=1))
    foto = snapshot((futures_instrument(),)).model_copy(update={"at": MIDNIGHT + delay})
    foto = foto.model_copy(
        update={
            "health": healthy(
                watchdog_heartbeat_at=MIDNIGHT + delay - timedelta(seconds=1),
                stops_watermark_at=MIDNIGHT + delay - timedelta(seconds=1),
            )
        }
    )
    evaluation = evaluar(foto, yesterday, (), P, LIMITS)
    assert evaluation.state.cutoff_at == MIDNIGHT
    assert (evaluation.state.e0_exact is None) is pending
    assert evaluation.state.e0_degraded is degraded


def test_effects_are_not_repeated_and_decidir_equals_evaluar_then_decide() -> None:
    foto = _loss_snapshot("9800")
    first = evaluar(foto, running(), (), P, LIMITS)
    again = evaluar(foto, first.state, (), P, LIMITS)
    assert {e.identity for e in again.effects} <= {
        e.identity for e in first.effects if e.kind == "caducar_reserva"
    }
    combined = decidir(foto, running(), (), entry(), P, LIMITS)
    assert to_record(combined.evaluation) == to_record(first)


def test_an_invalid_snapshot_blocks_and_keeps_the_persistent_blocks() -> None:
    evaluation = evaluar(
        InvalidSnapshot(at=AT, reason="x", run_id="run-1", evaluation_id="ev-1"),
        running(halt_dd_since=AT),
        (),
        P,
        LIMITS,
    )
    assert {"foto_invalida", "halt_dd"} <= set(evaluation.account_blocks)


def test_the_state_serializes_exactly_and_reads_back() -> None:
    state = running(
        e0_exact=D("10000.0000000000000000011"), peak_exact=D("10000.0000000000000000011")
    )
    record = to_record(state.model_dump())
    text = canonicalize(record).decode()
    assert "10000.0000000000000000011" in text
    back = RiskState.model_validate_json(json.dumps(state.model_dump(mode="json")))
    assert back == state


# -- the precisions of the code round (§6.10.12) --------------------------------------------------
def test_an_invalid_snapshot_still_applies_the_cutoff_and_rejects_the_actions() -> None:
    limited = running(daily_limit_until=MIDNIGHT + timedelta(days=1), general_stop_since=AT)
    resume = OwnerAction(kind="reanudar_parada", audit_id="1")
    evaluation = evaluar(
        InvalidSnapshot(
            at=MIDNIGHT + timedelta(days=1, seconds=5),
            reason="x",
            run_id="run-1",
            evaluation_id="ev-2",
        ),
        limited,
        (resume,),
        P,
        LIMITS,
    )
    assert evaluation.state.daily_limit_until is None and evaluation.state.e0_exact is None
    assert set(evaluation.account_blocks) == {"foto_invalida", "parada_general"}
    assert [(a.applied, a.reason) for a in evaluation.actions] == [(False, "foto_invalida")]
    close = {
        "intent_id": "c",
        "kind": "cierre",
        "origin": "propietario",
        "created_at": AT,
        "position_id": "p-spot",
        "quantity": D("1"),
    }
    invalid = InvalidSnapshot(at=AT, reason="x", run_id="run-1", evaluation_id="ev-1")
    assert decide(invalid, close).decision.reason == "no_evaluable: foto_invalida"
    assert decide(invalid, entry()).decision.reason == "foto_invalida"


def test_a_state_restored_from_an_earlier_day_meets_its_cutoff() -> None:
    lost = evaluar(_loss_snapshot("9900"), "estado_perdido", (), P, LIMITS)
    earlier = running(
        cutoff_at=MIDNIGHT - timedelta(days=1),
        e0_at=AT - timedelta(days=1),
        daily_limit_until=MIDNIGHT,
    )
    action = OwnerAction(kind="restablecer_estado", audit_id="1", restored=earlier)
    evaluation = evaluar(_loss_snapshot("9900"), lost.state, (action,), P, LIMITS)
    assert evaluation.actions[0].applied
    assert evaluation.state.cutoff_at == MIDNIGHT and evaluation.state.daily_limit_until is None
    assert evaluation.state.e0_exact == D("9900") and evaluation.state.e0_at == AT


def test_a_rebuilt_state_cannot_drop_a_general_stop_and_a_lost_peak_is_not_reset() -> None:
    lost = evaluar(_loss_snapshot("9900"), "estado_perdido", (), P, LIMITS).state
    stopped = lost.model_copy(update={"general_stop_since": AT})
    actions = (
        OwnerAction(kind="reiniciar_pico", audit_id="1"),
        OwnerAction(kind="restablecer_estado", audit_id="2", restored=running()),
    )
    evaluation = evaluar(_loss_snapshot("9900"), stopped, actions, P, LIMITS)
    assert [(a.applied, a.reason) for a in evaluation.actions] == [
        (False, "estado_no_fiable"),
        (False, "estado_reconstruido_no_valido: faltan bloqueos persistentes"),
    ]
    assert evaluation.state.unreliable and evaluation.state.general_stop_since == AT


def test_the_daily_limit_cancels_with_the_instant_it_began_and_a_book_without_depth() -> None:
    foto = snapshot((futures_instrument(instrument_book=Book(valid=False)),), cash="9800")
    evaluation = evaluar(foto, running(), (), P, LIMITS)
    identities = {e.identity for e in evaluation.effects if e.kind == "cancelar_reservas"}
    assert identities == {f"cancelar_reservas:limite_diario:{AT.isoformat()}"}
    assert "profundidad_insuficiente" in evaluation.blocks_for("XBTUSDTM")


def test_a_new_daily_limit_right_after_the_cutoff_begins_with_its_effects() -> None:
    """Yesterday's 2 % is lifted by the cutoff, and the prudent valuation of an old price puts
    the new day over its 2 % in the same evaluation: the new limit cancels and alerts again
    (the state test found it)."""
    yesterday = running(
        cutoff_at=MIDNIGHT - timedelta(days=1),
        e0_at=AT - timedelta(days=1),
        daily_limit_until=MIDNIGHT,
        active_blocks=("limite_diario",),
        strategy_mode="sombra",
    )
    foto = snapshot(
        (spot_instrument(age=700),),
        cash="1000",
        spot_positions=(spot_position(q="1", cost="3000"),),
    )
    evaluation = evaluar(foto, yesterday, (), P, LIMITS)
    assert evaluation.state.e0_at == AT
    assert evaluation.state.daily_limit_until == MIDNIGHT + timedelta(days=1)
    identities = {e.identity for e in evaluation.effects}
    version = evaluation.state.version
    assert f"cancelar_reservas:limite_diario:{AT.isoformat()}" in identities
    prefix = f"alerta:limite_diario:aparece:{version}#ev-1"
    assert any(identity.startswith(prefix) for identity in identities)
