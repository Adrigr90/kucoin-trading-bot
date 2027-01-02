"""A Kraken whose prices each test sets, and the tomas that the capture would have kept of it. Who
writes here is not the capture: ``test_toma`` checks that both leave the same."""

from __future__ import annotations

import gzip
import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from kbot.core.clock import to_rfc3339
from kbot.sombra import captura

F, C = captura.FUTUROS, captura.CONTADO
API, VELAS = f"{F}/derivatives/api/v3", f"{F}/api/charts/v1"
EUROPA = [{"numNonContractUnits": 0, "initialMargin": 0.1, "maintenanceMargin": 0.05}]
DIA, HORA, MINUTO = timedelta(days=1), timedelta(hours=1), timedelta(minutes=1)


def utc(*partes: int) -> datetime:
    return datetime(*partes, tzinfo=UTC)


def a_las_cero(dia: date) -> datetime:
    return datetime(dia.year, dia.month, dia.day, tzinfo=UTC)


class Mundo:
    """What Kraken would answer now. Everything can be changed between two tomas."""

    def __init__(self, raiz: Path):
        self.raiz = raiz
        self.contratos: dict[str, dict[str, Any]] = {}  # as /instruments says them
        self.tickers: dict[str, dict[str, Any]] = {}
        self.libros: dict[str, tuple[list[Any], list[Any]]] = {}  # bids and asks; «XBT» is spot
        self.velas: dict[str, dict[date, tuple[Any, Any, Any]]] = {}  # opens, closes, volume
        self.minutos: dict[str, dict[datetime, tuple[Any, Any]]] = {}  # lowest and highest
        self.calla: set[str] = set()  # what is not answered: a piece of the address
        self.entre: timedelta = timedelta(seconds=0.4)  # from one question to the next
        self.por_pagina = 10**9  # daily candles in an answer
        self.tomas: list[dict[str, Any]] = []

    # What there is.

    def perpetuo(self, simbolo: str, precio: Any, **mas: Any) -> None:
        """One of the portfolio, with a book that has room for everything."""
        self.contratos[simbolo] = {
            "symbol": simbolo, "tradeable": True, "contractSize": 1,
            "contractValueTradePrecision": 4, "category": "Layer 1",
            "platformsPermitted": ["europa"], "marginSchedules": {"europa": {"retail": EUROPA}},
        } | mas  # fmt: skip
        self.tickers[simbolo] = {
            "symbol": simbolo, "tag": "perpetual", "fundingRate": 0, "suspended": False,
            "postOnly": False,
        }  # fmt: skip
        self.velas.setdefault(simbolo, {})
        self.pon(simbolo, precio)

    def trimestral(self, moneda: str, vence: date, precio: Any, **mas: Any) -> str:
        simbolo = f"FF_{moneda}USD_{vence:%y%m%d}"
        self.perpetuo(simbolo, precio, lastTradingTime=f"{vence}T08:00:00Z", **mas)
        del self.velas[simbolo]
        self.tickers[simbolo] |= {"tag": "quarter"}
        return simbolo

    def contado(self, moneda: str, precio: Any, **mas: Any) -> None:
        """The book of spot and the index of everything that has that coin."""
        self.libros[moneda] = libro(precio, **mas)
        for simbolo, t in self.tickers.items():
            if simbolo.startswith((f"PF_{moneda}USD", f"FF_{moneda}USD")):
                t["indexPrice"] = precio

    def pon(self, simbolo: str, precio: Any, **mas: Any) -> None:
        """Its mark and its book, around the same price."""
        self.tickers[simbolo]["markPrice"] = precio
        self.tickers[simbolo].setdefault("indexPrice", precio)
        self.libros[simbolo] = libro(precio, **mas)

    def retira(self, simbolo: str) -> None:
        for d in (self.contratos, self.tickers, self.libros, self.velas):
            d.pop(simbolo, None)

    # What it answers.

    def responde(self, url: str) -> tuple[int, Any]:
        if any(x in url for x in self.calla):
            return 500, {"result": "error", "error": "no"}
        partes = urlsplit(url)
        pide = {k: v[0] for k, v in parse_qs(partes.query).items()}
        camino = partes.path
        if camino.endswith("/tickers"):
            return 200, {"result": "success", "tickers": list(self.tickers.values())}
        if camino.endswith("/instruments"):
            return 200, {"result": "success", "instruments": list(self.contratos.values())}
        if camino.endswith("/feeschedules"):
            return 200, {"result": "success", "feeSchedules": []}
        if camino.endswith("/orderbook"):
            compras, ventas = self.libros.get(pide["symbol"], ([], []))
            return 200, {"result": "success", "orderBook": {"bids": compras, "asks": ventas}}
        if camino.endswith("/Depth"):
            moneda = pide["pair"][:3]
            compras, ventas = self.libros.get(moneda, ([], []))
            lados = {"bids": [[*x, 0] for x in compras], "asks": [[*x, 0] for x in ventas]}
            return 200, {"error": [], "result": {f"X{moneda}ZUSD": lados}}
        serie, simbolo, paso = camino.split("/")[-3:]
        desde = datetime.fromtimestamp(int(pide["from"]), UTC)
        hasta = datetime.fromtimestamp(int(pide.get("to", 2**33)), UTC)
        if (serie, paso) == ("trade", "1d"):
            velas = [
                (a_las_cero(d), {"open": str(a), "close": str(c), "volume": str(v)})
                for d, (a, c, v) in sorted(self.velas.get(simbolo, {}).items())
            ]
            tope = self.por_pagina
        else:
            tope = 10**9
            velas = [
                (t, {"low": str(a), "high": str(b)})
                for t, (a, b) in sorted(self.minutos.get(simbolo[3:6], {}).items())
            ]
        suyas = [{"time": int(t.timestamp()) * 1000} | v for t, v in velas if desde <= t <= hasta]
        return 200, {"candles": suyas[:tope], "more_candles": len(suyas) > tope}

    # What the capture keeps.

    def horaria(self, hora: datetime, tarde: timedelta = timedelta()) -> dict[str, Any]:
        """The one of an hour, or that of 08:20."""
        empezada = hora + timedelta(seconds=40) + tarde
        return self._guarda("horaria", empezada, self._de_la_hora(empezada))

    def diaria(self, dia: date, tarde: timedelta = timedelta()) -> dict[str, Any]:
        empezada = a_las_cero(dia) + timedelta(minutes=3, seconds=40) + tarde
        return self._guarda("diaria", empezada, self._del_dia(empezada))

    def _de_la_hora(self, t: datetime) -> Iterator[str]:
        yield f"{API}/tickers"
        suyos = {m: captura.con_fecha({"tickers": list(self.tickers.values())}, m)
                 for m in captura.MONEDAS}  # fmt: skip
        for moneda, contratos in suyos.items():
            yield f"{C}/0/public/Depth?pair={moneda}USD&count=500"
            yield from map(captura.libro, contratos)
        desde, hasta = (int(x.timestamp()) for x in captura.minutos_de_entrega(t))
        for simbolo in (s for contratos in suyos.values() for s in contratos):
            yield f"{VELAS}/spot/{simbolo}/1m?from={desde}&to={hasta}"

    def _del_dia(self, t: datetime) -> Iterator[str]:
        yield f"{API}/instruments"
        yield f"{API}/feeschedules"
        todos = captura.perpetuos({"instruments": list(self.contratos.values())})
        desde = int((a_las_cero(t.date()) - captura.DIAS * DIA).timestamp())
        for simbolo in todos:
            yield f"{VELAS}/trade/{simbolo}/1d?from={desde}"
        yield f"{API}/tickers"
        yield from map(captura.libro, todos)

    def _guarda(self, clase: str, empezada: datetime, urls: Iterator[str]) -> dict[str, Any]:
        lineas = [{"toma": clase, "version": captura.VERSION, "empezada": to_rfc3339(empezada)}]
        t = empezada
        for url in urls:
            if url.endswith("/tickers") and clase == "diaria":
                t += timedelta(seconds=captura.ESPERA)
            codigo, dicho = self.responde(url)
            lineas.append({
                "url": url, "pedida": to_rfc3339(t), "recibida": to_rfc3339(t + self.entre / 2),
                "codigo": codigo, "fecha": "hoy", "cuerpo": json.dumps(dicho, default=str),
            })  # fmt: skip
            t += self.entre
        lineas.append({"acabada": to_rfc3339(t), "fin": "entera"})
        cuerpo = b"".join((json.dumps(x, ensure_ascii=False) + "\n").encode() for x in lineas)
        linea = escribe(self.raiz, clase, empezada, cuerpo)
        self.tomas.append(linea)
        return linea


def escribe(raiz: Path, fuente: str, empezada: datetime, cuerpo: bytes) -> dict[str, Any]:
    """A file and its line, as the capture leaves them."""
    carpeta = raiz / f"{empezada:%Y-%m-%d}"
    carpeta.mkdir(parents=True, exist_ok=True)
    huella = hashlib.sha256(cuerpo).hexdigest()
    linea = {"fuente": fuente, "empezada": to_rfc3339(empezada), "sha256": huella,
             "archivo": f"{fuente}_{huella}.gz"}  # fmt: skip
    (carpeta / linea["archivo"]).write_bytes(gzip.compress(cuerpo, 1, mtime=0))
    with (carpeta / "indice.jsonl").open("ab") as f:
        f.write((json.dumps(linea) + "\n").encode())
    return linea


def libro(medio: Any, ancho: Any = "0.0002", hondo: Any = 10**9) -> tuple[list[Any], list[Any]]:
    """One price at each side, ``ancho`` apart between the two, for so many dollars."""
    medio, ancho = Decimal(str(medio)), Decimal(str(ancho))
    compra, venta = medio * (1 - ancho / 2), medio * (1 + ancho / 2)
    return [[compra, Decimal(hondo) / medio]], [[venta, Decimal(hondo) / medio]]
