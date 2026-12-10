"""The second code review of F4-E2: F4E2-16, 23 and 24 (residuals), 26, 27 and 28."""

from __future__ import annotations

from datetime import timedelta
from decimal import Context, localcontext

import pytest

from kbot.core.clock import from_rfc3339
from kbot.core.jcs import canonicalize
from kbot.risk import funding as funding_mod
from kbot.risk.costs import depth
from kbot.risk.exposure import total_risk
from kbot.risk.quantize import Trace, to_record
from kbot.risk.sizing import size_entry
from kbot.risk.snapshot import (
    Account,
    Book,
    Dust,
    FuturesMetadata,
    RiskTierTable,
    SnapshotError,
    build_snapshot,
)
from kbot.risk.valuation import futures_value, value_account
from tests.unit.risk.support import (
    AT,
    LIMITS,
    TIERS,
    D,
    funding,
    futures_instrument,
    futures_position,
    healthy,
    params,
    snapshot,
    spot_instrument,
)


def _entry(snap, symbol="XBTUSDTM", stop="59100"):
    p = params()
    trace = Trace()
    valuation = value_account(snap, p, LIMITS, trace)
    return size_entry(
        snap,
        valuation,
        symbol=symbol,
        direction=1,
        stop=D(stop),
        family="tendencia",
        strategy_version="v",
        params=p,
        limits=LIMITS,
        trace=trace,
    )


def test_the_projected_funding_has_its_operating_amount() -> None:
    fund = funding(next_rate="0.000123456789012345", rate="0.000123456789012345")
    instrument = futures_instrument(instrument_funding=fund, mark="61234.5")
    position = futures_position(contracts=7, stop="55000")
    snap = snapshot((instrument,), futures_positions=(position,))
    p = params()
    trace = Trace()
    risk = total_risk(snap, value_account(snap, p, LIMITS, trace), p, trace)
    projected = risk.positions[0].funding
    assert len(str(projected.value_exact).split(".")[1]) > 18
    assert projected.value >= projected.value_exact
    assert projected.value - projected.value_exact < D("1E-18")
    assert any(event.reason == "f_proy" for event in trace.roundings)
    canonicalize(to_record(risk))


def test_the_sizing_record_names_the_governing_table_and_keeps_the_cap_roundings() -> None:
    other = RiskTierTable(table_id="xbt-2", tiers=TIERS.tiers)
    instrument = futures_instrument()
    metadata = instrument.metadata
    assert isinstance(metadata, FuturesMetadata)
    first = _entry(snapshot((instrument,)))
    second = _entry(
        snapshot(
            (
                instrument.model_copy(
                    update={"metadata": metadata.model_copy(update={"risk_tiers": other})}
                ),
            )
        )
    )
    assert first.risk_tiers_id == "xbt-1" and second.risk_tiers_id == "xbt-2"
    assert to_record(first) != to_record(second)
    odd = instrument.model_copy(
        update={"metadata": metadata.model_copy(update={"lot_size": 3, "max_order_qty": 10})}
    )
    capped = _entry(snapshot((odd,)))
    assert capped.quantity == D("9")
    assert any(
        r.reason == "cota.n4" and r.exact == "10" and r.result == D("9") for r in capped.roundings
    )


def test_the_public_arithmetic_does_not_depend_on_the_caller_context() -> None:
    fund = funding(rate="0.000123456789012345")
    instrument = futures_instrument(instrument_funding=fund)
    metadata = instrument.metadata
    assert isinstance(metadata, FuturesMetadata)
    position = futures_position(contracts=7)
    results = []
    for precision in (3, 28, 60, 80):
        with localcontext(Context(prec=precision)):
            results.append(
                (
                    funding_mod.q95(fund, AT, timedelta(days=30)),
                    funding_mod.cap_abs(metadata),
                    depth(spot_instrument(), "asks"),
                    futures_value(position, D("0.001234567"), D("61234.56789")),
                )
            )
    assert all(result == results[0] for result in results)
    assert results[0][0] == D("0.000123456789012345")


@pytest.mark.parametrize("instrument_factory", [spot_instrument, futures_instrument])
def test_an_invalid_book_gives_no_entry_but_positions_keep_their_floor(instrument_factory) -> None:
    instrument = instrument_factory(instrument_book=Book(valid=False))
    symbol, stop = ("ETH-USDT", "2940") if instrument.market == "SPOT" else ("XBTUSDTM", "59100")
    result = _entry(snapshot((instrument,)), symbol=symbol, stop=stop)
    assert result.quantity is None
    assert result.limiting == ("profundidad_o_datos",) or result.reason == "por_debajo_del_minimo"
    assert depth(instrument, "asks") == 0 and depth(instrument, "bids") == 0


def test_dust_is_valued_only_with_its_own_pair() -> None:
    wrong = Dust(asset="ETH", symbol="BTC-USDT", q_dust=D("0.00001"), dust_cost=D("0.03"))
    btc = spot_instrument(symbol="BTC-USDT", bid="60000", ask="60000.1")
    with pytest.raises(SnapshotError, match="dust of ETH valued with BTC-USDT"):
        build_snapshot(
            at=AT,
            account=Account(cash_free=D("1"), deficit=D("0")),
            instruments=(btc,),
            dust=(wrong,),
            health=healthy(),
        )
    right = Dust(asset="BTC", symbol="BTC-USDT", q_dust=D("0.00001"), dust_cost=D("0.6"))
    snapshot((btc,), dust=(right,))


def test_records_keep_map_keys_and_instants_round_trip() -> None:
    nineteen = D("10000.0000000000000000011")
    record = to_record({"references": {"e0_exact": nineteen, "at": AT}, "amount": D("1.5")})
    assert record["references"]["e0_exact"] == "10000.0000000000000000011"
    assert from_rfc3339(record["references"]["at"]) == AT
    assert record["amount"] == "1.5"
    canonicalize(record)
