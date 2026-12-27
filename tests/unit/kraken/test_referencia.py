"""What Kraken's REST answers say, in the recorder's rows (02 §7.10.6 and §7.10.7)."""

from __future__ import annotations

import gzip
import itertools
from datetime import UTC, datetime, timedelta
from decimal import Context, Inexact, Overflow, Rounded, Subnormal, Underflow, localcontext
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from kbot.kraken.referencia import (
    DatoError,
    VelaRest,
    apalancamiento,
    categorias_nuevas,
    decimales,
    ejecuciones,
    elegible,
    instrumento,
    paso_de_cantidad,
    perpetuos,
    precios,
    tasas,
    tramos,
    turnover,
    universo,
    vela_index,
    vela_mark,
    velas,
)
from kbot.kraken.traductor import lee
from kbot.market.mark_candles import Evidence
from tests.unit.kraken.kraken_falso import T0
from tests.unit.kraken.plaza import Plaza, ms

REAL = Path(__file__).parents[2] / "fixtures" / "kraken" / "rest_2026-12-27.json.gz"
BTC = "PF_XBTUSD"


@pytest.fixture(scope="module")
def real() -> dict[str, Any]:
    """Answers of 27 December 2026, cut."""
    with gzip.open(REAL, "rt", encoding="utf-8") as text:
        found = lee(text.read())
    assert isinstance(found, dict)
    return found


def _fila(**changes: Any) -> dict[str, Any]:
    return Plaza([BTC]).contrato(BTC) | changes


def _ticker(name: str, volume: str = "10", bid: str = "1", ask: str = "2", **more: Any) -> Any:
    return {"symbol": name, "volumeQuote": volume, "bid": bid, "ask": ask} | more


# --- the real answers -------------------------------------------------------------------------


def test_the_real_contracts_and_their_universe(real: dict[str, Any]) -> None:
    known = perpetuos(real["instruments"]["instruments"])
    assert not categorias_nuevas(known)
    found = universo(known, real["tickers"]["tickers"], evaluated_at=T0)
    assert [e.symbol for e in found if e.rank <= 3] == ["PFXBTUSD", "PFETHUSD", "PFSOLUSD"]
    assert not {"PFPAXGUSD", "PFXAUTUSD", "PFUSDTUSD"} & {e.symbol for e in found}
    volumes = [e.quote_volume_24h for e in found]
    assert volumes == sorted(volumes, reverse=True)
    row = instrumento("PFXBTUSD", known["PFXBTUSD"])
    assert row is not None
    assert (row.tick_size, row.quantity_step, row.multiplier, row.trading_status) == (
        D(1),
        D("0.0001"),
        D(1),
        "tradeable",
    )
    tiers = tramos("PFXBTUSD", known["PFXBTUSD"])
    assert tiers is not None
    assert (tiers[0].min_risk_limit, tiers[0].initial_margin, tiers[0].max_leverage) == (
        D(0),
        D("0.1"),
        10,
    )
    assert tiers[-1].max_risk_limit == D("Infinity")


def test_the_real_candles_marks_trades_and_rates(real: dict[str, Any]) -> None:
    candles = velas(real["velas.trade"])
    minute = candles[0].minuto
    trades = ejecuciones(real["ejecuciones"])
    total = turnover(candles[0], trades)
    assert total is not None
    assert candles[0].low <= total / candles[0].volume <= candles[0].high
    mark = vela_mark("PFXBTUSD", minute, precios(real["precios"]))
    assert mark is not None and (mark.samples, mark.evidence) == (60, Evidence.SECONDS)
    index = vela_index("PFXBTUSD", velas(real["velas.spot"])[0])
    assert index.open_time == minute
    assert abs(index.close / mark.close - 1) < D("0.01")
    rates = tasas(real["funding"])
    hours = sorted(rates)
    assert {b - a for a, b in itertools.pairwise(hours)} == {timedelta(hours=1)}


# --- KR10 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"tradeable": False},
        {"tradeable": "true"},
        {"suspended": True},
        {"suspended": None},
        {"type": "futures_inverse"},
        {"quote": "EUR"},
        {"platformsPermitted": ["gb"]},
        {"platformsPermitted": None},
        {"category": "Commodities"},
        {"category": "Quantum"},
        {"category": None},
        {"base": "PAXG"},
        {"base": "XAUT"},
    ],
)
def test_only_a_coin_that_trades_in_europe_can_be_in(change: dict[str, Any]) -> None:
    assert elegible(_fila())
    assert not elegible(_fila(**change))
    assert not universo({"PFXBTUSD": _fila(**change)}, [_ticker(BTC)], evaluated_at=T0)


@pytest.mark.parametrize(
    "ticker",
    [
        _ticker(BTC, volume="0"),
        _ticker(BTC, bid="2"),
        _ticker(BTC, bid="3"),
        _ticker(BTC, suspended=True),
        {"symbol": BTC},
        _ticker("PF_ETHUSD"),
        _ticker("PI_XBTUSD"),
        _ticker(None),  # type: ignore[arg-type]
    ],
)
def test_a_contract_of_which_nothing_is_known_is_out(ticker: Any) -> None:
    contracts = {"PFXBTUSD": _fila()}
    assert len(universo(contracts, [_ticker(BTC)], evaluated_at=T0)) == 1
    assert not universo(contracts, [ticker], evaluated_at=T0)


def test_the_universe_is_the_20_with_most_volume_and_depth_50_for_ten() -> None:
    names = [f"PF_C{k:02d}USD" for k in range(25)]
    contracts = {n.replace("_", ""): _fila(symbol=n) for n in names}
    tickers = [_ticker(n, volume=str(100 + k // 2)) for k, n in enumerate(names)]
    found = universo(contracts, tickers, evaluated_at=T0)
    assert [e.rank for e in found] == list(range(1, 26))
    assert [e.symbol for e in found[:4]] == ["PFC24USD", "PFC22USD", "PFC23USD", "PFC20USD"]
    assert [e.in_universe for e in found] == [True] * 20 + [False] * 5
    assert [e.l50_candidate for e in found] == [True] * 10 + [False] * 15


# --- the contracts ----------------------------------------------------------------------------


def test_the_step_of_a_size_may_be_of_thousands() -> None:
    row = instrumento("PFXBTUSD", _fila(contractValueTradePrecision="-3"))
    assert row is not None and row.quantity_step == 1000
    assert [decimales(D(x)) for x in ("0.01", "0.010", "1", "1E+3", "0.5")] == [2, 2, 0, 0, 1]


@pytest.mark.parametrize(
    "change",
    [
        {"contractSize": "10"},
        {"type": "futures_inverse"},
        {"base": ""},
        {"quote": None},
        {"tickSize": "0"},
        {"tickSize": "-1"},
        {"tickSize": 0.5},
        {"contractValueTradePrecision": "1.5"},
        {"contractValueTradePrecision": "19"},
        {"contractValueTradePrecision": "-10"},
    ],
)
def test_a_contract_that_cannot_be_read_is_none(change: dict[str, Any]) -> None:
    assert instrumento("PFXBTUSD", _fila(**change)) is None


CONTEXTOS = {
    "the usual": Context(prec=28),
    "one digit": Context(prec=1),
    "that of the accounts": Context(prec=100, Emin=-1000, Emax=1000, traps=[Inexact, Rounded]),
    "a narrow one, that refuses to round": Context(
        prec=1, Emin=-1, Emax=1, traps=[Inexact, Rounded, Subnormal, Overflow, Underflow]
    ),
}


@pytest.mark.parametrize("name", CONTEXTOS)
def test_the_numbers_of_a_contract_do_not_depend_on_who_asks(
    name: str, real: dict[str, Any]
) -> None:
    """F5K1-12: the steps, the decimals and the leverages, whole, and the two of the review."""
    contracts = perpetuos(real["instruments"]["instruments"])
    level = {"numNonContractUnits": "0", "initialMargin": "0.15", "maintenanceMargin": "0.10"}
    row = {"marginSchedules": {"europa": {"retail": [level]}}}

    def everything() -> list[Any]:
        rows = [(instrumento(s, row), tramos(s, row)) for s, row in contracts.items()]
        steps = [(decimales(r.tick_size), decimales(r.quantity_step)) for r, _ in rows if r]
        sizes = [paso_de_cantidad({"contractValueTradePrecision": str(k)}) for k in range(-9, 19)]
        places = [decimales(size) for size in sizes]
        return [rows, steps, [str(size) for size in sizes], places, decimales(D("0.25")), times()]

    def times() -> int:
        found = tramos("PFXBTUSD", row)
        assert found is not None
        return found[0].max_leverage

    usual = everything()
    assert usual[2][:1] + usual[2][8:12] == ["1E+9", "1E+1", "1", "0.1", "0.01"]
    assert usual[3:] == [[0] * 9 + list(range(19)), 2, 6]
    with localcontext(CONTEXTOS[name]):
        try:
            found = everything()
        except ArithmeticError as exc:
            raise AssertionError(f"it depends on the context: {exc!r}") from exc
    assert found == usual


@pytest.mark.parametrize(
    ("step", "places"),
    [
        ("0.5", 1),
        ("0.50", 1),
        ("0.0100", 2),
        ("1", 0),
        ("1.000", 0),
        ("10", 0),
        ("1E+3", 0),
        ("1e-05", 5),
        ("2.5E-7", 8),
        ("0", 0),
        ("0.000", 0),
        ("Infinity", 0),
        ("0.1234567890123456789012345678901234567", 37),
    ],
)
def test_the_decimals_of_a_step(step: str, places: int) -> None:
    assert decimales(D(step)) == places


@pytest.mark.parametrize(
    ("initial", "times"),
    [("1", 1), ("0.5", 2), ("0.3", 3), ("0.34", 2), ("0.02", 50), ("0.0200000000000000000001", 49)],
)
def test_the_leverage_is_the_whole_part_of_the_exact_ratio(initial: str, times: int) -> None:
    assert apalancamiento(D(initial)) == times


def test_the_state_of_a_contract() -> None:
    for change, status, trading in (
        ({"suspended": True}, "suspended", False),
        ({"tradeable": False}, "not_tradeable", False),
        ({"postOnly": True}, "post_only", True),
    ):
        row = instrumento("PFXBTUSD", _fila(**change))
        assert row is not None and (row.trading_status, row.is_trading) == (status, trading)


def _margen(*levels: tuple[str, str, str]) -> dict[str, Any]:
    names = ("numNonContractUnits", "initialMargin", "maintenanceMargin")
    rows = [dict(zip(names, level, strict=True)) for level in levels]
    return {"marginSchedules": {"europa": {"retail": rows}}}


@pytest.mark.parametrize(
    "change",
    [
        {"marginSchedules": None},
        {"marginSchedules": {"europa": {"professional": []}}},
        _margen(),
        _margen(("5", "0.1", "0.05")),  # the first one does not begin at 0
        _margen(("0", "0.1", "0.05"), ("0", "0.2", "0.1")),
        _margen(("0", "0.1", "0.1")),
        _margen(("0", "1.1", "0.5")),
        _margen(("0", "x", "0.05")),
        {"marginSchedules": {"europa": {"retail": ["0"]}}},
    ],
)
def test_margins_that_are_not_clear_are_none(change: dict[str, Any]) -> None:
    assert tramos("PFXBTUSD", _fila(**change)) is None


# --- the candles ------------------------------------------------------------------------------


def _vela(**changes: str) -> dict[str, Any]:
    values = {"open": "10", "high": "12", "low": "9", "close": "11", "volume": "3"} | changes
    return {"candles": [{"time": str(ms(T0))} | values]}


@pytest.mark.parametrize(
    "change",
    [
        {"time": str(ms(T0) + 1)},
        {"time": "x"},
        {"high": "10.5"},
        {"low": "10.5"},
        {"volume": "-1"},
        {"close": "0"},
        {"open": "NaN"},
    ],
)
def test_a_candle_that_cannot_be_makes_the_answer_useless(change: dict[str, str]) -> None:
    assert len(velas(_vela())) == 1
    with pytest.raises(DatoError):
        velas(_vela(**change))


def test_an_answer_of_another_form_is_told() -> None:
    for answer in ({}, {"candles": None}, {"candles": [5]}):
        with pytest.raises(DatoError, match="no list"):
            velas(answer)
    with pytest.raises(DatoError, match="MarkPriceChanged"):
        precios({"elements": [{"timestamp": "5", "event": {"Execution": {}}}]})
    with pytest.raises(DatoError, match="without its data"):
        ejecuciones({"elements": [{"timestamp": "5", "event": {"Execution": {"execution": 5}}}]})


# --- the mark (KR7) ---------------------------------------------------------------------------


def _segundos() -> list[tuple[int, D]]:
    return [(ms(T0) + k * 1000 + 7, D(100 + (k * 7) % 13)) for k in range(60)]


def test_a_mark_needs_its_60_seconds_and_one_value_in_each() -> None:
    values = _segundos()
    before, after = (ms(T0) - 1, D(1)), (ms(T0) + 60_000, D(999))
    candle = vela_mark("PFXBTUSD", T0, [after, *reversed(values), before])
    assert candle is not None
    assert (candle.open, candle.high, candle.low, candle.close) == (
        values[0][1], D(112), D(100), values[-1][1],
    )  # fmt: skip
    for k in (30, 0, 59):
        assert vela_mark("PFXBTUSD", T0, values[:k] + values[k + 1 :]) is None
    repeated = [values[1], *values[1:]]
    assert len(repeated) == 60
    assert vela_mark("PFXBTUSD", T0, repeated) is None
    again = [*values, (values[5][0] + 3, values[5][1])]
    assert vela_mark("PFXBTUSD", T0, again) == candle
    other = [*values, (values[5][0] + 3, values[5][1] + 1)]
    assert vela_mark("PFXBTUSD", T0, other) is None


# --- the turnover -----------------------------------------------------------------------------


def test_the_turnover_is_the_sum_of_the_trades_that_make_the_candle() -> None:
    candle = VelaRest(T0, D(10), D(12), D(10), D(12), D("3.5"))
    trades = [
        ("a", ms(T0), D(10), D(2)),
        ("b", ms(T0) + 59_999, D(12), D("1.5")),
        ("before", ms(T0) - 1, D(50), D(50)),
        ("after", ms(T0) + 60_000, D(50), D(50)),
        ("a", ms(T0), D(10), D(2)),  # a page read twice
    ]
    assert turnover(candle, trades) == D(38)
    assert turnover(candle, trades[1:4]) is None
    assert candle.ohlcv(D(38)).turnover == D(38)


# --- the funding ------------------------------------------------------------------------------


def _tasa(at: str, rate: str = "0.00001") -> dict[str, str]:
    return {"timestamp": at, "fundingRate": "0.5", "relativeFundingRate": rate}


def test_the_rate_is_the_relative_one_from_its_hour() -> None:
    found = tasas({"rates": [_tasa("2026-12-27T10:00:00Z", "-0.0000123")]})
    assert found == {datetime(2026, 12, 27, 10, tzinfo=UTC): D("-0.0000123")}


@pytest.mark.parametrize(
    "row",
    [
        _tasa("2026-12-27T10:30:00Z"),
        _tasa("2026-12-27T10:00:01Z"),
        _tasa("2026-12-27T10:00:00"),
        _tasa("2026-12-27T10:00:00Z", "x"),
        {"timestamp": "2026-12-27T10:00:00Z", "fundingRate": "0.5"},
    ],
)
def test_a_rate_that_is_not_of_an_hour_makes_the_answer_useless(row: dict[str, str]) -> None:
    with pytest.raises(DatoError):
        tasas({"rates": [row]})


def test_two_rates_of_an_hour_make_the_answer_useless() -> None:
    row = _tasa("2026-12-27T10:00:00Z")
    with pytest.raises(DatoError):
        tasas({"rates": [row, row | {"relativeFundingRate": "0.5"}]})
