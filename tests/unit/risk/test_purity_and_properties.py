"""Purity and limits (F4-A2, F4-A10), and the properties of §6.9.15 with Hypothesis."""

from __future__ import annotations

import ast
import socket
import time
from dataclasses import fields
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.core.decimal import to_canonical
from kbot.limits import RiskLimits
from kbot.risk.exposure import capacities, total_risk
from kbot.risk.quantize import Trace
from kbot.risk.references import next_peak
from kbot.risk.sizing import Sizing, size_entry
from kbot.risk.valuation import value_account
from tests.unit.risk.support import (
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

PACKAGE = Path(__file__).resolve().parents[3] / "src" / "kbot" / "risk"
FORBIDDEN_MODULES = {
    "kbot.db",
    "psycopg",
    "socket",
    "ssl",
    "http",
    "urllib",
    "httpx",
    "asyncio",
    "subprocess",
    "os",
    "time",
}
FORBIDDEN_CALLS = {"now", "utcnow", "today", "time", "monotonic", "perf_counter"}
DM_VALUES = {"0.005", "0.5", "0.02", "2", "0.1", "10", "10000"}


def _modules() -> list[Path]:
    files = sorted(PACKAGE.glob("*.py"))
    assert len(files) >= 12
    return files


@pytest.mark.parametrize("path", _modules(), ids=lambda p: p.name)
def test_no_database_network_or_clock(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in FORBIDDEN_MODULES, alias.name
                assert not alias.name.startswith("kbot.db")
        if isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in FORBIDDEN_MODULES, node.module
            assert not node.module.startswith("kbot.db")
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_CALLS:
            pytest.fail(f"{path.name}: .{node.attr}")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Decimal"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and str(node.args[0].value) in DM_VALUES
        ):
            pytest.fail(f"{path.name}: Decimal({node.args[0].value!r}) repeats a DM limit")


def test_the_reference_cases_run_without_network_or_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the risk library touched the network or the clock")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(time, "time", refuse)
    monkeypatch.setattr(time, "monotonic", refuse)
    snap = snapshot((futures_instrument(),))
    p = params()
    valuation = value_account(snap, p, LIMITS, Trace())
    result = size_entry(
        snap,
        valuation,
        symbol="XBTUSDTM",
        direction=1,
        stop=D("59100"),
        family="tendencia",
        strategy_version="v",
        params=p,
        limits=LIMITS,
        trace=Trace(),
    )
    assert result.quantity == D("48")


def test_the_limits_come_from_risk_limits() -> None:
    other = LIMITS.model_copy(
        update={
            "max_risk_per_trade_pct": D("1"),
            "initial_capital_usdt": D("20000"),
            "max_daily_loss_pct": D("3"),
        }
    )
    snap = snapshot((spot_instrument(),))
    p = params()
    assert value_account(snap, p, LIMITS, Trace()).r_max == D("50")
    assert value_account(snap, p, other, Trace()).r_max == D("100")
    caps = capacities(D("10000"), D("10000"), D("0"), "completa", other, Trace())
    assert caps.b2 == D("300")
    valuation = value_account(snap, p, other, Trace())
    assert next_peak(None, valuation, other) == D("20000")


# ----------------------------------------------------------------- properties ------------------

prices = st.decimals(min_value=D("100"), max_value=D("5000"), places=1)
fractions = st.decimals(min_value=D("0.001"), max_value=D("0.2"), places=3)
atrs = st.sampled_from([0.25, 0.5, 1.5, 3.0, 12.75])
sizes = st.sampled_from(["0.5", "2", "5", "50"])
floors = st.sampled_from(["0.0001", "0.0005", "0.002"])


def _sizing(
    bid: Decimal, distance: Decimal, atr: float, size: str, s_min: str, cash: str
) -> Sizing:
    ask = bid + D("0.1")
    instrument = spot_instrument(
        bid=str(bid),
        ask=str(ask),
        atr=atr,
        instrument_book=book(str(bid), str(ask), size=size, depth=3),
    )
    snap = snapshot((instrument,), cash=cash)
    p = params(s_min=D(s_min))
    valuation = value_account(snap, p, LIMITS, Trace())
    stop = (ask * (1 - distance)).quantize(D("0.1"))
    return size_entry(
        snap,
        valuation,
        symbol="ETH-USDT",
        direction=1,
        stop=stop,
        family="tendencia",
        strategy_version="v",
        params=p,
        limits=LIMITS,
        trace=Trace(),
    )


@settings(max_examples=60, deadline=None)
@given(prices, fractions, atrs, sizes, floors)
def test_entries_respect_the_budget_and_never_round_up(bid, distance, atr, size, s_min) -> None:
    result = _sizing(bid, distance, atr, size, s_min, "10000")
    if result.quantity is None:
        return
    assert result.r_plan is not None and result.r_max is not None
    assert result.r_plan <= result.r_max
    assert result.next_step_fits is False  # the quantity is the largest one that fits
    assert result.quantity % D("0.0001") == 0
    assert result.quantity >= D("0.0001")
    for field in fields(result):
        value = getattr(result, field.name)
        if isinstance(value, Decimal):
            to_canonical(value)


@settings(max_examples=40, deadline=None)
@given(prices, fractions, atrs, sizes)
def test_more_cost_or_less_money_never_gives_a_larger_quantity(bid, distance, atr, size) -> None:
    base = _sizing(bid, distance, atr, size, "0.0005", "10000")
    costlier = _sizing(bid, distance, atr, size, "0.002", "10000")
    poorer = _sizing(bid, distance, atr, size, "0.0005", "500")
    farther = _sizing(bid, min(distance * 2, D("0.5")), atr, size, "0.0005", "10000")
    q = base.quantity or D(0)
    for other in (costlier, poorer, farther):
        assert (other.quantity or D(0)) <= q


@settings(max_examples=40, deadline=None)
@given(prices, fractions)
def test_risk_is_positive_with_a_price_and_the_result_is_deterministic(bid, distance) -> None:
    ask = bid + D("0.1")
    stop = (bid * (1 - distance)).quantize(D("0.1"))
    instrument = spot_instrument(bid=str(bid), ask=str(ask))
    position = spot_position(q="1.234", cost=str(bid), stop=str(stop))
    futures = futures_position(stop="55000")
    snap = snapshot(
        (instrument, futures_instrument()), spot_positions=(position,), futures_positions=(futures,)
    )
    p = params()
    outcomes = []
    for _ in range(2):
        trace = Trace()
        valuation = value_account(snap, p, LIMITS, trace)
        risk = total_risk(snap, valuation, p, trace)
        outcomes.append((risk.total_exact, trace.to_json()))
        for open_risk in risk.positions:
            assert open_risk.value is not None and open_risk.value > 0
    assert outcomes[0] == outcomes[1]


def test_limits_object_is_the_dm_one() -> None:
    assert isinstance(LIMITS, RiskLimits)
    assert LIMITS.max_risk_per_trade_pct == D("0.5")
