"""The findings of the first code review of F4-E2: F4E2-15 to F4E2-25."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Context, localcontext

import pytest

from kbot.core.jcs import canonicalize
from kbot.risk import funding as funding_mod
from kbot.risk.costs import exit_side, slippage, stress_exit
from kbot.risk.exposure import total_risk
from kbot.risk.measures import exposure_by_base
from kbot.risk.quantize import Trace, exact_text, to_record, up18
from kbot.risk.references import cutoff_e0, next_peak
from kbot.risk.sizing import size_entry
from kbot.risk.snapshot import (
    Account,
    Funding,
    FuturesMetadata,
    NextRate,
    Reservation,
    Settlement,
    SnapshotError,
    build_snapshot,
)
from kbot.risk.valuation import value_account
from tests.unit.risk.support import (
    AT,
    LIMITS,
    D,
    book,
    calendar,
    funding,
    futures_instrument,
    futures_position,
    healthy,
    params,
    settlements,
    snapshot,
    spot_instrument,
    spot_position,
)


def _entry(snap, symbol="XBTUSDTM", direction=1, stop="59100", p=None):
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


# F4E2-15 ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "degraded",
    [
        {"atr": None},
        {"age": 120},  # stale spread
    ],
)
def test_missing_atr_or_stale_spread_blocks_entries_in_other_instruments(degraded) -> None:
    for held_side in ("spot", "futures_short"):
        if held_side == "spot":
            held = spot_instrument(**degraded)
            fields = {"spot_positions": (spot_position(q="1", cost="3000"),)}
        else:
            held = futures_instrument(symbol="ETHUSDTM", bid="3000", ask="3000.1", **degraded)
            fields = {
                "futures_positions": (
                    futures_position(symbol="ETHUSDTM", entry="3000", stop="3200", direction=-1),
                )
            }
        snap = snapshot((held, futures_instrument()), cash="5000", **fields)
        result = _entry(snap)
        assert result.reason == "estimacion_incompleta", (held_side, result.reason)
    healthy = snapshot(
        (spot_instrument(), futures_instrument()),
        cash="5000",
        spot_positions=(spot_position(q="1", cost="3000"),),
    )
    assert _entry(healthy).reason == "aprobable"


# F4E2-16 and F4E2-23 -------------------------------------------------------------------------


def test_every_result_serializes_whole_with_exact_diagnostics() -> None:
    q = "0.123456789012345678"
    snap = snapshot(
        (spot_instrument(), futures_instrument()),
        cash="5000",
        spot_positions=(spot_position(q=q, cost="370"),),
        futures_positions=(futures_position(),),
    )
    p = params()
    trace = Trace()
    valuation = value_account(snap, p, LIMITS, trace)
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
    for result in (valuation, risk, sizing):
        canonicalize(to_record(result))
    spot_value = valuation.positions[0]
    assert len(str(spot_value.closing_cost_exact).split(".")[1]) > 18
    record = to_record(valuation)
    assert record["positions"][0]["closing_cost_exact"] == exact_text(spot_value.closing_cost_exact)


def test_the_sizing_record_names_what_limits_it_and_where_its_data_came_from() -> None:
    result = _entry(snapshot((futures_instrument(),)))
    assert result.limiting == ("riesgo",)
    assert dict(result.caps)["max_order_qty"] == D("1000000")
    assert result.entry_slippage is not None and result.entry_slippage.atr_term == D("0.00024625")
    assert result.exit_slippage is not None and result.params_fingerprint == params().fingerprint()
    assert result.limits_fingerprint == LIMITS.fingerprint()
    assert result.rate_reason == "normal" and result.roundings
    # little cash and a large spot holding: the budget allows ~44 contracts, the money 1
    poor = _entry(
        snapshot(
            (spot_instrument(), futures_instrument()),
            cash="120.05",
            spot_positions=(spot_position(q="3", cost="9000"),),
        )
    )
    assert poor.quantity == D("1") and poor.limiting == ("dinero",)
    thin = _entry(
        snapshot((futures_instrument(instrument_book=book("59999.9", "60000", size="0.01")),))
    )
    assert thin.limiting == ("profundidad_o_datos",)


def test_a_capped_rate_is_recorded_even_when_the_entry_passes() -> None:
    short = calendar(history_days=10)
    fund = funding(cal=short, history=settlements(days=10, cal=short))
    result = _entry(snapshot((futures_instrument(instrument_funding=fund),)))
    assert result.rate_reason == "ventana_sin_historia"
    assert "rho_proy=ventana_sin_historia" in result.flags


# F4E2-17 ----------------------------------------------------------------------------------------


def test_a_sized_planned_risk_goes_into_a_reservation_as_it_is() -> None:
    result = _entry(snapshot((spot_instrument(),)), symbol="ETH-USDT", stop="2940")
    padded = D("18.184870987645990685000000")
    for planned in (result.r_plan, padded):
        Reservation(
            reservation_id="r",
            kind="entrada",
            family="tendencia",
            strategy_version="v",
            symbol="ETH-USDT",
            direction=1,
            exposure=D("1"),
            planned_risk=planned,
            cash_reserved=D("1"),
            expires_at=AT + timedelta(seconds=60),
        )
    with pytest.raises(ValueError, match="18 significant"):
        Reservation(
            reservation_id="r",
            kind="entrada",
            family="tendencia",
            strategy_version="v",
            symbol="ETH-USDT",
            direction=1,
            exposure=D("1"),
            planned_risk=D("1.0000000000000000001"),
            cash_reserved=D("1"),
            expires_at=AT + timedelta(seconds=60),
        )


# F4E2-18 ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("funding_time", "changed"),
    [
        (datetime(2026, 11, 30, 16, tzinfo=UTC), False),  # past, in sequence: stale
        (datetime(2026, 12, 1, 0, tzinfo=UTC), False),  # the last instant before at: stale
        (datetime(2026, 12, 1, 8, tzinfo=UTC), False),  # the next one: valid
        (datetime(2026, 12, 1, 5, tzinfo=UTC), True),  # out of sequence
    ],
)
def test_a_stale_next_rate_is_not_a_calendar_change(funding_time, changed) -> None:
    base = funding()
    nxt = NextRate(rate=D("0.0001"), funding_time=funding_time, obtained_at=AT, accepted=True)
    fund = Funding(next_rate=nxt, settlements=base.settlements, calendar=base.calendar)
    assert funding_mod.calendar_changed(fund, AT) is changed
    metadata = futures_instrument().metadata
    assert isinstance(metadata, FuturesMetadata)
    projection = funding_mod.projected_rate(fund, metadata, 1, AT, params())
    expected = (
        "normal" if funding_time == datetime(2026, 12, 1, 8, tzinfo=UTC) else "rho_sig_no_valida"
    )
    assert projection.reason == expected


# F4E2-19 ----------------------------------------------------------------------------------------


def test_repeated_identities_are_form_errors() -> None:
    with pytest.raises(SnapshotError, match="position_id repeated"):
        build_snapshot(
            at=AT,
            account=Account(cash_free=D("1"), deficit=D("0")),
            instruments=(spot_instrument(), futures_instrument()),
            spot_positions=(spot_position(position_id="x"),),
            futures_positions=(futures_position(position_id="x"),),
            health=healthy(),
        )


def test_repeated_settlements_count_once_and_contradictions_are_refused() -> None:
    one = settlements()[-1]
    repeated = Funding(next_rate=funding().next_rate, settlements=(one,) * 90, calendar=calendar())
    metadata = futures_instrument().metadata
    assert isinstance(metadata, FuturesMetadata)
    projection = funding_mod.projected_rate(repeated, metadata, 1, AT, params())
    assert projection.accepted == 1 and projection.reason == "cobertura_insuficiente"
    other = Settlement(at=one.at, rate=D("0.0002"), accepted=True)
    with pytest.raises(ValueError, match="two different settlements"):
        Funding(next_rate=None, settlements=(one, other), calendar=calendar())


# F4E2-20 ----------------------------------------------------------------------------------------


TICK = timedelta(microseconds=1)


@pytest.mark.parametrize(
    "build",
    [
        lambda: {"futures_positions": (futures_position(funding_booked_through=AT + TICK),)},
        lambda: {
            "futures_positions": (
                futures_position(opened_at=AT + TICK, funding_booked_through=AT + TICK),
            )
        },
        lambda: {"futures_positions": (futures_position(stop_triggered_at=AT + TICK),)},
    ],
)
def test_future_marks_are_refused(build) -> None:
    with pytest.raises(SnapshotError, match=r"after at|outside"):
        build_snapshot(
            at=AT,
            account=Account(cash_free=D("1"), deficit=D("0")),
            instruments=(futures_instrument(),),
            health=healthy(),
            **build(),
        )


def test_the_borders_of_future_observations() -> None:
    at_border = futures_position(funding_booked_through=AT)
    snapshot((futures_instrument(),), futures_positions=(at_border,))
    late_rate = NextRate(
        rate=D("0.0001"),
        funding_time=datetime(2026, 12, 1, 8, tzinfo=UTC),
        obtained_at=AT + TICK,
        accepted=True,
    )
    base = funding()
    for fund in (
        Funding(next_rate=late_rate, settlements=base.settlements, calendar=base.calendar),
        Funding(
            next_rate=base.next_rate,
            settlements=(*base.settlements, Settlement(at=AT + TICK, rate=D("0"), accepted=True)),
            calendar=base.calendar,
        ),
    ):
        with pytest.raises(SnapshotError, match="after at"):
            build_snapshot(
                at=AT,
                account=Account(cash_free=D("1"), deficit=D("0")),
                instruments=(futures_instrument(instrument_funding=fund),),
                health=healthy(),
            )


# F4E2-21 ----------------------------------------------------------------------------------------


def test_a_lot_of_three_and_a_maximum_of_ten_give_nine() -> None:
    instrument = futures_instrument()
    metadata = instrument.metadata
    assert isinstance(metadata, FuturesMetadata)
    odd = instrument.model_copy(
        update={"metadata": metadata.model_copy(update={"lot_size": 3, "max_order_qty": 10})}
    )
    result = _entry(snapshot((odd,)))
    assert result.quantity == D("9")
    assert result.limiting == ("max_order_qty",)


def test_the_bisection_matches_an_independent_enumeration() -> None:
    step = D("0.0003")
    instrument = spot_instrument(
        step="0.0003", instrument_book=book("2999.9", "3000", size="0.5", depth=3)
    )
    snap = snapshot((instrument,), cash="10000")
    p = params()
    result = _entry(snap, symbol="ETH-USDT", stop="2940", p=p)
    entry, stop, fee = D("3000"), D("2940"), D("0.001")
    best = D("0")
    k = 1
    while True:
        q = k * step
        s_in = slippage(instrument, q, entry, "asks", AT, p, Trace(), for_entry=True)
        s_out = slippage(instrument, q, stop, exit_side(1), AT, p, Trace(), for_entry=True)
        if s_in.value is None or s_out.value is None:
            break
        s_x, _ = stress_exit(s_out.value, "ETH-USDT", p, Trace())
        r_plan = up18(
            q * ((entry - stop) + entry * (fee + s_in.value) + stop * (fee + s_x)),
            reason="x",
            trace=Trace(),
        )
        if r_plan <= D("50") and q * entry * (1 + fee + s_in.value) <= D("10000"):
            best = q
        k += 1
    assert result.quantity == best


# F4E2-22 ----------------------------------------------------------------------------------------


def test_references_never_come_from_an_unusable_valuation() -> None:
    p = params()
    rich = snapshot((spot_instrument(),), cash="20000", ledger_consistent=False)
    invalid = value_account(rich, p, LIMITS, Trace())
    assert invalid.state == "invalida"
    assert cutoff_e0(invalid) is None
    assert next_peak(D("10000"), invalid, LIMITS) == D("10000")
    late = futures_instrument(age=7200)
    undetermined = value_account(
        snapshot(
            (late,), cash="20000", futures_positions=(futures_position(direction=-1, stop="61000"),)
        ),
        p,
        LIMITS,
        Trace(),
    )
    assert undetermined.state == "no_determinable"
    assert cutoff_e0(undetermined) is None and next_peak(None, undetermined, LIMITS) == D("10000")
    fresh = value_account(snapshot((spot_instrument(),), cash="20000"), p, LIMITS, Trace())
    assert cutoff_e0(fresh) == D("20000") and next_peak(None, fresh, LIMITS) == D("20000")
    stale = value_account(
        snapshot((spot_instrument(age=120),), cash="20000", spot_positions=(spot_position(),)),
        p,
        LIMITS,
        Trace(),
    )
    assert next_peak(None, stale, LIMITS) == D("10000")


# F4E2-24 ----------------------------------------------------------------------------------------


def test_exposure_by_base_does_not_depend_on_the_caller_context() -> None:
    snap = snapshot(
        (spot_instrument(),), spot_positions=(spot_position(q="1.23456789", cost="3000"),)
    )
    valuation = value_account(snap, params(), LIMITS, Trace())
    results = []
    for precision in (3, 28, 60, 80):
        with localcontext(Context(prec=precision)):
            results.append(exposure_by_base(snap, valuation, params()))
    assert all(result == results[0] for result in results)
    assert results[0][("ETH", 1)] == D("3703.580213211")


# F4E2-25 ----------------------------------------------------------------------------------------


def test_parameter_maps_cannot_change() -> None:
    p = params()
    fingerprint = p.fingerprint()
    for mapping in (
        p.g_1m,
        p.b_d,
        p.t_max_seconds,
        p.t_max_seconds["tendencia"],
        p.s_min,
        p.kappa,
        p.k_atr,
        p.spot_fee_table.pairs,
        p.spot_fee_table.class_rates,
    ):
        with pytest.raises(TypeError):
            mapping["X"] = D("1")  # type: ignore[index]
        with pytest.raises(TypeError):
            mapping.clear()
    assert p.fingerprint() == fingerprint
