"""Valuation (F4E2-08), open and total risk, quality propagation (F4E2-01) and references."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from kbot.core.decimal import accounting
from kbot.risk.exposure import total_risk
from kbot.risk.measures import couplings, exposure_by_base
from kbot.risk.quantize import Trace
from kbot.risk.references import measures, next_peak
from kbot.risk.sizing import size_entry
from kbot.risk.snapshot import Dust, HourlyClose, Reservation
from kbot.risk.valuation import value_account
from tests.unit.risk.support import (
    AT,
    LIMITS,
    D,
    book,
    futures_instrument,
    futures_position,
    params,
    snapshot,
    spot_instrument,
    spot_position,
)


def _value(snap, p=None):
    p = p or params()
    trace = Trace()
    return value_account(snap, p, LIMITS, trace), p, trace


def test_a_negative_prudent_equity_is_determinable() -> None:
    p = params(g_cont=D("0.02"))
    instrument = futures_instrument(mark="198", bid="198", ask="198.1", age=1000, tick="0.01")
    short = futures_position(contracts=1000, entry="100", margin="100", stop="250", direction=-1)
    valuation, _, _ = _value(snapshot((instrument,), cash="0", futures_positions=(short,)), p)
    assert valuation.e_market == D("2")
    assert valuation.e_prudent == D("-1.96")
    assert valuation.state == "determinable"
    measured = measures(D("10000"), D("10000"), valuation.e_prudent, Trace())
    assert measured.loss == D("10001.96")


def test_only_a_proved_inconsistency_is_invalid_and_a_late_short_is_not_determinable() -> None:
    instrument = futures_instrument()
    position = futures_position()
    broken, _, _ = _value(
        snapshot((instrument,), futures_positions=(position,), ledger_consistent=False)
    )
    assert broken.state == "invalida"
    late = futures_instrument(age=7200)
    short = futures_position(direction=-1, stop="61000")
    undetermined, _, _ = _value(snapshot((late,), futures_positions=(short,)))
    assert undetermined.state == "no_determinable"


def _entry_in_b(a_book):
    a = spot_instrument(symbol="ETH-USDT", instrument_book=a_book)
    b = futures_instrument()
    snap = snapshot((a, b), spot_positions=(spot_position(q="3", cost="9000"),), cash="1000")
    valuation, p, trace = _value(snap)
    risk = total_risk(snap, valuation, p, trace)
    sizing = size_entry(
        snap,
        valuation,
        symbol="XBTUSDTM",
        direction=1,
        stop=D("59100"),
        family="tendencia",
        strategy_version="v",
        params=p,
        limits=LIMITS,
        trace=trace,
    )
    return risk, sizing


def test_a_lower_bound_in_one_instrument_blocks_entries_in_another_and_recovers() -> None:
    risk, sizing = _entry_in_b(book("2999.9", "3000", size="1"))
    assert risk.quality == "cota_inferior"
    assert any("profundidad_insuficiente" in flag for flag in risk.flags)
    assert sizing.quantity is None and sizing.reason == "estimacion_incompleta"
    risk, sizing = _entry_in_b(book("2999.9", "3000", size="5"))
    assert risk.quality == "completa"
    assert sizing.reason == "aprobable"


def test_a_crossed_stop_keeps_risk_and_tau_beyond_the_table_is_a_lower_bound() -> None:
    instrument = spot_instrument(bid="2900", ask="2900.1")
    recent = spot_position(stop="2940", stop_triggered_at=AT - timedelta(seconds=30))
    old = spot_position(
        stop="2940", stop_triggered_at=AT - timedelta(hours=2), opened_at=AT - timedelta(hours=3)
    )
    for position, inside in ((recent, True), (old, False)):
        snap = snapshot((instrument,), spot_positions=(position,))
        valuation, p, trace = _value(snap)
        risk = total_risk(snap, valuation, p, trace)
        open_risk = risk.positions[0]
        assert open_risk.crossed and open_risk.value is not None and open_risk.value > 0
        assert (open_risk.quality == "completa") is inside
        assert ("tau_fuera_de_tabla" in open_risk.flags) is (not inside)


def test_a_spot_holding_without_price_has_no_future_risk_and_no_value() -> None:
    instrument = spot_instrument(age=7200)
    snap = snapshot((instrument,), spot_positions=(spot_position(),))
    valuation, p, trace = _value(snap)
    risk = total_risk(snap, valuation, p, trace)
    assert valuation.positions[0].price.value == 0
    assert valuation.e_prudent == D("10000")  # the holding counts 0: its value is already a loss
    assert risk.positions[0].value == 0


def test_reservations_and_dust_in_the_total() -> None:
    instrument = spot_instrument()
    alive = Reservation(
        reservation_id="r1",
        kind="entrada",
        family="tendencia",
        strategy_version="v",
        symbol="ETH-USDT",
        direction=1,
        exposure=D("1"),
        planned_risk=D("7"),
        cash_reserved=D("3000"),
        expires_at=AT + timedelta(seconds=30),
    )
    expired = alive.model_copy(update={"reservation_id": "r2", "expires_at": AT})
    closing = alive.model_copy(
        update={"reservation_id": "r3", "kind": "cierre", "planned_risk": D("0")}
    )
    dust = Dust(asset="ETH", symbol="ETH-USDT", q_dust=D("0.00001"), dust_cost=D("0.03"))
    snap = snapshot(
        (instrument,), cash="1000", reservations=(alive, expired, closing), dust=(dust,)
    )
    valuation, p, trace = _value(snap)
    risk = total_risk(snap, valuation, p, trace)
    assert risk.reservations == D("7")
    assert risk.dust == D("0.029999")
    assert risk.total == D("7.029999")


def test_the_measures_change_nothing() -> None:
    closes = tuple(
        HourlyClose(hour=AT.replace(microsecond=0) - timedelta(hours=h), close=D(3000 + (h % 7)))
        for h in range(800)
    )
    plain = spot_instrument()
    rich = plain.model_copy(update={"hourly_closes": closes})
    results = []
    for instrument in (plain, rich):
        snap = snapshot(
            (instrument, futures_instrument()),
            spot_positions=(spot_position(),),
            futures_positions=(futures_position(),),
        )
        valuation, p, trace = _value(snap)
        risk = total_risk(snap, valuation, p, trace)
        results.append((valuation, risk.total_exact))
        couplings(snap)
        exposure_by_base(snap, valuation, params())
    assert results[0] == results[1]


def test_the_peak_ignores_stale_prices_and_the_references_at_their_borders() -> None:
    stale, _, _ = _value(
        snapshot((spot_instrument(age=120),), spot_positions=(spot_position(cost="1"),))
    )
    assert stale.e_market is not None and stale.e_market > 10000
    assert next_peak(None, stale, LIMITS) == D("10000")
    fresh, _, _ = _value(snapshot((spot_instrument(),), spot_positions=(spot_position(cost="1"),)))
    assert next_peak(None, fresh, LIMITS) == fresh.e_market
    tiny = D("1E-18")
    # the 10 % drawdown at ±1e-18 of its border
    at_border = measures(D("10000"), D("10000"), D("9000"), Trace())
    above = measures(D("10000"), D("10000"), D("9000") - tiny, Trace())
    below = measures(D("10000"), D("10000"), D("9000") + tiny, Trace())
    assert at_border.drawdown == D("0.1")
    assert above.drawdown > D("0.1") >= below.drawdown


def _no_double_count(
    position_q: str, price_before: str, price_after: str, *, mutant: bool
) -> tuple[Decimal, Decimal]:
    """Δ(PnL - R_total) for a spot position whose price moves without crossing the stop:
    the exact change and the change of the operating (rounded) values."""
    p = params(s_min=D("0.0015"), kappa=D("1"))
    exact_values, operating_values = [], []
    for price in (price_before, price_after):
        instrument = spot_instrument(
            bid=price, ask=price, atr=0.25, instrument_book=book(price, price)
        )
        snap = snapshot(
            (instrument,), cash="0", spot_positions=(spot_position(q=position_q, stop="100"),)
        )
        valuation, _, trace = _value(snap, p)
        risk = total_risk(snap, valuation, p, trace)
        with accounting():
            e = valuation.e_prudent_exact
            if mutant:
                e = e - risk.positions[0].value_exact  # subtracts the open risk twice
            exact_values.append(e - risk.total_exact)
            operating_values.append(valuation.e_prudent - risk.total)
    with accounting():
        return (
            exact_values[1] - exact_values[0],
            operating_values[1] - operating_values[0],
        )


def test_no_double_count_exact_and_a_mutant_fails() -> None:
    q = "0.123456789012345678"
    for after in ("101.000000000000000001", "105"):
        exact_change, operating_change = _no_double_count(q, "101", after, mutant=False)
        assert exact_change == 0
        assert abs(operating_change) <= D("2E-18")  # one rounding of equity and one of risk
    mutant_change, _ = _no_double_count(q, "101", "105", mutant=True)
    assert mutant_change != 0
