"""The fee table and the instruments of the capture (``02`` §6.11.7, B29, F4E4-01, -02, -14).

The capture keeps the official answers as they came; this module reads them, without network
and without the clock, into the exact values of the set:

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

import hashlib
import html
import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from kbot.risk.params import PairFee, SpotFeeTable

INDEX: Final = "captura.json"
FEE_PAGE: Final = "https://www.kucoin.com/support/48142946141635"
HEADER: Final = "Level Spot Class A Maker/Taker Spot Class B Maker/Taker Spot Class C Maker/Taker"
_PCT = r"(\d+(?:\.\d+)?)%"
_ROW = re.compile(rf"VIP 0 {_PCT}/{_PCT} {_PCT}/{_PCT} {_PCT}/{_PCT} ")


class CapturaNoValida(Exception):
    """The capture does not give what the calibration needs: it stops, nothing is guessed."""


def _text(page: bytes) -> str:
    text = page.decode("utf-8")
    text = re.sub(r"<script\b.*?</script>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<style\b.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text))


def vip0_taker_rates(page: bytes) -> dict[str, Decimal]:
    """The VIP 0 taker rate of each Spot class, exact: «0.1%» is 0.001."""
    text = _text(page)
    if text.count(HEADER) != 1:
        raise CapturaNoValida("la tabla VIP no tiene una sola cabecera de las clases de Spot")
    rows = _ROW.findall(text[text.index(HEADER) :])
    if len(rows) != 1:
        raise CapturaNoValida(f"la tabla VIP tiene {len(rows)} filas «VIP 0», no una")
    takers = rows[0][1::2]
    return {
        name: Decimal(f"{value}E-2") for name, value in zip(("A", "B", "C"), takers, strict=True)
    }


@dataclass(frozen=True)
class Respuesta:
    archivo: str
    url: str
    recibido: datetime
    sha256: str


def index(folder: Path) -> dict[str, Respuesta]:
    """The answers of a capture, checked against their SHA-256."""
    entries = json.loads((folder / INDEX).read_text(encoding="utf-8"))
    out = {}
    for entry in entries["respuestas"]:
        path = folder / entry["archivo"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise CapturaNoValida(f"{entry['archivo']}: no es el archivo capturado")
        out[entry["archivo"]] = Respuesta(
            entry["archivo"],
            entry["url"],
            datetime.fromisoformat(entry["recibido"]),
            entry["sha256"],
        )
    return out


def _data(folder: Path, name: str) -> Any:
    body = json.loads((folder / name).read_text(encoding="utf-8"), parse_float=Decimal)
    if not isinstance(body, dict) or body.get("code") != "200000":
        raise CapturaNoValida(f"{name}: no es una respuesta correcta de KuCoin")
    return body["data"]


def _decimal(value: object, what: str) -> Decimal:
    if not isinstance(value, str):
        raise CapturaNoValida(f"{what}: no es un número en texto: {value!r}")
    try:
        number = Decimal(value)
    except ArithmeticError as error:
        raise CapturaNoValida(f"{what}: no es un número: {value!r}") from error
    if not number.is_finite() or number < 0:
        raise CapturaNoValida(f"{what}: fuera de dominio: {value!r}")
    return number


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
                taker_fee_rate=_decimal(ticker.get("takerFeeRate"), f"{symbol} takerFeeRate"),
                taker_coefficient=_decimal(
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


def instruments(folder: Path, members: Collection[tuple[str, str]]) -> list[Instrumento]:
    """The Futures contracts and the Spot pairs of ``members`` in the capture, with their
    reception time.

    KuCoin answers with every active contract, also the inverse ones, whose ``multiplier`` is
    -1 (F4E4-19). What is not of the universe is skipped before reading its fields: it takes
    no part in the calibration. In a member, a multiplier that is not positive stops the tool."""
    out = []
    for name, answer in sorted(index(folder).items()):
        if name == "contratos_futures.json":
            for contract in _data(folder, name):
                symbol = contract["symbol"]
                if ("FUTURES", symbol) not in members:
                    continue
                multiplier = _decimal(str(contract["multiplier"]), f"{symbol} multiplier")
                if multiplier == 0:
                    raise CapturaNoValida(f"{symbol} multiplier: fuera de dominio: 0")
                opened = contract.get("firstOpenDate")
                out.append(
                    Instrumento(
                        "FUTURES",
                        symbol,
                        answer.recibido,
                        multiplier,
                        first_open=None
                        if opened is None
                        else datetime.fromtimestamp(int(opened) / 1000, UTC),
                        taker_fee_rate=_decimal(
                            str(contract["takerFeeRate"]), f"{symbol} takerFeeRate"
                        ),
                    )
                )
        elif name.startswith("instrumento_spot_"):
            data = _data(folder, name)
            for pair in data["list"]:
                if ("SPOT", pair["symbol"]) not in members:
                    continue
                out.append(
                    Instrumento(
                        "SPOT",
                        pair["symbol"],
                        answer.recibido,
                        Decimal(1),
                        fee_category=pair.get("feeCategory"),
                        taker_fee_coefficient=_decimal(
                            pair.get("takerFeeCoefficient"), f"{pair['symbol']} takerFeeCoefficient"
                        ),
                    )
                )
    return out
