"""Reference cases of the risk library: RC9 to RC13 (§15) and RC17 to RC22 (§6.9.14)."""

from __future__ import annotations

import pytest

from kbot.core.decimal import accounting, to_canonical
from kbot.risk import liquidation
from kbot.risk.exposure import capacities, total_risk
from kbot.risk.quantize import Trace, up18
from kbot.risk.sizing import size_entry
from kbot.risk.snapshot import Book, RiskTier, RiskTierTable
from kbot.risk.valuation import futures_value, valuation_price, value_account
from tests.unit.risk.support import (
    AT,
    LIMITS,
    D,
    book,
    funding,
    futures_instrument,
    futures_position,
    params,
    snapshot,
    spot_instrument,
)

TABLE = RiskTierTable(
    table_id="t",
    tiers=(
        RiskTier(
            level=1, min_risk_limit=D("0"), max_risk_limit=D("1000000"), maintain_margin=D("0.004")
        ),
    ),
)


def _size(snap, symbol, direction, stop, p=None):
    p = p or params()
    trace = Trace()
    valuation = value_account(snap, p, LIMITS, trace)
    return size_entry(
        snap,
        valuation,
        symbol=symbol,
        direction=direction,
        stop=D(stop),
        family="tendencia",
        strategy_version="v",
        params=p,
        limits=LIMITS,
        trace=trace,
    )


def test_rc17_spot_long() -> None:
    result = _size(snapshot((spot_instrument(),)), "ETH-USDT", 1, "2940")
    assert result.reason == "aprobable"
    assert result.s_e == D("0.000245")
    assert result.s_x_est == D("0.0005")
    assert result.quantity == D("0.7337")
    assert result.r_plan == D("49.9979865")
    assert result.r_max == D("50")


def test_rc18_futures_long() -> None:
    result = _size(snapshot((futures_instrument(),)), "XBTUSDTM", 1, "59100")
    assert result.reason == "aprobable", result
    assert result.s_e == D("0.00024625")
    assert result.s_x_est == D("0.0005")
    assert result.n_f == 3 and result.rho_proy == D("0.0001")
    assert result.quantity == D("48")
    assert result.r_plan == D("49.62168")
    check = result.liquidation
    assert check is not None and check.holds is True
    assert check.r_model == D("0.0052")
    assert check.stress_liquidation == D("18.1")
    assert check.barrier == D("20.0")
    assert check.worst_exit == D("58893.1")


def test_rc19_futures_short() -> None:
    instrument = futures_instrument(bid="60000", ask="60000.1", atr=31.71875)
    result = _size(snapshot((instrument,)), "XBTUSDTM", -1, "60900")
    assert result.reason == "aprobable", result
    assert result.s_e == D("0.00025375")
    assert result.rho_proy == D("0.0001")  # q95 without sign, although rho_sig pays the short
    assert result.quantity == D("48")
    assert result.r_plan == D("49.75128")
    check = result.liquidation
    assert check is not None and check.holds is True
    assert check.stress_liquidation == D("119361.0")
    assert check.barrier == D("107424.9")
    assert check.worst_exit == D("61113.2")


def _check(direction, notional, quantity, margin, funding_cost, stop, taker, stress, m_safe, tick):
    b_d, g, s_x = stress
    return liquidation.check(
        direction=direction,
        entry_notional=D(notional),
        quantity=D(quantity),
        margin=D(margin),
        projected_funding=D(funding_cost),
        stop=D(stop),
        tier_value=D(notional),
        tiers=TABLE,
        taker_fee_rate=D(taker),
        b_d=D(b_d),
        g=D(g),
        s_x_est=D(s_x),
        m_safe=D(m_safe),
        tick=D(tick),
        trace=Trace(),
    )


@pytest.mark.parametrize(
    ("s_x", "holds", "worst"), [("0.01", True, "187.2"), ("0.07", False, "198")]
)
def test_rc20_fails_only_by_stress_slippage(s_x: str, holds: bool, worst: str) -> None:
    # taker 0,0003 gives LFR^mod 0,0006 and r = 0,0046, the rate of the example
    check = _check(
        -1, "50", "0.5", "50", "0.45", "180", "0.0003", ("0.01", "0.02", s_x), "0.01", "0.01"
    )
    assert check.stress_liquidation == D("198.18")
    assert check.barrier == D("196.19")
    assert check.worst_exit == D(worst)
    assert check.holds is holds


def test_rc21_quantization() -> None:
    with accounting():
        q, pe, ps, cost = D("0.12345678"), D("123.45678901"), D("120.12345678"), D("0.0008")
        exact = q * ((pe - ps) + (pe + ps) * cost)
    assert str(exact) == "0.43557977003949296496"
    trace = Trace()
    assert up18(exact, reason="r_plan", trace=trace) == D("0.435579770039492965")
    assert to_canonical(D("0.435579770039492965")) == "0.435579770039492965"
    assert trace.to_json()[0]["exact"] == "0.43557977003949296496"


@pytest.mark.parametrize(
    ("direction", "stop", "worst", "official", "model"),
    [
        (1, "29723.6", "29574.9", ("29535.9", "29565.5"), ("29553.7", "29583.3")),
        (-1, "30268.7", "30420.1", ("30459.8", "30429.3"), ("30441.7", "30411.2")),
    ],
)
def test_rc22_the_liquidation_model_decides(direction, stop, worst, official, model) -> None:
    stress = ("0.001", "0.002", "0.002")
    with_example = _check(
        direction, "30000", "1", "600", "0", stop, "0.0003", stress, "0.001", "0.1"
    )
    with_model = _check(direction, "30000", "1", "600", "0", stop, "0.0006", stress, "0.001", "0.1")
    assert with_example.worst_exit == with_model.worst_exit == D(worst)
    assert (with_example.stress_liquidation, with_example.barrier) == tuple(map(D, official))
    assert (with_model.stress_liquidation, with_model.barrier) == tuple(map(D, model))
    assert with_example.holds is True
    assert with_model.holds is False


def test_f4e1_04_example_meets_the_condition() -> None:
    check = _check(
        -1, "10", "0.1", "10", "0.0105", "105", "0.0006", ("0.01", "0.01", "0.01"), "0.01", "0.01"
    )
    assert check.stress_liquidation == D("198.86")
    assert check.barrier == D("196.87")
    assert check.worst_exit == D("108.15")
    assert check.holds is True  # the order of events is F5's


def test_rc13_official_long() -> None:
    price = liquidation.official_price(
        1, D("30000"), D("600"), D("1"), D("0.004"), D("0.0006"), D("0.1"), Trace()
    )
    assert price == D("29535.9")


@pytest.mark.parametrize(("g", "value"), [("0.25", "135"), ("0.6", "-68")])
def test_rc12_contingency_valuation(g: str, value: str) -> None:
    instrument = futures_instrument(mark="58000", age=1000)  # between τ_max and τ_indet
    point = valuation_price(instrument, 1, AT, params(g_cont=D(g)), Trace())
    assert point.regime == "contingencia"
    position = futures_position(contracts=10, entry="60000", margin="300")
    with accounting():
        assert futures_value(position, D("0.001"), point.value) == D(value)


def test_rc11_capacities() -> None:
    e0 = D("10000")
    for pnl, r_total, b1, b2 in (
        ("0", "200", "0", "0"),
        ("0", "170", "30", "30"),
        ("-30", "170", "0", "0"),
    ):
        result = capacities(e0, e0 + D(pnl), D(r_total), "completa", LIMITS, Trace())
        assert (result.b1, result.b2) == (D(b1), D(b2))


def _rc10_snapshot(contracts: int, cash: str, margin: str):
    zero = funding(next_rate="0", rate="0")
    instrument = futures_instrument(
        mark="61000",
        atr=None,
        instrument_book=Book(valid=False),
        instrument_funding=zero,
        bid="61000",
        ask="61000.1",
        age=1000,
    )
    position = futures_position(contracts=contracts, entry="60000", margin=margin, stop="59000")
    return snapshot((instrument,), cash=cash, futures_positions=(position,))


def test_rc10_partial_close_identity() -> None:
    # s_x^est = s_min = 0,0002 (no book, stale spread, no ATR); F^proy = 0 (zero rates)
    p = params(
        s_min=D("0.0002"), tau_fresh_seconds=2000, tau_max_seconds=3000, tau_indet_seconds=4000
    )
    before = _rc10_snapshot(10, "1000", "600")
    after = _rc10_snapshot(6, str(D("1000") + D("240") + D("3.96") - D("0.146376")), "360")
    states = []
    for snap in (before, after):
        trace = Trace()
        valuation = value_account(snap, p, LIMITS, trace)
        risk = total_risk(snap, valuation, p, trace)
        states.append((valuation.e_prudent, risk.positions[0].value, risk.total_exact))
    (e_before, r_before, total_before), (e_after, r_after, total_after) = states
    assert r_before == D("20.472")
    assert r_after == D("12.2832")
    assert e_after - e_before == D("-0.186376")  # ΔPnL_día
    delta_b2 = (e_after - e_before) - (total_after - total_before)
    assert delta_b2 == D("8.002424")


@pytest.mark.parametrize(
    ("cash_before", "b_margin", "cash_after", "deficit_after"),
    [("9700", None, "9680", "0"), ("10", "9690", "0", "10"), ("0", "9700", "0", "20")],
)
def test_rc9_equity_is_9680_before_and_after(
    cash_before, b_margin, cash_after, deficit_after
) -> None:
    # A: margin 300 and U = 0,16·(58.000 - 60.000) = -320, closed at the mark
    p = params()
    instrument_a = futures_instrument(mark="58000")
    a = futures_position(contracts=160, entry="60000", margin="300", stop="50000", position_id="A")
    instruments = [instrument_a]
    positions = [a]
    if b_margin is not None:
        b = futures_position(
            contracts=1,
            entry="61000",
            margin=b_margin,
            stop="50000",
            position_id="B",
            symbol="ETHUSDTM",
        )
        instruments.append(
            futures_instrument(symbol="ETHUSDTM", bid="61000", ask="61000.1", mark="61000")
        )
        positions.append(b)
    snap_before = snapshot(tuple(instruments), cash=cash_before, futures_positions=tuple(positions))
    before = value_account(snap_before, p, LIMITS, Trace())
    remaining = tuple(x for x in positions if x.position_id != "A")
    snap_after = snapshot(
        tuple(instruments), cash=cash_after, deficit=deficit_after, futures_positions=remaining
    )
    after = value_account(snap_after, p, LIMITS, Trace())
    assert before.e_market == D("9680")
    assert after.e_market == D("9680")


def test_rc17_book_without_depth_limits_nothing_here() -> None:
    # the book of RC17 has 5 units, more than the 0,7337 chosen
    assert sum(level.size for level in book("2999.9", "3000").asks) == D("5")
