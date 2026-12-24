"""When an instrument is recorded again (02 §3.8 and §7.5.9)."""

from __future__ import annotations

import json
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from kbot.market.reference import InstrumentRow, changed_instruments, instrument_row, order_limit

FIXTURES = Path(__file__).parents[2] / "fixtures" / "kucoin"


def recorded(market: str, **changes: Any) -> InstrumentRow:
    text = (FIXTURES / f"v2_instrument_{market.lower()}.json").read_text(encoding="utf-8")
    row = instrument_row(market, json.loads(text)["body"]["data"]["list"][0] | changes)
    assert row is not None
    return row


@pytest.mark.parametrize("market", ["SPOT", "FUTURES"])
def test_only_what_matters_makes_a_new_row(market: str) -> None:
    before = recorded(market)
    latest = {(before.market, before.symbol): before.key_fields()}
    largest = before.raw["maxBaseOrderSize"]

    def again(**changes: Any) -> bool:
        return bool(changed_instruments([recorded(market, **changes)], latest))

    assert not again()
    assert not again(buyLimit="1", sellLimit="2")
    assert not again(maxBaseOrderSize=D(largest))  # the same number, written otherwise
    assert again(maxBaseOrderSize="7")
    assert again(maxBaseOrderSize=None)
    assert again(maxMarketOrderSize="7")
    assert again(tradingStatus="otro")


@pytest.mark.parametrize("value", [None, "", "x", "NaN", "Infinity"])
def test_a_largest_order_that_is_not_a_number(value: object) -> None:
    assert order_limit(value) is None


def test_a_largest_order_is_a_number() -> None:
    assert order_limit("1000000") == order_limit(1_000_000) == order_limit(D("1E+6")) == D(1000000)
