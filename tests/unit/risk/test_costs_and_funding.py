"""Costs, the spot fee rule (F4E1-02) and the projected funding (F4E2-07, F4E2-11, F4E2-13)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from kbot.risk import funding as funding_mod
from kbot.risk.costs import slippage, taker_fee
from kbot.risk.params import PairFee, SpotFeeTable
from kbot.risk.quantize import Trace
from kbot.risk.snapshot import CalendarPeriod, Funding, FundingCalendar, NextRate, Settlement
from tests.unit.risk.support import (
    AT,
    EIGHT_HOURS,
    D,
    book,
    calendar,
    funding,
    futures_instrument,
    params,
    settlements,
    spot_instrument,
)


def _table(rate: str = "0.001", coefficient: str = "1") -> SpotFeeTable:
    return SpotFeeTable(
        source="prueba",
        fetched_at="2026-12-01T00:00:00Z",
        class_rates={"A": D("0.001"), "B": D("0.002"), "C": D("0.003")},
        pairs={"ETH-USDT": PairFee(taker_fee_rate=D(rate), taker_coefficient=D(coefficient))},
    )


@pytest.mark.parametrize(
    ("category", "metadata_coef", "table_rate", "table_coef", "fee"),
    [
        ("classA", D("1.00"), "0.001", "1", D("0.001")),
        ("classA", D("0.5"), "0.001", "1", None),
        ("classA", D("2"), "0.001", "1", None),
        ("classA", D("1"), "0.001", "0.5", None),
        ("classA", D("1"), "0.001", "2", None),
        ("classA", None, "0.001", "1", None),
        ("classD", D("1"), "0.001", "1", None),
        (None, D("1"), "0.001", "1", None),
        ("classA", D("1"), "0.002", "1", None),
    ],
)
def test_the_spot_fee_exists_only_when_both_sources_agree_with_coefficient_1(
    category, metadata_coef, table_rate, table_coef, fee
) -> None:
    instrument = spot_instrument(fee_category=category, coefficient=metadata_coef)
    result = taker_fee(instrument, params(spot_fee_table=_table(table_rate, table_coef)))
    assert result.rate == fee
    if fee is None:
        assert result.reason is not None and result.reason.startswith("comision_no_verificada")


def test_a_thin_book_rejects_the_entry_and_is_a_lower_bound_for_a_position() -> None:
    instrument = spot_instrument(instrument_book=book("2999.9", "3000", size="1", depth=2))
    p = params()
    entry = slippage(instrument, D("3"), D("3000"), "asks", AT, p, Trace(), for_entry=True)
    assert entry.value is None and "profundidad_insuficiente" in entry.flags
    held = slippage(instrument, D("3"), D("2940"), "bids", AT, p, Trace(), for_entry=False)
    assert held.value is not None and held.quality == "cota_inferior"
    within = slippage(instrument, D("1.5"), D("3000"), "asks", AT, p, Trace(), for_entry=True)
    # 1 at 3000 and 0,5 at 3000,1: impact 0,05 over 1,5 units -> 0,0333../3000
    assert within.impact_term == D("0.000011111111111112")


def test_a_stale_spread_rejects_an_entry_and_falls_to_the_floor_for_a_position() -> None:
    instrument = spot_instrument(age=120)
    p = params()
    assert (
        slippage(instrument, D("1"), D("3000"), "asks", AT, p, Trace(), for_entry=True).value
        is None
    )
    held = slippage(instrument, D("1"), D("2940"), "bids", AT, p, Trace(), for_entry=False)
    assert "diferencial_no_fresco" in held.flags and held.spread_term is None


def test_q95_is_the_nearest_rank() -> None:
    history = tuple(
        Settlement(at=AT - timedelta(hours=8 * (k + 1)), rate=D(k) / 10000, accepted=True)
        for k in range(1, 21)
    )
    fund = Funding(next_rate=None, settlements=history, calendar=calendar())
    # 20 values 0,0001..0,0020: rank ceil(0,95·20) = 19 -> 0,0019
    assert funding_mod.q95(fund, AT, timedelta(days=30)) == D("0.0019")


def _projection(fund: Funding, direction: int = 1, **changes: object):
    instrument = futures_instrument(instrument_funding=fund)
    return funding_mod.projected_rate(fund, instrument.metadata, direction, AT, params(**changes))


def test_the_window_without_history_uses_the_cap() -> None:
    short_history = calendar(history_days=10)
    fund = funding(cal=short_history, history=settlements(days=10, cal=short_history))
    result = _projection(fund)
    assert (result.rate, result.reason) == (D("0.003"), "ventana_sin_historia")
    assert _projection(funding()).reason == "normal"


def test_low_coverage_uses_the_cap_and_never_shrinks_the_denominator() -> None:
    partial = settlements()[::2]  # half of the expected settlements
    result = _projection(funding(history=partial))
    assert result.reason == "cobertura_insuficiente" and result.rate == D("0.003")
    assert result.expected == 90 and result.accepted == 45


def test_the_short_does_not_lower_the_projection_below_q95() -> None:
    assert _projection(funding(), direction=-1).rate == D("0.0001")


def test_pending_settlements_need_history_back_to_the_booking_mark() -> None:
    fund = funding()
    week = timedelta(days=7)
    covered = funding_mod.settlement_count(fund, AT, AT - week, timedelta(days=1), AT - week)
    assert covered.quality == "completa"
    assert covered.pending == 21  # seven days of three settlements
    old = funding_mod.settlement_count(
        fund, AT, AT - week, timedelta(days=1), AT - timedelta(days=60)
    )
    assert old.quality == "cota_inferior" and "historia_insuficiente" in old.flags
    booked_one_more = funding_mod.settlement_count(
        fund, AT, AT - week, timedelta(days=1), AT - week + timedelta(hours=8)
    )
    assert booked_one_more.n_f == covered.n_f - 1


def test_a_change_of_interval_before_the_window_counts_each_period_with_its_own() -> None:
    cal = FundingCalendar(
        history_from=AT - timedelta(days=40),
        periods=(
            CalendarPeriod(
                first=datetime(2026, 10, 1, tzinfo=UTC), granularity_seconds=EIGHT_HOURS
            ),
            CalendarPeriod(first=datetime(2026, 11, 30, tzinfo=UTC), granularity_seconds=4 * 3600),
        ),
    )
    moments = funding_mod.instants(cal, datetime(2026, 11, 29, 16, tzinfo=UTC), AT)
    assert [m.hour for m in moments] == [16, 0, 4, 8, 12, 16, 20, 0]


def _with(moment: datetime) -> Funding:
    base = funding()
    observed = tuple(s for s in base.settlements if s.at != moment)
    return Funding(next_rate=base.next_rate, settlements=observed, calendar=base.calendar)


def test_a_gap_is_not_a_change_of_interval() -> None:
    gap = _with(datetime(2026, 11, 30, 8, tzinfo=UTC))
    assert funding_mod.calendar_changed(gap, AT) is False


def test_an_observed_settlement_outside_the_sequence_is_a_change_and_recovers() -> None:
    base = funding()
    odd = Settlement(at=datetime(2026, 11, 30, 21, tzinfo=UTC), rate=D("0.0001"), accepted=True)
    changed = Funding(
        next_rate=base.next_rate, settlements=(*base.settlements, odd), calendar=base.calendar
    )
    assert funding_mod.calendar_changed(changed, AT) is True
    count = funding_mod.settlement_count(
        changed, AT, AT, timedelta(days=1), AT - timedelta(hours=1)
    )
    assert count.quality == "cota_inferior" and "calendario_cambiado" in count.flags
    updated = FundingCalendar(
        history_from=base.calendar.history_from,
        periods=(
            *base.calendar.periods,
            CalendarPeriod(first=datetime(2026, 11, 30, 21, tzinfo=UTC), granularity_seconds=3600),
        ),
    )
    hourly_next = NextRate(
        rate=D("0.0001"),
        funding_time=datetime(2026, 12, 1, 1, tzinfo=UTC),
        obtained_at=AT,
        accepted=True,
    )
    recovered = Funding(next_rate=hourly_next, settlements=changed.settlements, calendar=updated)
    assert funding_mod.calendar_changed(recovered, AT) is False


def test_an_announced_transition_is_not_a_change() -> None:
    base = funding()
    announced = FundingCalendar(
        history_from=base.calendar.history_from,
        periods=(
            *base.calendar.periods,
            CalendarPeriod(
                first=datetime(2026, 12, 1, 4, tzinfo=UTC), granularity_seconds=4 * 3600
            ),
        ),
    )
    nxt = NextRate(
        rate=D("0.0001"),
        funding_time=datetime(2026, 12, 1, 4, tzinfo=UTC),
        obtained_at=AT,
        accepted=True,
    )
    fund = Funding(next_rate=nxt, settlements=base.settlements, calendar=announced)
    assert funding_mod.calendar_changed(fund, AT) is False


@pytest.mark.parametrize(
    ("direction", "rate", "pays"),
    [(1, "0.0001", True), (1, "-0.0001", False), (-1, "0.0001", False), (-1, "-0.0001", True)],
)
def test_booking_a_settlement_changes_margin_and_result_by_minus_phi(direction, rate, pays) -> None:
    phi = funding_mod.funding_flow(direction, D(rate), D("1"), D("100"))
    assert (phi > 0) is pays
    margin_and_result_change = -phi
    assert abs(margin_and_result_change) == D("0.01")
    assert (margin_and_result_change < 0) is pays
