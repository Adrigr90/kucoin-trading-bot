"""The market of the snapshot (02 §7.5.9), what does not need the database: the choice of the
instants, the book, the volatility, the calendar of the funding and the fee of a pair."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from kbot.capa.mercado import (
    activo,
    atr,
    calendario,
    comision,
    cotizacion,
    libro,
)
from kbot.risk.funding import instants

AT = datetime(2026, 12, 23, 10, 30, 20, 123456, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)


def ns(moment: datetime) -> str:
    return str((moment - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1) * 1000)


# the quotes


def test_a_quote_has_the_older_of_its_two_instants() -> None:
    earlier, later = AT - timedelta(seconds=3), AT - timedelta(seconds=1)
    for kucoin, received in ((earlier, later), (later, earlier)):
        quote = cotizacion(("97.5", ns(kucoin), received), nanosegundos=True)
        assert quote is not None and quote.observed_at == earlier
        assert quote.price == Decimal("97.5")


def test_a_mark_is_in_milliseconds() -> None:
    moment = AT.replace(microsecond=123000) - timedelta(seconds=5)
    quote = cotizacion(("1.5", ns(moment)[:-6], AT), nanosegundos=False)
    assert quote is not None and quote.observed_at == moment


def test_a_clock_without_a_date_gives_the_reception() -> None:
    quote = cotizacion(("1", "9" * 30, AT), nanosegundos=True)
    assert quote is not None and quote.observed_at == AT


@pytest.mark.parametrize("price", ["0", "0.000", "1e", "1.2.3"])
def test_a_price_that_is_not_positive_is_absent(price: str) -> None:
    assert cotizacion((price, ns(AT), AT), nanosegundos=True) is None
    assert cotizacion(None, nanosegundos=True) is None


# the book


def row(**changed: Any) -> tuple[Any, ...]:
    given = {
        "valid": True,
        "recibido": AT,
        "published_at": AT - timedelta(milliseconds=80),
        "bids": [["99", "3"], ["98", "1"]],
        "asks": [["100", "2"], ["101", "0.5"]],
    } | changed
    return tuple(given.values())


def test_the_book_is_in_base_units_with_its_bid_and_its_ask() -> None:
    book, bid, ask = libro(row(), Decimal("0.001"))
    assert book.valid
    assert [(x.price, x.size) for x in book.bids] == [
        (Decimal(99), Decimal("0.003")),
        (Decimal(98), Decimal("0.001")),
    ]
    assert bid is not None and ask is not None
    assert (bid.price, ask.price) == (Decimal(99), Decimal(100))
    assert bid.observed_at == ask.observed_at == AT - timedelta(milliseconds=80)
    ahead = libro(row(published_at=AT + timedelta(seconds=1)), Decimal(1))[1]
    assert ahead is not None and ahead.observed_at == AT


@pytest.mark.parametrize(
    "changed",
    [
        {"valid": False, "bids": None, "asks": None},
        {"bids": []},
        {"asks": []},
        {"bids": [["100", "1"]]},  # crossed
        {"bids": [["98", "1"], ["99", "1"]]},  # out of order
        {"asks": [["100", "0"]]},
        {"asks": [["x", "1"]]},
    ],
)
def test_an_invalid_book_has_no_levels_nor_quotes(changed: dict[str, Any]) -> None:
    book, bid, ask = libro(row(**changed), Decimal(1))
    assert (book.valid, book.bids, book.asks, bid, ask) == (False, (), (), None, None)


def test_without_a_book_it_is_invalid() -> None:
    assert libro(None, Decimal(1))[0].valid is False


# the volatility


def candles(count: int, last: datetime, state: str = "cerrada_rest") -> list[tuple[Any, ...]]:
    """``count`` minutes up to ``last``, each with a true range of 2."""
    ten = Decimal(10)
    return [
        (last - n * MINUTE, ten, Decimal(11), Decimal(9), ten, None, state)
        for n in reversed(range(count))
    ]


LAST = AT.replace(second=0, microsecond=0) - MINUTE


def test_the_atr_needs_fifteen_minutes_in_a_row() -> None:
    given = atr(candles(15, LAST), AT)
    assert given is not None
    assert (given.value, given.observed_at) == (2.0, LAST + MINUTE)
    assert atr(candles(14, LAST), AT) is None
    assert atr([], AT) is None


def test_the_atr_starts_again_after_a_gap() -> None:
    whole = candles(40, LAST)
    assert atr(whole, AT) is not None
    assert atr([*whole[:25], *whole[26:]], AT) is None  # 14 after the gap
    assert atr([*whole[:24], *whole[25:]], AT) is not None  # 15
    broken = list(whole)
    broken[25] = (*broken[25][:-1], "discrepante")
    assert atr(broken, AT) is None
    broken[25], broken[24] = whole[25], (*whole[24][:-1], "discrepante")
    assert atr(broken, AT) is not None


def test_an_old_atr_is_absent() -> None:
    assert atr(candles(20, LAST - MINUTE), AT) is not None  # one closed minute may be missing
    assert atr(candles(20, LAST - 2 * MINUTE), AT) is None


# the calendar of the funding


def at(hour: float, day: int = 20) -> datetime:
    return datetime(2026, 12, day, tzinfo=UTC) + timedelta(hours=hour)


H8, H4, H1 = 8 * 3600 * 1000, 4 * 3600 * 1000, 3600 * 1000


def expected(rows: list[tuple[datetime, datetime, int]], hi: datetime) -> list[datetime]:
    calendar = calendario(rows)
    assert calendar is not None
    return instants(calendar, calendar.history_from, hi)


def test_the_calendar_starts_at_its_first_observation() -> None:
    calendar = calendario([(at(9), at(16), H8)])
    assert calendar is not None
    assert calendar.history_from == at(9)
    assert calendar.periods[0].first == at(8)
    assert expected([(at(9), at(16), H8)], at(40)) == [at(16), at(24), at(32)]
    # the announced settlement is the one of the observation, or already past
    assert expected([(at(16), at(16), H8)], at(25)) == [at(16), at(24)]
    assert expected([(at(17), at(16), H8)], at(25)) == [at(24)]


def test_the_expected_settlements_are_not_new_periods() -> None:
    rows = [(at(9), at(16), H8), (at(16.1), at(24), H8), (at(24.1), at(32), H8)]
    calendar = calendario(rows)
    assert calendar is not None and len(calendar.periods) == 1


def test_a_shorter_period_starts_at_the_last_settlement() -> None:
    rows = [(at(9), at(16), H8), (at(16.1), at(20), H4)]
    assert expected(rows, at(29)) == [at(16), at(20), at(24), at(28)]


def test_a_longer_period_drops_the_ones_expected_between() -> None:
    rows = [(at(5), at(8), H4), (at(8.1), at(16), H8)]
    assert expected(rows, at(25)) == [at(8), at(16), at(24)]


def test_a_shifted_sequence_starts_at_the_announced_settlement() -> None:
    rows = [(at(9), at(16), H8), (at(17), at(23), H8)]
    assert expected(rows, at(40)) == [at(16), at(23), at(31), at(39)]


def test_a_change_announced_and_withdrawn() -> None:
    rows = [(at(9), at(16), H8), (at(10), at(12), H4), (at(11), at(16), H8)]
    assert expected(rows, at(25)) == [at(16), at(24)]


def test_without_announcements_there_is_no_calendar() -> None:
    assert calendario([]) is None
    assert calendario([(at(9), at(16), 1500)]) is None


# the fee


PAR = ("SPOT", "BTC-USDT")
IDENTITY = "classA|1|1|0.001|0.001"


def test_the_fee_of_a_pair_is_the_calibrated_one() -> None:
    assert comision(PAR, {PAR: IDENTITY}, IDENTITY, True) == (IDENTITY, None)


@pytest.mark.parametrize(
    ("calibrated", "observed", "current", "reason"),
    [
        (None, IDENTITY, True, "sin identidad calibrada"),
        ({PAR: IDENTITY}, None, False, "sin observación vigente"),
        ({}, IDENTITY, True, "no está calibrado"),
        ({PAR: IDENTITY}, None, True, "no está en la observación"),
        ({PAR: IDENTITY}, "classB|1|1|0.001|0.001", True, "cambio de comisión"),
        ({PAR: IDENTITY}, "classA|1|1|0.0010|0.001", True, "cambio de comisión"),
    ],
)
def test_a_pair_without_its_fee_says_why(
    calibrated: dict[tuple[str, str], str] | None, observed: str | None, current: bool, reason: str
) -> None:
    identity, why = comision(PAR, calibrated, observed, current)
    assert identity is None and why is not None and reason in why


def test_the_base_asset_is_one_for_both_markets() -> None:
    assert (activo("XBT"), activo("BTC"), activo("ETH")) == ("BTC", "BTC", "ETH")
