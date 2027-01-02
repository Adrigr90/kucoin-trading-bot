"""What a toma of the capture says (``02`` §12.9.4), for who reads it. It decides nothing.

**A toma counts if it began on time** (§12.9.8): up to five minutes after its hour. One that was
started by hand at another time is not of any hour, and nobody reads it. Of two of the same hour,
the first one.

**What is not good is not there:** an answer that failed, a refusal, a book that is empty or
crossed, a number that is not one. Whoever asks for it gets None, and has to say what it does."""

from __future__ import annotations

import gzip
import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import cached_property
from pathlib import Path
from typing import Any, Final

from kbot.sombra.captura import CON_FECHA, CONTADO, FUTUROS, libro

TARDE: Final = timedelta(minutes=5)
# When each one begins, and the hour it is of.
CADA_HORA: Final = timedelta(seconds=40)
VENTA: Final = timedelta(hours=8, minutes=20, seconds=40)  # the one after an expiry
DIARIA: Final = timedelta(minutes=3, seconds=40)
PARES: Final[Mapping[str, str]] = {"XBT": "XXBTZUSD", "ETH": "XETHZUSD"}

Tramo = tuple[Decimal, Decimal]  # price and quantity


class NoEsUnaToma(Exception):
    """A file that is not what its line says, or that is not a toma."""


def numero(dicho: Any) -> Decimal | None:
    """A finite number, written as a number or as a text."""
    if isinstance(dicho, bool) or not isinstance(dicho, int | str | Decimal):
        return None
    try:
        valor = Decimal(dicho)
    except InvalidOperation:
        return None
    return valor if valor.is_finite() else None


@dataclass(frozen=True)
class Libro:
    """A book that is worth something: with somebody at each side, and not crossed."""

    compras: tuple[Tramo, ...]  # the best first
    ventas: tuple[Tramo, ...]
    pedido: datetime
    recibido: datetime

    @property
    def medio(self) -> Decimal:
        return (self.compras[0][0] + self.ventas[0][0]) / 2


def _libro(compras: Any, ventas: Any, de: Respuesta) -> Libro | None:
    lados: list[tuple[Tramo, ...]] = []
    for lado, al_reves in ((compras, True), (ventas, False)):
        tramos = []
        for tramo in lado if isinstance(lado, list) else []:
            if not isinstance(tramo, list) or len(tramo) < 2:
                return None
            precio, cantidad = numero(tramo[0]), numero(tramo[1])
            if precio is None or cantidad is None or precio <= 0 or cantidad < 0:
                return None
            if cantidad:
                tramos.append((precio, cantidad))
        lados.append(tuple(sorted(tramos, key=lambda t: t[0], reverse=al_reves)))
    if not all(lados) or lados[0][0][0] >= lados[1][0][0]:
        return None
    return Libro(lados[0], lados[1], de.pedida, de.recibida)


@dataclass(frozen=True)
class Vela:
    """The day of a contract. What is not a price above zero is not there."""

    abre: Decimal
    cierra: Decimal
    volumen: Decimal


def dias_de(dicho: Any) -> dict[date, Vela]:
    """Those of an answer with daily candles."""
    return {
        instante.date(): Vela(abre, cierra, volumen)
        for instante, vela in velas_de(dicho)
        if (abre := _precio(vela.get("open"))) is not None
        and (cierra := _precio(vela.get("close"))) is not None
        and (volumen := numero(vela.get("volume"))) is not None
        and volumen >= 0
    }


def velas_de(dicho: Any) -> Iterator[tuple[datetime, Mapping[str, Any]]]:
    """Those of an answer, each with its instant, whatever they say."""
    lista = dicho.get("candles") if isinstance(dicho, dict) else None
    for vela in lista if isinstance(lista, list) else []:
        instante = vela.get("time") if isinstance(vela, dict) else None
        if isinstance(instante, int):
            yield datetime.fromtimestamp(instante / 1000, UTC), vela


@dataclass(frozen=True)
class Respuesta:
    dicho: Any
    pedida: datetime
    recibida: datetime


@dataclass(frozen=True)
class Toma:
    """``de`` is the hour it is of: 01:00 of a day, 08:20, or 00:00 for the daily one."""

    clase: str
    de: datetime
    empezada: datetime
    huella: str
    respuestas: Mapping[str, Respuesta]  # the good ones, by what was asked; the last of each

    def _de(self, url: str) -> Any:
        respuesta = self.respuestas.get(url)
        return None if respuesta is None else respuesta.dicho

    @cached_property
    def tickers(self) -> Mapping[str, Mapping[str, Any]]:
        return por_nombre(self._de(f"{FUTUROS}/derivatives/api/v3/tickers"), "tickers")

    @cached_property
    def instruments(self) -> Mapping[str, Mapping[str, Any]]:
        return por_nombre(self._de(f"{FUTUROS}/derivatives/api/v3/instruments"), "instruments")

    def marca(self, simbolo: str) -> Decimal | None:
        return _precio(self.tickers.get(simbolo, {}).get("markPrice"))

    def tasa(self, simbolo: str) -> Decimal | None:
        """The absolute one of this hour: dollars for each unit."""
        return numero(self.tickers.get(simbolo, {}).get("fundingRate"))

    def indice(self, moneda: str) -> Decimal | None:
        """That of what expires with the quarter, and that of the perpetual if there is none."""
        nombres = [
            s for s in sorted(self.tickers) if (m := CON_FECHA.fullmatch(s)) and m[1] == moneda
        ]
        for nombre in [*nombres, f"PF_{moneda}USD"]:
            precio = _precio(self.tickers.get(nombre, {}).get("indexPrice"))
            if precio is not None:
                return precio
        return None

    def libro(self, simbolo: str) -> Libro | None:
        respuesta = self.respuestas.get(libro(simbolo))
        dicho = respuesta.dicho.get("orderBook") if respuesta else None
        if respuesta is None or not isinstance(dicho, dict):
            return None
        return _libro(dicho.get("bids"), dicho.get("asks"), respuesta)

    def contado(self, moneda: str) -> Libro | None:
        url = f"{CONTADO}/0/public/Depth?pair={moneda}USD&count=500"
        respuesta = self.respuestas.get(url)
        dicho = respuesta.dicho.get("result") if respuesta else None
        dicho = dicho.get(PARES[moneda]) if isinstance(dicho, dict) else None
        if respuesta is None or not isinstance(dicho, dict):
            return None
        return _libro(dicho.get("bids"), dicho.get("asks"), respuesta)

    @cached_property
    def acabada(self) -> datetime:
        """When the last answer came."""
        return max((r.recibida for r in self.respuestas.values()), default=self.empezada)

    @cached_property
    def decidida(self) -> datetime:
        """When everything that decides the orders of a day had come: the contracts and their
        candles. No order looks at a book that was asked for before (SB5)."""
        suyas = [r for _, r in self._series("trade", "1d")]
        contratos = self.respuestas.get(f"{FUTUROS}/derivatives/api/v3/instruments")
        return max((r.recibida for r in [*suyas, contratos] if r), default=self.empezada)

    @cached_property
    def dias(self) -> Mapping[str, Mapping[date, Vela]]:
        """The daily candles of each contract, also the one that is being made."""
        return {
            simbolo: dias_de(respuesta.dicho) for simbolo, respuesta in self._series("trade", "1d")
        }

    def minutos(self, moneda: str) -> Mapping[datetime, tuple[Decimal, Decimal]]:
        """Of the index that the quarters of a coin expire at: the lowest and the highest of each
        minute. It is the same one for all of them."""
        salida: dict[datetime, tuple[Decimal, Decimal]] = {}
        for simbolo, respuesta in self._series("spot", "1m"):
            if not simbolo.startswith(f"FF_{moneda}USD_"):
                continue
            for instante, vela in velas_de(respuesta.dicho):
                menor, mayor = _precio(vela.get("low")), _precio(vela.get("high"))
                if menor is not None and mayor is not None and menor <= mayor:
                    salida.setdefault(instante, (menor, mayor))
        return salida

    def _series(self, serie: str, paso: str) -> Iterator[tuple[str, Respuesta]]:
        antes, despues = f"{FUTUROS}/api/charts/v1/{serie}/", f"/{paso}?"
        for url in sorted(self.respuestas):
            nombre, corte, _ = url.removeprefix(antes).partition(despues)
            if url.startswith(antes) and corte:
                yield nombre, self.respuestas[url]


def _precio(dicho: Any) -> Decimal | None:
    valor = numero(dicho)
    return valor if valor is not None and valor > 0 else None


def por_nombre(dicho: Any, campo: str) -> Mapping[str, Mapping[str, Any]]:
    lista = dicho.get(campo) if isinstance(dicho, dict) else None
    return {
        x["symbol"]: x
        for x in (lista if isinstance(lista, list) else [])
        if isinstance(x, dict) and isinstance(x.get("symbol"), str)
    }


def hora_de(clase: str, empezada: datetime) -> datetime | None:
    """The hour a toma is of, or None if it did not begin on time."""
    dia = empezada.replace(hour=0, minute=0, second=0, microsecond=0)
    if clase == "diaria":
        horas = [(dia, DIARIA)]
    else:
        hora = empezada.replace(minute=0, second=0, microsecond=0)
        horas = [(hora, CADA_HORA), (dia + timedelta(hours=8, minutes=20), CADA_HORA)]
    for hora, despues in horas:
        if timedelta(0) <= empezada - (hora + despues) <= TARDE:
            return hora
    return None


def _constante(nombre: str) -> Any:
    raise ValueError(nombre)


def buena(linea: Mapping[str, Any]) -> Any:
    """What an answer says, or None. Kraken writes its errors with a 200 too."""
    if linea.get("codigo") != 200 or "cuerpo" not in linea:
        return None
    try:
        dicho = json.loads(linea["cuerpo"], parse_float=Decimal, parse_constant=_constante)
    except (ValueError, ArithmeticError, RecursionError):
        return None
    if not isinstance(dicho, dict) or dicho.get("error") or dicho.get("result") == "error":
        return None
    return dicho


def lee(cuerpo: bytes) -> Toma | None:
    """A toma from its bytes, or None if it is not of any hour."""
    try:
        primera, *lineas, _ultima = (json.loads(x) for x in cuerpo.splitlines())
        clase, empezada = primera["toma"], _instante(primera["empezada"])
        respuestas = {
            linea["url"]: Respuesta(dicho, _instante(linea["pedida"]), _instante(linea["recibida"]))
            for linea in lineas
            if (dicho := buena(linea)) is not None
        }
    except (ValueError, KeyError, TypeError) as error:
        raise NoEsUnaToma(type(error).__name__) from None
    de = hora_de(clase, empezada)
    if de is None:
        return None
    return Toma(clase, de, empezada, hashlib.sha256(cuerpo).hexdigest(), respuestas)


def _instante(texto: str) -> datetime:
    instante = datetime.fromisoformat(texto)
    if instante.tzinfo is None:
        raise ValueError("sin zona")
    return instante.astimezone(UTC)


def indice(carpeta: Path) -> list[Mapping[str, Any]]:
    """The lines of every day, by their fingerprint and no other order: whatever the order in which
    the files came, the same ones are read."""
    lineas: dict[str, Mapping[str, Any]] = {}
    for ruta in carpeta.glob("*/indice.jsonl"):
        for texto in ruta.read_bytes().splitlines():
            try:
                linea = json.loads(texto)
                lineas[linea["sha256"]] = linea | {
                    "ruta": ruta.parent / linea["archivo"],
                    "empezada": _instante(linea["empezada"]),
                }
            except (ValueError, KeyError, TypeError):
                continue  # one that a crash cut: its toma is written again, or it is missing
    return [lineas[x] for x in sorted(lineas)]


def tomas(
    carpeta: Path,
    clases: Sequence[str] = ("horaria", "diaria"),
    desde: datetime | None = None,
    hasta: datetime | None = None,
) -> Iterator[Toma]:
    """All that count, by when they began: of those of one hour, the first one. ``desde`` is the
    hour of the first one, and ``hasta`` an instant: only what began before. Each one is read when
    its turn comes, because those of a quarter do not fit in the memory. A file that is not what its
    line says stops everything: it is not a toma that is missing."""
    unas: dict[tuple[str, datetime], Mapping[str, Any]] = {}
    for linea in sorted(indice(carpeta), key=lambda x: (x["empezada"], x["fuente"], x["sha256"])):
        empezada = linea["empezada"]
        de = hora_de(linea["fuente"], empezada) if linea["fuente"] in clases else None
        if de is not None and (desde is None or desde <= de):
            unas.setdefault((linea["fuente"], de), linea)
    for linea in unas.values():
        if hasta is not None and linea["empezada"] >= hasta:
            break
        cuerpo = gzip.decompress(Path(linea["ruta"]).read_bytes())
        if hashlib.sha256(cuerpo).hexdigest() != linea["sha256"]:
            raise NoEsUnaToma(f"{linea['archivo']}: no es lo que dice su línea")
        toma = lee(cuerpo)
        if toma is None or (toma.clase, toma.empezada) != (linea["fuente"], linea["empezada"]):
            raise NoEsUnaToma(f"{linea['archivo']}: su línea dice otra hora")
        yield toma
