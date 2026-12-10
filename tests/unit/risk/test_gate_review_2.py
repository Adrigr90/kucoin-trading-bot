"""The second review of the code of F4-E3: the residuals of F4E3-16 and F4E3-20, and F4E3-25
and F4E3-26 (02 §6.10.12). F4E3-22 is in tests/unit/test_mutantes_riesgo.py."""

from __future__ import annotations

from datetime import timedelta

from kbot.core.jcs import canonicalize
from kbot.risk.quantize import to_record
from kbot.risk.snapshot import Account, Reservation
from kbot.risk.states import OwnerAction, evaluar
from tests.unit.risk.support import (
    AT,
    LIMITS,
    D,
    futures_instrument,
    healthy,
    snapshot,
    spot_instrument,
)
from tests.unit.risk.test_gate_and_states import P, decide, entry, running


def test_a_malformed_intent_keeps_the_amounts_before() -> None:
    intent = {k: v for k, v in entry().items() if k != "stop"}
    result = decide(snapshot((futures_instrument(),)), intent)
    decision = result.decision
    assert decision.reason.startswith("intencion_invalida")
    assert (decision.r_total_before, decision.cap_b1_before, decision.cap_b2_before) == (
        D("0"),
        D("200"),
        D("200"),
    )
    canonicalize(to_record(result))


def test_two_losses_around_a_restoration_in_one_process_and_one_instant() -> None:
    """The same process, the same snapshot and the same instant: a loss, a restoration and a
    second loss are three evaluations with their own ids, so the second loss alerts again.
    The same evaluation repeated keeps its identities."""
    applied: set[str] = set()
    modes: list[str] = []

    def photo(evaluation: str):  # type: ignore[no-untyped-def]
        return snapshot((futures_instrument(),)).model_copy(
            update={"health": healthy(evaluation_id=evaluation)}
        )

    def f5(evaluation):  # type: ignore[no-untyped-def]
        for effect in evaluation.effects:
            if effect.identity in applied:
                continue  # F5 applies each identity once
            applied.add(effect.identity)
            if effect.kind == "modo_estrategias":
                modes.append(dict(effect.data)["modo"])
        return evaluation.state

    first = evaluar(photo("ev-1"), "estado_perdido", (), P, LIMITS)
    replay = evaluar(photo("ev-1"), "estado_perdido", (), P, LIMITS)
    assert [e.identity for e in replay.effects] == [e.identity for e in first.effects]
    lost = f5(first)
    restore = OwnerAction(kind="restablecer_estado", audit_id="1", restored=running(version=4))
    f5(evaluar(photo("ev-2"), lost, (restore,), P, LIMITS))
    again = evaluar(photo("ev-3"), "estado_perdido", (), P, LIMITS)
    assert not {e.identity for e in again.effects} & applied
    f5(again)
    assert modes == ["detenidas", "normal", "detenidas"]


def test_the_same_values_with_another_scale_give_the_same_record() -> None:
    plain = snapshot((futures_instrument(),)).model_copy(
        update={"health": healthy(account_new=True)}
    )
    scaled = plain.model_copy(update={"account": Account(cash_free=D("10000.00"), deficit=D("0"))})
    one = evaluar(plain, "cuenta_nueva", (), P, LIMITS)
    two = evaluar(scaled, "cuenta_nueva", (), P, LIMITS)
    assert canonicalize(to_record(one)) == canonicalize(to_record(two))


def _eth_reservation(expires: object) -> Reservation:
    return Reservation(
        reservation_id="r-eth",
        kind="entrada",
        family="tendencia",
        strategy_version="v",
        symbol="ETH-USDT",
        direction=1,
        exposure=D("1"),
        planned_risk=D("10"),
        cash_reserved=D("3000"),
        expires_at=expires,
    )


def test_an_expired_reservation_is_out_of_the_diagnostics() -> None:
    """Before, at and after its expiry (F4E3-25)."""
    for offset, counted in ((1, True), (0, False), (-1, False)):
        reservation = _eth_reservation(AT + timedelta(microseconds=offset))
        foto = snapshot(
            (spot_instrument(), futures_instrument()), cash="7000", reservations=(reservation,)
        )
        decision = decide(foto, entry()).decision
        assert decision.result in ("aprobada", "reducida")
        bases = {base for base, _, _ in decision.exposure_by_base}
        pairs = {frozenset((c.first, c.second)) for c in decision.couplings}
        assert ("ETH" in bases) is counted
        assert (frozenset(("ETH-USDT", "XBTUSDTM")) in pairs) is counted


def test_the_proposal_is_valued_at_the_valuation_price() -> None:
    """X·P_val (§6.9.13, F4E3-26): the mark of Futures for both sides, the bid of Spot."""
    instrument = futures_instrument(bid="59000", ask="60000", mark="59000")
    for direction, stop in ((1, "58000"), (-1, "61000")):
        decision = decide(snapshot((instrument,)), entry(direction=direction, stop=stop)).decision
        assert decision.result in ("aprobada", "reducida")
        exposure = decision.sizing_b2.exposure
        assert decision.exposure_by_base == (("XBT", direction, exposure * D("59000")),)
    spread = spot_instrument(bid="2950", ask="2990")
    decision = decide(
        snapshot((spread,), cash="10000"), entry(symbol="ETH-USDT", stop="2900")
    ).decision
    exposure = decision.sizing_b2.exposure
    assert decision.exposure_by_base == (("ETH", 1, exposure * D("2950")),)
    # a live reservation on an old quote (antiguo): the prudent bid, 2950·(1 - 0,01) on the tick
    old = spot_instrument(bid="2950", ask="2990", age=120.0)
    reservation = _eth_reservation(AT + timedelta(seconds=30))
    foto = snapshot((old, futures_instrument()), cash="7000", reservations=(reservation,))
    decision = decide(foto, entry()).decision
    assert decision.result in ("aprobada", "reducida")
    assert ("ETH", 1, D("2920.5")) in decision.exposure_by_base
