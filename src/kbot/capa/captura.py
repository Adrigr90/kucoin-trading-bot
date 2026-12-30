"""The capture of the fees (``02`` §6.11.7 and §7.5.9): its reader and the fee identities.

The capture is a set of official answers kept as they came, by name, with an index that gives
the SHA-256 of each one. This module reads it from its bytes, without folders, network or clock:
the calibration (``tools/calibracion/comisiones.py``) and the F5 use the same reader.

**The fee identity of a pair** is everything that decides its fee, exact from its text: in Spot,
its class, its ``takerFeeCoefficient``, its ``takerCoefficient``, its basic ``takerFeeRate`` and
the VIP 0 rate of its class; in Futures, its ``takerFeeRate``. Two equal numbers written with
other zeros are the same identity.

**Kraken's fee** (§7.12.6) is not of a contract but of a table, and nobody says which one an
account has: every linear table but those of the simple app («Consumer») must begin with the same
fees, and the taker's is the identity of every perpetual. If they differ, there is no capture."""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from kbot.core.decimal import accounting
from kbot.kraken.traductor import simbolo
from kbot.risk.costs import FEE_CLASSES

INDEX: Final = "captura.json"
VIP_TABLE: Final = "tabla_vip.html"
TICKERS: Final = "todos_los_tickers.json"
CONTRACTS: Final = "contratos_futures.json"
SPOT_PREFIX: Final = "instrumento_spot_"
KRAKEN_FEES: Final = "tablas_kraken.json"
KRAKEN_CONTRACTS: Final = "contratos_kraken.json"
FEE_PAGE: Final = "https://www.kucoin.com/support/48142946141635"  # the VIP table
HEADER: Final = "Level Spot Class A Maker/Taker Spot Class B Maker/Taker Spot Class C Maker/Taker"
_PCT = r"(\d+(?:\.\d+)?)%"
_ROW = re.compile(rf"VIP 0 {_PCT}/{_PCT} {_PCT}/{_PCT} {_PCT}/{_PCT} ")

_SIDES: Final = ("makerFee", "takerFee")

Archivos = Mapping[str, bytes]
Par = tuple[str, str]  # (market, symbol)


class CapturaNoValida(Exception):
    """The capture does not give what it is read for: nothing is guessed."""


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


def index(files: Archivos) -> dict[str, Respuesta]:
    """The answers of a capture, checked against their SHA-256."""
    if INDEX not in files:
        raise CapturaNoValida(f"falta {INDEX}")
    out = {}
    for entry in json.loads(files[INDEX].decode("utf-8"))["respuestas"]:
        name = entry["archivo"]
        if name not in files or hashlib.sha256(files[name]).hexdigest() != entry["sha256"]:
            raise CapturaNoValida(f"{name}: no es el archivo capturado")
        out[name] = Respuesta(
            name, entry["url"], datetime.fromisoformat(entry["recibido"]), entry["sha256"]
        )
    return out


def data(files: Archivos, name: str) -> Any:
    """The ``data`` of one answer of KuCoin, its numbers as ``Decimal`` from their text."""
    body = json.loads(files[name].decode("utf-8"), parse_float=Decimal)
    if not isinstance(body, dict) or body.get("code") != "200000":
        raise CapturaNoValida(f"{name}: no es una respuesta correcta de KuCoin")
    return body["data"]


def decimal(value: object, what: str) -> Decimal:
    if not isinstance(value, str):
        raise CapturaNoValida(f"{what}: no es un número en texto: {value!r}")
    try:
        number = Decimal(value)
    except ArithmeticError as error:
        raise CapturaNoValida(f"{what}: no es un número: {value!r}") from error
    if not number.is_finite() or number < 0:
        raise CapturaNoValida(f"{what}: fuera de dominio: {value!r}")
    return number


def _plain(number: Decimal) -> str:
    """The number in full, without the zeros that do not count and without rounding it."""
    text = f"{number:f}"
    return (text.rstrip("0").rstrip(".") if "." in text else text) or "0"


def _spot_identity(
    pair: Mapping[str, Any], ticker: Mapping[str, Any], rates: Mapping[str, Decimal]
) -> str:
    category = pair.get("feeCategory")
    if category not in FEE_CLASSES:
        raise CapturaNoValida(f"clase desconocida: {category!r}")
    parts = (
        decimal(pair.get("takerFeeCoefficient"), "takerFeeCoefficient"),
        decimal(ticker.get("takerCoefficient"), "takerCoefficient"),
        decimal(ticker.get("takerFeeRate"), "takerFeeRate"),
        rates[FEE_CLASSES[category]],
    )
    return "|".join((category, *map(_plain, parts)))


def identidades(files: Archivos) -> dict[Par, str]:
    """The fee identity of every pair that the capture gives whole.

    A capture that is not the one of its index, or without its table, its tickers or its
    contracts, gives nothing (``CapturaNoValida``). A pair with a missing, unreadable or repeated
    field stays out alone: it has no fee, and the rest go on."""
    try:
        answers = index(files)
        if KRAKEN_FEES in answers:
            return _de_kraken(files, answers)
        if missing := {VIP_TABLE, TICKERS, CONTRACTS} - set(answers):
            raise CapturaNoValida(f"faltan en la captura: {', '.join(sorted(missing))}")
        rates = vip0_taker_rates(files[VIP_TABLE])
        tickers = _by_symbol(data(files, TICKERS)["ticker"])
        contracts = _by_symbol(data(files, CONTRACTS))
        pairs = _by_symbol(
            [
                pair
                for name in sorted(answers)
                if name.startswith(SPOT_PREFIX)
                for pair in data(files, name)["list"]
            ]
        )
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise CapturaNoValida(f"una respuesta sin su forma: {error!r}") from error
    out: dict[Par, str] = {}
    for symbol, pair in pairs.items():
        ticker = tickers.get(symbol)
        if pair is None or ticker is None:
            continue
        try:
            out[("SPOT", symbol)] = _spot_identity(pair, ticker, rates)
        except CapturaNoValida:
            continue
    for symbol, contract in contracts.items():
        if contract is None:
            continue
        try:
            rate = decimal(str(contract.get("takerFeeRate")), "takerFeeRate")
        except CapturaNoValida:
            continue
        out[("FUTURES", symbol)] = _plain(rate)
    return out


def _de_kraken(files: Archivos, answers: Mapping[str, Respuesta]) -> dict[Par, str]:
    if KRAKEN_CONTRACTS not in answers:
        raise CapturaNoValida(f"falta en la captura: {KRAKEN_CONTRACTS}")
    rate = _plain(kraken_taker_rate(files[KRAKEN_FEES]))
    contracts = _by_symbol(_answer(files[KRAKEN_CONTRACTS], "instruments"))
    # by our symbol, which is the one of the contracts that the recorder keeps
    return {
        ("FUTURES", symbol): rate
        for name, contract in contracts.items()
        if contract is not None and (symbol := simbolo(name)) is not None
    }


def kraken_taker_rate(page: bytes) -> Decimal:
    """What a taker pays in Kraken Pro with no volume, exact: 0.05 is 0.0005."""
    found = set()
    for table in _answer(page, "feeSchedules"):
        name = table["name"]
        if "Linear" not in name or "Consumer" in name:
            continue
        first, *rest = table["tiers"]
        volumes = [decimal(str(tier["usdVolume"]), f"{name}: usdVolume") for tier in (first, *rest)]
        if volumes[0] != 0 or 0 in volumes[1:]:
            raise CapturaNoValida(f"{name}: su primera fila no es la única sin volumen")
        found.add(tuple(decimal(str(first[side]), f"{name}: {side}") for side in _SIDES))
    if len(found) != 1:
        raise CapturaNoValida(f"las tablas lineales de Kraken dan {len(found)} comisiones, no una")
    _, taker = found.pop()
    with accounting():  # whatever the context of the caller (F5K2-06)
        return taker.scaleb(-2)


def _answer(page: bytes, name: str) -> list[Mapping[str, Any]]:
    body = json.loads(page.decode("utf-8"), parse_float=Decimal)
    if not isinstance(body, dict) or body.get("result") != "success":
        raise CapturaNoValida(f"{name}: no es una respuesta correcta de Kraken")
    found: list[Mapping[str, Any]] = body[name]
    return found


def _by_symbol(items: list[Mapping[str, Any]]) -> dict[str, Mapping[str, Any] | None]:
    """Each symbol with its item; ``None`` if it comes twice."""
    out: dict[str, Mapping[str, Any] | None] = {}
    for item in items:
        symbol = item["symbol"]
        out[symbol] = None if symbol in out else item
    return out
