"""Quantization points, the persistable trace (F4E2-02 to F4E2-04) and the snapshot form."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from pydantic import ValidationError

from kbot.core.decimal import accounting, to_canonical
from kbot.core.jcs import canonicalize
from kbot.risk.closes import close_quantity
from kbot.risk.quantize import (
    DOWN,
    SCALE_18,
    UP,
    Trace,
    directed_quotient,
    exact_text,
    from_float_up,
    quantize,
    to_record,
)
from kbot.risk.snapshot import (
    Account,
    Atr,
    Book,
    BookLevel,
    Reservation,
    Snapshot,
    SnapshotError,
    build_snapshot,
)
from tests.unit.risk.support import (
    AT,
    D,
    futures_instrument,
    futures_position,
    healthy,
    snapshot,
    spot_instrument,
    spot_position,
)


def test_directed_quotient_rounds_both_ways_and_keeps_the_exact_fraction() -> None:
    trace = Trace()
    assert directed_quotient(D(1), D(3), SCALE_18, UP, reason="x", trace=trace) == D(
        "0.333333333333333334"
    )
    assert directed_quotient(D(1), D(3), SCALE_18, DOWN, reason="x", trace=trace) == D(
        "0.333333333333333333"
    )
    assert directed_quotient(D(-1), D(3), D("0.1"), DOWN, reason="x", trace=trace) == D("-0.4")
    assert [event.exact for event in trace.roundings] == ["1/3", "1/3", "-1/3"]
    exact_trace = Trace()
    assert directed_quotient(D(6), D("1.5"), SCALE_18, UP, reason="x", trace=exact_trace) == D(4)
    assert exact_trace.roundings == []


def test_the_trace_of_1_3_an_atr_and_rc21_serializes_and_reads_back() -> None:
    trace = Trace()
    directed_quotient(D(1), D(3), SCALE_18, UP, reason="un_tercio", trace=trace)
    atr = from_float_up(0.1, reason="atr", trace=trace)
    assert atr == D("0.100000000000000006")
    with accounting():
        rc21 = D("0.12345678") * (
            (D("123.45678901") - D("120.12345678"))
            + (D("123.45678901") + D("120.12345678")) * D("0.0008")
        )
    quantize(rc21, SCALE_18, UP, reason="r_plan", trace=trace)
    text = canonicalize({"trace": trace.to_json()}).decode()
    back = json.loads(text)["trace"]
    assert back[0]["exact"] == "1/3"
    assert back[1]["exact"] == "0.1000000000000000055511151231257827021181583404541015625"
    assert back[2]["exact"] == "0.43557977003949296496"
    assert [D(e["result"]) for e in back] == [e.result for e in trace.roundings]


def test_exact_text_keeps_every_digit() -> None:
    assert exact_text(D("10000.0000000000000000011")) == "10000.0000000000000000011"
    assert exact_text(D("-0.000")) == "0"
    assert exact_text(D("1.500")) == "1.5"


@pytest.mark.parametrize("direction", [1, -1])
def test_a_barrier_of_27_decimals_goes_to_a_tick_of_1e_18(direction: int) -> None:
    trace = Trace()
    with accounting():
        product = D("123.123456789012345678") * (1 + direction * D("0.123456789"))
    rounding = UP if direction == 1 else DOWN
    barrier = quantize(product, D("1E-18"), rounding, reason="barrera", trace=trace)
    to_canonical(barrier)
    assert (barrier >= product) if direction == 1 else (barrier <= product)
    assert abs(barrier - product) < D("1E-18")


def test_e0_is_kept_exact_and_never_from_a_rounded_equity() -> None:
    exact = D("10000.0000000000000000011")
    trace = Trace()
    down = quantize(exact, SCALE_18, DOWN, reason="e", trace=trace)
    assert quantize(down, SCALE_18, UP, reason="e0", trace=trace) == D("10000.000000000000000001")
    assert quantize(exact, SCALE_18, UP, reason="e0", trace=trace) == D("10000.000000000000000002")


def test_spot_inventory_need_not_be_a_multiple_of_the_step() -> None:
    position = spot_position(q="0.999", cost="2997")
    snap = snapshot((spot_instrument(step="0.01"),), spot_positions=(position,))
    assert snap.spot_positions[0].q == D("0.999")
    trace = Trace()
    assert close_quantity(D("0.999"), D("0.999"), D("0"), D("0.01"), trace) == D("0.99")
    assert close_quantity(D("0.999"), D("0.999"), D("0.5"), D("0.01"), trace) == D("0.49")
    assert close_quantity(D("0.999"), D("0.999"), D("0"), D("0.001"), trace) == D("0.999")
    assert close_quantity(D("5"), D("0.999"), D("0.999"), D("0.01"), trace) == D("0")


def _entry_reservation(symbol: str = "ETH-USDT") -> Reservation:
    return Reservation(
        reservation_id="r1",
        kind="entrada",
        family="tendencia",
        strategy_version="v",
        symbol=symbol,
        direction=1,
        exposure=D("6"),
        planned_risk=D("10"),
        cash_reserved=D("100"),
        expires_at=AT + timedelta(seconds=60),
    )


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (
            {"spot_positions": (spot_position(), spot_position(position_id="p2"))},
            "two open positions",
        ),
        (
            {"spot_positions": (spot_position(),), "reservations": (_entry_reservation(),)},
            "immediate-or-cancel",
        ),
        ({"futures_positions": (futures_position(),)}, "not in instruments"),
    ],
)
def test_form_errors_raise_snapshot_error(fields: dict, message: str) -> None:
    with pytest.raises(SnapshotError, match=message):
        build_snapshot(
            at=AT,
            account=Account(cash_free=D("1"), deficit=D("0")),
            instruments=(spot_instrument(),),
            health=healthy(),
            **fields,
        )


def test_a_quote_after_at_and_a_disordered_book_are_form_errors() -> None:
    late = spot_instrument(age=-5)
    with pytest.raises(SnapshotError, match="observed after at"):
        build_snapshot(
            at=AT,
            account=Account(cash_free=D("1"), deficit=D("0")),
            instruments=(late,),
            health=healthy(),
        )
    with pytest.raises(ValueError, match="strictly descend"):
        Book(
            valid=True,
            bids=(BookLevel(price=D("1"), size=D("1")), BookLevel(price=D("2"), size=D("1"))),
        )


def test_partial_entry_is_reservation_then_position_never_both() -> None:
    reserved = snapshot((spot_instrument(),), cash="9900", reservations=(_entry_reservation(),))
    filled = snapshot(
        (spot_instrument(),), cash="9988", spot_positions=(spot_position(q="4", cost="12"),)
    )
    assert reserved.reservations and not reserved.spot_positions
    assert filled.spot_positions and not filled.reservations


def test_an_atr_is_recorded_as_the_exact_text_of_its_binary_value() -> None:
    """The only number of the snapshot in floating point: its record has no float, and gives the
    same value back."""
    snap = snapshot((futures_instrument(atr=0.1),))
    text = canonicalize(to_record(snap)).decode()
    exact = "0.1000000000000000055511151231257827021181583404541015625"
    assert f'"value":"{exact}"' in text
    assert Snapshot.model_validate_json(text) == snap


@pytest.mark.parametrize("value", [*("0.1", "abc", "", "nan", "Infinity", "1e400"), None])
def test_an_atr_that_is_not_the_exact_value_of_a_float_is_refused(value: object) -> None:
    given = {"value": value, "observed_at": AT}
    assert Atr.model_validate(given | {"value": "0.5"}).value == 0.5
    with pytest.raises(ValidationError, match="value"):
        Atr.model_validate(given)
    with pytest.raises(ValidationError, match="value"):
        Atr.model_validate(given | {"value": float("nan")})


def test_a_float_that_no_model_names_is_not_recorded() -> None:
    with pytest.raises(TypeError, match="float"):
        to_record({"x": 0.5})


def test_futures_snapshot_with_two_families_reservations_and_a_triggered_stop() -> None:
    eth = futures_instrument(symbol="ETHUSDTM", bid="3000", ask="3000.1")
    position_a = futures_position(position_id="a", family="tendencia", stop_triggered_at=AT)
    position_b = futures_position(
        position_id="b", family="breakout", symbol="ETHUSDTM", entry="3000", stop="2900"
    )
    close = Reservation(
        reservation_id="c",
        kind="cierre",
        family="breakout",
        strategy_version="v",
        symbol="ETHUSDTM",
        direction=-1,
        exposure=D("0.005"),
        planned_risk=D("0"),
        cash_reserved=D("0"),
        expires_at=AT + timedelta(seconds=60),
    )
    spot_entry = _entry_reservation()
    snap = snapshot(
        (futures_instrument(), eth, spot_instrument()),
        futures_positions=(position_a, position_b),
        reservations=(close, spot_entry),
    )
    assert {p.family for p in snap.futures_positions} == {"tendencia", "breakout"}
