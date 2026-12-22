"""The fee table and the instruments of the capture (``02`` §6.11.7, B29, F4E4-01, -02, -14).

The capture keeps the official answers as they came; this module reads them, without network
and without the clock, into the exact values of the set. The reader of the answers is the one of
the F5 (``kbot.capa.captura``):

* **The VIP 0 taker rate of the classes A, B and C** from the readable VIP table (S7): the row
  «VIP 0» under the header of the three Spot classes. Anything else, a second row, a missing
  class or a rate that does not read, stops the calibration: no fee is guessed.
* **Per pair,** the basic ``takerFeeRate`` and the ``takerCoefficient`` of «Get All Tickers»
  (S8), as ``Decimal`` from their text, never rounded.
* **The instruments:** the class and ``takerFeeCoefficient`` of each Spot pair, and the
  ``takerFeeRate``, ``multiplier`` and ``firstOpenDate`` of each Futures contract, with the
  reception time of their answer (§6.11.3, F4E4-05).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from kbot.capa import captura
from kbot.capa.captura import INDEX, CapturaNoValida, Respuesta, decimal, vip0_taker_rates
from kbot.risk.params import PairFee, SpotFeeTable

FEE_PAGE: Final = "https://www.kucoin.com/support/48142946141635"


def files(folder: Path) -> dict[str, bytes]:
    """The bytes of the capture kept in ``folder``: its index and the answers it names."""
    body = (folder / INDEX).read_bytes()
    names = [entry["archivo"] for entry in json.loads(body)["respuestas"]]
    return {INDEX: body} | {name: (folder / name).read_bytes() for name in names}


def index(folder: Path) -> dict[str, Respuesta]:
    """The answers of a capture, checked against their SHA-256."""
    return captura.index(files(folder))


def _data(folder: Path, name: str) -> Any:
    return captura.data({name: (folder / name).read_bytes()}, name)


def spot_fee_table(folder: Path, symbols: list[str]) -> SpotFeeTable:
    """The table of §6.9.5 for the Spot pairs ``symbols``, with the capture's own time.

    A pair that «Get All Tickers» does not list stays out of ``pairs``: it has no fee, and the
    library rejects its entries (``comision_no_verificada``)."""
    answers = index(folder)
    page = answers.get("tabla_vip.html")
    tickers = answers.get("todos_los_tickers.json")
    if page is None or tickers is None:
        raise CapturaNoValida("faltan la tabla VIP o «Get All Tickers» en la captura")
    rates = vip0_taker_rates((folder / page.archivo).read_bytes())
    listed: dict[str, PairFee] = {}
    for ticker in _data(folder, tickers.archivo)["ticker"]:
        symbol = ticker.get("symbol")
        if symbol in symbols:
            if symbol in listed:
                raise CapturaNoValida(f"«Get All Tickers» repite {symbol}")
            listed[symbol] = PairFee(
                taker_fee_rate=decimal(ticker.get("takerFeeRate"), f"{symbol} takerFeeRate"),
                taker_coefficient=decimal(
                    ticker.get("takerCoefficient"), f"{symbol} takerCoefficient"
                ),
            )
    return SpotFeeTable(
        source=f"{page.url} y {tickers.url}",
        fetched_at=max(page.recibido, tickers.recibido).astimezone(UTC).isoformat(),
        class_rates=rates,  # type: ignore[arg-type]
        pairs=dict(sorted(listed.items())),
    )


@dataclass(frozen=True)
class Instrumento:
    """What the capture says of one instrument at its reception time."""

    market: str
    symbol: str
    recibido: datetime
    multiplier: Decimal
    first_open: datetime | None = None
    fee_category: str | None = None
    taker_fee_coefficient: Decimal | None = None
    taker_fee_rate: Decimal | None = None


def instruments(folder: Path) -> list[Instrumento]:
    """The Futures contracts and the Spot pairs of the capture, with their reception time."""
    out = []
    for name, answer in sorted(index(folder).items()):
        if name == "contratos_futures.json":
            for contract in _data(folder, name):
                opened = contract.get("firstOpenDate")
                out.append(
                    Instrumento(
                        "FUTURES",
                        contract["symbol"],
                        answer.recibido,
                        decimal(str(contract["multiplier"]), f"{contract['symbol']} multiplier"),
                        first_open=None
                        if opened is None
                        else datetime.fromtimestamp(int(opened) / 1000, UTC),
                        taker_fee_rate=decimal(
                            str(contract["takerFeeRate"]), f"{contract['symbol']} takerFeeRate"
                        ),
                    )
                )
        elif name.startswith("instrumento_spot_"):
            data = _data(folder, name)
            for pair in data["list"]:
                out.append(
                    Instrumento(
                        "SPOT",
                        pair["symbol"],
                        answer.recibido,
                        Decimal(1),
                        fee_category=pair.get("feeCategory"),
                        taker_fee_coefficient=decimal(
                            pair.get("takerFeeCoefficient"), f"{pair['symbol']} takerFeeCoefficient"
                        ),
                    )
                )
    return out
