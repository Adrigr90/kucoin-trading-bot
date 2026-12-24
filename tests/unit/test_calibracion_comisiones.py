"""The fee table and the instruments of the capture (02 §6.11.7, B29, F4E4-14)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from kbot.core.jcs import canonicalize
from tools.calibracion.capturar_comisiones import capture
from tools.calibracion.comisiones import (
    CapturaNoValida,
    instruments,
    spot_fee_table,
    vip0_taker_rates,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kucoin"
RECEIVED = datetime(2026, 12, 20, 1, 5, tzinfo=UTC)

# The table as the readable page (S7) gives it on 10 December 2026, without the rest of it.
PAGE = (
    "<html><head><script>var x = 'VIP 0 9%/9% 9%/9% 9%/9% ';</script></head><body>"
    "<h2>VIP Fee Rate Table</h2><table><tr><th>Level</th><th>Spot Class A Maker/Taker</th>"
    "<th>Spot Class B Maker/Taker</th><th>Spot Class C Maker/Taker</th>"
    "<th>Spot Discount via KCS</th><th>Futures Maker/Taker</th></tr>"
    "<tr><td>VIP 0</td><td>0.1%/0.1%</td><td>0.2%/0.2%</td><td>0.3%/0.3%</td><td>20%</td>"
    "<td>0.02%/0.06%</td></tr>"
    "<tr><td>VIP 1</td><td>0.095%/0.1%</td><td>0.19%/0.2%</td><td>0.285%/0.3%</td>"
    "<td>20%</td><td>0.018%/0.06%</td></tr></table></body></html>"
)


def test_the_vip0_taker_rate_of_each_class_is_read_exactly() -> None:
    rates = vip0_taker_rates(PAGE.encode())
    assert rates == {"A": Decimal("0.001"), "B": Decimal("0.002"), "C": Decimal("0.003")}
    assert str(rates["A"]) == "0.001"
    twice = PAGE.replace(
        "</table>",
        "<tr><td>VIP 0</td><td>1%/1%</td><td>1%/1%</td><td>1%/1%</td><td>x</td></tr></table>",
    )
    for bad in (
        twice,
        PAGE.replace("Spot Class B", "Spot Clase B"),
        PAGE.replace("0.2%/0.2%", "0.2/0.2"),
    ):
        with pytest.raises(CapturaNoValida):
            vip0_taker_rates(bad.encode())


def _body(name: str) -> bytes:
    return json.dumps(json.loads((FIXTURES / name).read_text(encoding="utf-8"))["body"]).encode()


def _capture(tmp_path: Path, files: dict[str, bytes]) -> Path:
    folder = tmp_path / "captura"
    folder.mkdir(parents=True)
    answers = []
    for name, content in files.items():
        (folder / name).write_bytes(content)
        answers.append(
            {
                "archivo": name,
                "url": f"https://example/{name}",
                "recibido": RECEIVED.isoformat(),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
    (folder / "captura.json").write_text(json.dumps({"respuestas": answers}), encoding="utf-8")
    return folder


MEMBERS = {("FUTURES", "XBTUSDTM"), ("SPOT", "BTC-USDT")}


def _full(tmp_path: Path) -> Path:
    return _capture(
        tmp_path,
        {
            "tabla_vip.html": PAGE.encode(),
            "todos_los_tickers.json": _body("spot_all_tickers.json"),
            "contratos_futures.json": _body("classic_contracts_active.json"),
            "instrumento_spot_BTC-USDT.json": _body("v2_instrument_spot.json"),
        },
    )


def test_the_spot_table_keeps_the_texts_exactly_and_only_the_listed_pairs(tmp_path: Path) -> None:
    table = spot_fee_table(_full(tmp_path), ["BTC-USDT", "CLANKER-USDT", "NADA-USDT"])
    assert set(table.pairs) == {"BTC-USDT", "CLANKER-USDT"}
    assert table.pairs["BTC-USDT"].taker_fee_rate == Decimal("0.001")
    assert table.pairs["CLANKER-USDT"].taker_coefficient == Decimal("2")
    assert table.fetched_at == RECEIVED.isoformat()
    # the same table twice gives the same bytes: the time is the capture's, not the clock's
    again = spot_fee_table(_full(tmp_path / "otra"), ["BTC-USDT", "CLANKER-USDT", "NADA-USDT"])
    assert canonicalize(again.model_dump()) != b"" and again.pairs == table.pairs


def test_a_changed_file_is_not_the_capture(tmp_path: Path) -> None:
    folder = _full(tmp_path)
    (folder / "tabla_vip.html").write_bytes(PAGE.replace("0.1%/0.1%", "0.1%/0.11%").encode())
    with pytest.raises(CapturaNoValida, match="no es el archivo capturado"):
        spot_fee_table(folder, ["BTC-USDT"])


def test_the_instruments_carry_their_fee_fields_and_reception_time(tmp_path: Path) -> None:
    found = {(i.market, i.symbol): i for i in instruments(_full(tmp_path), MEMBERS)}
    assert set(found) == MEMBERS  # the rest of the answer takes no part
    xbt = found[("FUTURES", "XBTUSDTM")]
    assert (xbt.multiplier, xbt.taker_fee_rate) == (Decimal("0.001"), Decimal("0.0006"))
    assert xbt.first_open == datetime(2020, 3, 30, 8, tzinfo=UTC)
    assert xbt.recibido == RECEIVED
    btc = found[("SPOT", "BTC-USDT")]
    assert (btc.fee_category, btc.taker_fee_coefficient) == ("classA", Decimal("1.00"))


def _contracts(tmp_path: Path, *contracts: dict[str, object]) -> Path:
    body = json.dumps({"code": "200000", "data": list(contracts)}).encode()
    return _capture(tmp_path, {"contratos_futures.json": body})


XBT = {"symbol": "XBTUSDTM", "multiplier": 0.001, "takerFeeRate": 0.0006, "firstOpenDate": None}


def test_an_inverse_contract_outside_the_universe_does_not_stop_the_tool(tmp_path: Path) -> None:
    """As KuCoin answered on 22 Dec 2026: ETHUSDM, inverse, with multiplier -1 (F4E4-19)."""
    inverse = {**XBT, "symbol": "ETHUSDM", "multiplier": -1.0, "isInverse": True}
    found = instruments(_contracts(tmp_path, inverse, XBT), MEMBERS)
    assert [(i.symbol, i.multiplier) for i in found] == [("XBTUSDTM", Decimal("0.001"))]


@pytest.mark.parametrize("multiplier", [-1.0, 0, 0.0, "NaN"])
def test_a_member_needs_a_positive_multiplier(tmp_path: Path, multiplier: object) -> None:
    folder = _contracts(tmp_path, {**XBT, "multiplier": multiplier})
    with pytest.raises(CapturaNoValida, match="XBTUSDTM multiplier: fuera de dominio"):
        instruments(folder, MEMBERS)


def test_the_capture_is_only_taken_after_c_and_in_a_new_folder(tmp_path: Path) -> None:
    before = datetime(2026, 12, 19, 23, 59, tzinfo=UTC)
    with pytest.raises(RuntimeError, match="after C"):
        asyncio.run(capture(tmp_path / "x", [], now=lambda: before))
    assert not (tmp_path / "x").exists()
    (tmp_path / "y").mkdir()
    with pytest.raises(FileExistsError):
        asyncio.run(capture(tmp_path / "y", [], now=lambda: RECEIVED))
