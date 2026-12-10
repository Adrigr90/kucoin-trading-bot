"""The third review of the code of F4-E3: the residual of F4E3-26, the part of the exposure by
base whose P_val is not known is named, with its reason, and never hidden (02 §6.10.12). The
residual of F4E3-22 is in tests/unit/test_mutantes_riesgo.py."""

from __future__ import annotations

from datetime import timedelta

from kbot.core.jcs import canonicalize
from kbot.risk.measures import exposure_unknown
from kbot.risk.quantize import Trace, to_record
from kbot.risk.snapshot import Instrument, Quote, Reservation
from kbot.risk.valuation import value_account
from tests.unit.risk.support import (
    AT,
    LIMITS,
    D,
    futures_instrument,
    futures_position,
    params,
    snapshot,
    spot_instrument,
)
from tests.unit.risk.test_gate_and_states import decide, entry


def _eth(mark: Quote | None) -> Instrument:
    instrument = futures_instrument(
        symbol="ETHUSDTM", bid="2999.9", ask="3000", base_asset="ETH", atr=1.53125
    )
    return instrument.model_copy(
        update={"quotes": instrument.quotes.model_copy(update={"mark": mark})}
    )


def _short_eth(expires: object) -> Reservation:
    return Reservation(
        reservation_id="r-eth",
        kind="entrada",
        family="tendencia",
        strategy_version="v",
        symbol="ETHUSDTM",
        direction=-1,
        exposure=D("1"),
        planned_risk=D("10"),
        cash_reserved=D("3000"),  # 7000 free + 3000 reserved: no drawdown
        expires_at=expires,
    )


LIVE = AT + timedelta(seconds=30)


def _decide(mark: Quote | None, expires: object = LIVE):
    foto = snapshot(
        (futures_instrument(), _eth(mark)), cash="7000", reservations=(_short_eth(expires),)
    )
    return decide(foto, entry()).decision


def test_a_live_short_reservation_without_a_mark_is_named() -> None:
    """The reviewer's case: a live short ETH reservation without a mark keeps its risk of 10,
    and the approval of an XBT entry no longer shows only XBT."""
    decision = _decide(None)
    assert decision.result in ("aprobada", "reducida")
    assert {base for base, _, _ in decision.exposure_by_base} == {"XBT"}
    assert decision.exposure_unknown == (("ETH", -1, "r-eth", "sin_precio"),)
    canonicalize(to_record(decision))


def test_a_mark_older_than_tau_indet_is_named_and_one_within_it_is_not() -> None:
    old = Quote(price=D("3000"), observed_at=AT - timedelta(seconds=3601))
    decision = _decide(old)
    assert decision.exposure_unknown == (("ETH", -1, "r-eth", "precio_indeterminado"),)
    assert "ETH" not in {base for base, _, _ in decision.exposure_by_base}
    # at τ_indet the price is still determinable (contingencia): the prudent mark, no unknown part
    border = Quote(price=D("3000"), observed_at=AT - timedelta(seconds=3600))
    decision = _decide(border)
    assert decision.exposure_unknown == ()
    assert ("ETH", -1) in {(base, side) for base, side, _ in decision.exposure_by_base}


def test_the_part_comes_back_when_the_price_does() -> None:
    fresh = Quote(price=D("3000"), observed_at=AT - timedelta(seconds=1))
    decision = _decide(fresh)
    assert decision.exposure_unknown == ()
    assert ("ETH", -1, D("3000")) in decision.exposure_by_base


def test_an_expired_reservation_is_neither_counted_nor_named() -> None:
    """Before, at and after its expiry, as F4E3-25."""
    for offset, live in ((1, True), (0, False), (-1, False)):
        decision = _decide(None, AT + timedelta(microseconds=offset))
        named = decision.exposure_unknown == (("ETH", -1, "r-eth", "sin_precio"),)
        assert named is live
        assert decision.exposure_unknown in ((), (("ETH", -1, "r-eth", "sin_precio"),))


def test_a_long_without_price_counts_at_zero_and_is_named() -> None:
    """§5.2 values a long or a Spot holding without price at 0: the sum shows 0, and the part
    is named so that 0 is not read as no exposure."""
    eth = spot_instrument()
    eth = eth.model_copy(update={"quotes": eth.quotes.model_copy(update={"bid": None})})
    reservation = Reservation(
        reservation_id="r-spot",
        kind="entrada",
        family="tendencia",
        strategy_version="v",
        symbol="ETH-USDT",
        direction=1,
        exposure=D("1"),
        planned_risk=D("10"),
        cash_reserved=D("3000"),
        expires_at=LIVE,
    )
    foto = snapshot((futures_instrument(), eth), cash="7000", reservations=(reservation,))
    decision = decide(foto, entry()).decision
    assert ("ETH", 1, D("0")) in decision.exposure_by_base
    assert decision.exposure_unknown == (("ETH", 1, "r-spot", "sin_precio"),)


def test_an_open_short_without_a_determinable_mark_is_named() -> None:
    """The zone around: positions follow the same rule as reservations."""
    instrument = futures_instrument(mark="60000", age=4000)
    foto = snapshot(
        (instrument,),
        futures_positions=(futures_position(direction=-1, stop="61000"),),
    )
    p = params()
    valuation = value_account(foto, p, LIMITS, Trace())
    assert exposure_unknown(foto, valuation, p) == (("XBT", -1, "p-fut", "precio_indeterminado"),)


def test_the_unknown_part_changes_no_result() -> None:
    """Informative, like D34: the same decision with the ETH mark fresh or missing."""
    fresh = Quote(price=D("3000"), observed_at=AT - timedelta(seconds=1))
    with_price, without = _decide(fresh), _decide(None)
    assert (with_price.result, with_price.reason) == (without.result, without.reason)
    assert with_price.sizing_b2 == without.sizing_b2
