"""KS7: the fee of Kraken, from its public tables (02 §7.12.6): what cannot be read, or what the
tables do not agree on, is no fee."""

from __future__ import annotations

import copy
import gzip
import json
from collections.abc import Callable
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from kbot.capa.captura import (
    CONTRACTS,
    INDEX,
    KRAKEN_CONTRACTS,
    KRAKEN_FEES,
    TICKERS,
    VIP_TABLE,
    CapturaNoValida,
    identidades,
    kraken_taker_rate,
)
from kbot.kraken.referencia import instrumento, perpetuos
from tests.unit.capa.test_captura import capture as de_kucoin
from tests.unit.capa.test_captura import indexed

pytestmark = pytest.mark.regla("KS7")

REAL: dict[str, Any] = json.loads(
    (Path(__file__).parents[2] / "fixtures/kraken/feeschedules_2026-12-29.json").read_text("utf-8")
)
PRO = "Linear Multi-Collateral Rebate Fees"
Tablas = dict[str, dict[str, Any]]


def check(good: bool, what: str) -> None:
    assert good, f"KS7 | {what}"


def tablas(change: Callable[[Tablas], object] = lambda _tables: None) -> bytes:
    """The real answer, with a change in its tables, by their name."""
    said = copy.deepcopy(REAL)
    by_name = {t["name"]: t for t in said["feeSchedules"]}
    change(by_name)
    return json.dumps({**said, "feeSchedules": list(by_name.values())}).encode()


def contratos(*symbols: str) -> bytes:
    return json.dumps(
        {"result": "success", "instruments": [{"symbol": s} for s in symbols]}
    ).encode()


def refused(read: Callable[[], object], what: str) -> None:
    try:
        found = read()
    except CapturaNoValida:
        return
    check(False, f"{what}: read as {found}")


def test_the_real_tables_say_five_hundredths() -> None:
    check(kraken_taker_rate(tablas()) == D("0.0005"), "0.05 is not read as 0.0005")
    files = indexed({KRAKEN_FEES: tablas(), KRAKEN_CONTRACTS: contratos("PF_XBTUSD", "PF_ETHUSD")})
    found = identidades(files)
    expected = {("FUTURES", s): "0.0005" for s in ("PFXBTUSD", "PFETHUSD")}
    check(found == expected, f"the identities: {found}")


def test_the_fee_is_of_the_symbols_that_the_recorder_keeps() -> None:
    """With the real contracts: with any other name, no contract would ever have a fee."""
    path = Path(__file__).parents[2] / "fixtures/kraken/rest_2026-12-27.json.gz"
    with gzip.open(path, "rt", encoding="utf-8") as file:
        answer = json.load(file, parse_float=str, parse_int=str)["instruments"]
    kept = {
        row.symbol
        for symbol, contract in perpetuos(answer["instruments"]).items()
        if (row := instrumento(symbol, contract)) is not None
    }
    files = indexed({KRAKEN_FEES: tablas(), KRAKEN_CONTRACTS: json.dumps(answer).encode()})
    found = {symbol for _, symbol in identidades(files)}
    check(len(kept) > 10 and kept <= found, f"without a fee: {sorted(kept - found)}")


def test_only_the_perpetuals_have_it_and_one_that_comes_twice_has_none() -> None:
    given = contratos("PF_XBTUSD", "FF_XBTUSD_270326", "PI_XBTUSD", "PF_ETHUSD", "PF_ETHUSD")
    found = identidades(indexed({KRAKEN_FEES: tablas(), KRAKEN_CONTRACTS: given}))
    check(set(found) == {("FUTURES", "PFXBTUSD")}, f"with a fee: {sorted(found)}")


def _first(name: str, field: str, value: Any) -> Callable[[Tablas], object]:
    return lambda t: t[name]["tiers"][0].update({field: value})


@pytest.mark.parametrize(
    ("what", "change"),
    [
        ("another taker in one table", _first(PRO, "takerFee", 0.06)),
        ("another maker in one table", _first(PRO, "makerFee", 0.01)),
        ("a fee that is no number", _first(PRO, "takerFee", "gratis")),
        ("a negative fee", _first(PRO, "takerFee", -0.05)),
        ("a first row with a volume", _first(PRO, "usdVolume", 1.0)),
        ("two rows without volume", lambda t: t[PRO]["tiers"][1].update(usdVolume=0)),
        ("a table without rows", lambda t: t[PRO].update(tiers=[])),
        ("no linear table", lambda t: [t.pop(n) for n in list(t) if "Linear" in n]),
        (
            "only the tables of the simple app",
            lambda t: [t.pop(n) for n in list(t) if "Consumer" not in n],
        ),
        ("a new linear table that costs more", lambda t: t.update(x=_otra("New Linear Fees"))),
    ],
)
def test_what_the_tables_do_not_say_alike_is_no_fee(
    what: str, change: Callable[[Tablas], object]
) -> None:
    files = indexed({KRAKEN_FEES: tablas(change), KRAKEN_CONTRACTS: contratos("PF_XBTUSD")})
    refused(lambda: identidades(files), what)


def _otra(name: str) -> dict[str, Any]:
    return {
        "uid": "x",
        "name": name,
        "tiers": [{"makerFee": 0.02, "takerFee": 0.1, "usdVolume": 0}],
    }


@pytest.mark.parametrize(
    "change",
    [
        lambda t: t.update(x=_otra("Consumer Another Linear Fees")),
        lambda t: t.update(x=_otra("Inverse Fees")),
        lambda t: t[PRO]["tiers"][1].update(takerFee=9),
    ],
)
def test_the_other_tables_and_the_other_rows_do_not_count(
    change: Callable[[Tablas], object],
) -> None:
    try:
        rate = kraken_taker_rate(tablas(change))
    except CapturaNoValida as error:
        check(False, f"no fee, because of a table that does not count: {error}")
    check(rate == D("0.0005"), f"the fee: {rate}")


@pytest.mark.parametrize("name", [KRAKEN_FEES, KRAKEN_CONTRACTS])
def test_an_answer_that_is_missing_changed_or_an_error_is_no_capture(name: str) -> None:
    whole = {KRAKEN_FEES: tablas(), KRAKEN_CONTRACTS: contratos("PF_XBTUSD")}
    without = {n: body for n, body in whole.items() if n != name}
    changed = {**indexed(whole), name: whole[name] + b" "}
    error = indexed({**whole, name: b'{"result": "error", "error": "apiLimitExceeded"}'})
    shapeless = indexed({**whole, name: b'{"result": "success"}'})
    for what, files in (
        ("missing", indexed(without)),
        ("changed", changed),
        ("an error", error),
        ("without its list", shapeless),
    ):
        refused(lambda files=files: identidades(files), f"{name} {what}")  # type: ignore[misc]


def test_each_exchange_reads_its_own_answers() -> None:
    kucoin = de_kucoin()
    check(set(kucoin) >= {VIP_TABLE, TICKERS, CONTRACTS, INDEX}, "the capture of KuCoin")
    check(("FUTURES", "XBTUSDTM") in identidades(kucoin), "KuCoin's is read as before")
