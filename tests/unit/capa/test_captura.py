"""The fee identities of a capture (02 §7.5.9, F5E5-11)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from kbot.capa.captura import CONTRACTS, INDEX, TICKERS, VIP_TABLE, CapturaNoValida, identidades

pytestmark = pytest.mark.regla("R13")

ROW = "<tr><td>VIP 0</td><td>0.1%/0.1%</td><td>0.2%/0.2%</td><td>0.3%/{c}%</td><td>x</td></tr>"
PAGE = (
    "<table><tr><th>Level</th><th>Spot Class A Maker/Taker</th><th>Spot Class B Maker/Taker</th>"
    f"<th>Spot Class C Maker/Taker</th><th>x</th></tr>{ROW}</table>"
)
BTC = ("SPOT", "BTC-USDT")
XBT = ("FUTURES", "XBTUSDTM")
PAIR = {"symbol": "BTC-USDT", "feeCategory": "classA", "takerFeeCoefficient": "1.00"}
TICKER = {"symbol": "BTC-USDT", "takerFeeRate": "0.001", "takerCoefficient": "1"}
CONTRACT = {"symbol": "XBTUSDTM", "takerFeeRate": 0.0006}


def answer(data: Any) -> bytes:
    return json.dumps({"code": "200000", "data": data}).encode()


def indexed(files: dict[str, bytes]) -> dict[str, bytes]:
    """The capture of ``files``, with an index of its own: one that they bring is left out."""
    files = {name: body for name, body in files.items() if name != INDEX}
    entries = [
        {
            "archivo": name,
            "url": f"https://example/{name}",
            "recibido": "2026-12-22T22:18:00+00:00",
            "sha256": hashlib.sha256(body).hexdigest(),
        }
        for name, body in files.items()
    ]
    return {**files, INDEX: json.dumps({"respuestas": entries}).encode()}


def capture(
    *, pairs: Any = (PAIR,), tickers: Any = (TICKER,), contracts: Any = (CONTRACT,), c: str = "0.3"
) -> dict[str, bytes]:
    return indexed(
        {
            VIP_TABLE: PAGE.format(c=c).encode(),
            TICKERS: answer({"ticker": list(tickers)}),
            CONTRACTS: answer(list(contracts)),
            "instrumento_spot_BTC-USDT.json": answer({"list": list(pairs)}),
        }
    )


def test_the_identity_carries_every_field_that_decides_the_fee() -> None:
    assert identidades(capture()) == {BTC: "classA|1|1|0.001|0.001", XBT: "0.0006"}


@pytest.mark.parametrize(
    "changed",
    [
        capture(pairs=[{**PAIR, "feeCategory": "classB"}]),
        capture(pairs=[{**PAIR, "takerFeeCoefficient": "1.0000001"}]),
        capture(tickers=[{**TICKER, "takerCoefficient": "0.9999999"}]),
        capture(tickers=[{**TICKER, "takerFeeRate": "0.0010000001"}]),
        capture(pairs=[{**PAIR, "feeCategory": "classC"}], c="0.4"),
    ],
)
def test_one_field_alone_is_another_identity(changed: dict[str, bytes]) -> None:
    found = identidades(changed)
    assert found[BTC] != identidades(capture())[BTC]
    assert found[XBT] == "0.0006"


def test_the_vip_rate_of_the_class_counts_with_the_same_pair() -> None:
    pair = [{**PAIR, "feeCategory": "classC"}]
    assert identidades(capture(pairs=pair))[BTC] != identidades(capture(pairs=pair, c="0.4"))[BTC]


def test_other_zeros_are_not_another_identity() -> None:
    same = capture(
        pairs=[{**PAIR, "takerFeeCoefficient": "1"}],
        tickers=[{**TICKER, "takerFeeRate": "0.00100", "takerCoefficient": "1.000"}],
        contracts=[{**CONTRACT, "takerFeeRate": "0.00060"}],
    )
    assert identidades(same) == identidades(capture())
    assert identidades(capture(contracts=[{**CONTRACT, "takerFeeRate": 0}]))[XBT] == "0"


@pytest.mark.parametrize(
    "broken",
    [
        capture(pairs=[{**PAIR, "feeCategory": "classD"}]),
        capture(pairs=[{**PAIR, "takerFeeCoefficient": None}]),
        capture(pairs=[PAIR, PAIR]),
        capture(tickers=[]),
        capture(tickers=[{**TICKER, "takerFeeRate": "-1"}]),
        capture(tickers=[TICKER, TICKER]),
    ],
)
def test_a_pair_that_does_not_read_stays_out_alone(broken: dict[str, bytes]) -> None:
    assert identidades(broken) == {XBT: "0.0006"}


@pytest.mark.parametrize("rate", [None, "NaN", -0.1])
def test_a_contract_that_does_not_read_stays_out_alone(rate: object) -> None:
    found = identidades(capture(contracts=[{**CONTRACT, "takerFeeRate": rate}]))
    assert set(found) == {BTC}


def test_a_capture_that_is_not_whole_gives_nothing() -> None:
    whole = capture()
    for name in (VIP_TABLE, TICKERS, CONTRACTS):
        rest = {k: v for k, v in whole.items() if k not in (name, INDEX)}
        with pytest.raises(CapturaNoValida, match="faltan"):
            identidades(indexed(rest))
    twice = PAGE.replace(ROW, ROW + ROW).format(c="0.3").encode()
    for bad, why in (
        ({k: v for k, v in whole.items() if k != INDEX}, f"falta {INDEX}"),
        ({**whole, TICKERS: whole[TICKERS] + b" "}, "no es el archivo capturado"),
        ({**whole, INDEX: b"{}"}, "sin su forma"),
        ({**whole, INDEX: b"\xff"}, "sin su forma"),
        (indexed({**whole, TICKERS: b'{"code": "400100"}'}), "no es una respuesta correcta"),
        (indexed({**whole, TICKERS: answer({"ticker": [{}]})}), "sin su forma"),
        (indexed({**whole, CONTRACTS: answer(None)}), "sin su forma"),
        (indexed({**whole, VIP_TABLE: b"<html></html>"}), "una sola cabecera"),
        (indexed({**whole, VIP_TABLE: twice}), "tiene 2 filas"),
    ):
        with pytest.raises(CapturaNoValida, match=why):
            identidades(bad)
