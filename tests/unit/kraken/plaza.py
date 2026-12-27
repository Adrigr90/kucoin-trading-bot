"""A whole Kraken of the tests: the trades, the marks, the index and the rates of its contracts,
told by REST and by the WebSocket, and always the same ones.

Written apart from ``kbot.kraken``: what the recorder keeps is compared with what this says, and
not with what the recorder would say."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from kbot.kraken.rest import KrakenError, Respuesta
from tests.unit.kraken.kraken_falso import T0, Kraken, cantidad, hora, operacion, precio

S = 10**9
MINUTO, HORA = timedelta(minutes=1), timedelta(hours=1)
EPOCA = datetime(1970, 1, 1, tzinfo=UTC)
POR_MINUTO = (2, 3, 0, 1)  # the trades of each minute, in turns


def ms(at: datetime) -> int:
    return (at - EPOCA) // timedelta(milliseconds=1)


@dataclass(frozen=True)
class Op:
    trade_id: int
    ns: int  # since T0
    ticks: int
    pasos: int
    lado: str

    @property
    def at(self) -> datetime:
        """The instant that Kraken says, to the microsecond, as it is kept."""
        return T0 + timedelta(microseconds=self.ns // 1000)


@dataclass(frozen=True)
class Vela:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    turnover: Decimal


def _dinero(ticks: int) -> Decimal:
    return Decimal(precio(ticks))


@dataclass
class Plaza:
    """``ahora`` is its clock: it tells nothing that has not happened yet."""

    nombres: list[str]
    ahora: datetime = T0
    volumen: dict[str, int] = field(default_factory=dict)  # of 24 h, by contract
    falla: Callable[[str, str | None], bool] = lambda _ruta, _symbol: False
    peticiones: list[tuple[str, str | None, dict[str, Any]]] = field(default_factory=list)
    sin_mark: set[tuple[str, datetime]] = field(default_factory=set)  # one second is missing
    sin_index: set[tuple[str, datetime]] = field(default_factory=set)
    sin_tasa: set[tuple[str, datetime]] = field(default_factory=set)
    filas: dict[str, dict[str, Any]] = field(default_factory=dict)  # of ``instruments``, changed
    sin_operacion: set[int] = field(default_factory=set)  # trades that the history lacks
    pagina: int = 1000
    tarda: float = 0.0  # each answer, in seconds
    gastado: float = 0.0
    limitador: Any = field(
        default_factory=lambda: SimpleNamespace(blocked_until=float("-inf"), room=lambda: 5.0)
    )
    cerrada: bool = False

    # --- what happens ------------------------------------------------------------------------

    def operaciones(self, name: str, minuto: datetime) -> list[Op]:
        k = (minuto - T0) // MINUTO
        first = sum(POR_MINUTO) * (k // 4) + sum(POR_MINUTO[: k % 4]) + 1_000_000
        shift = self.nombres.index(name)
        return [
            Op(
                first + j,
                (k * 60 + 5 + 17 * min(j, 1)) * S + 123_456_789,  # the last two of three, at once
                10_000 + (k * 7 + j * 5 + shift) % 13 - 6,
                1 + (k + j + shift) % 5,
                "buy" if (k + j) % 2 else "sell",
            )
            for j in range(POR_MINUTO[k % 4])
        ]

    def cierre(self, name: str, minuto: datetime) -> int:
        """The price, in ticks, of the last trade before the end of a minute."""
        while not self.operaciones(name, minuto):
            minuto -= MINUTO
        return self.operaciones(name, minuto)[-1].ticks

    def vela(self, name: str, minuto: datetime) -> Vela:
        opens = self.cierre(name, minuto - MINUTO)
        trades = self.operaciones(name, minuto)
        prices = [opens, *(t.ticks for t in trades)]
        return Vela(
            _dinero(opens),
            _dinero(max(prices)),
            _dinero(min(prices)),
            _dinero(prices[-1]),
            sum((Decimal(t.pasos) / 10 for t in trades), Decimal(0)),
            sum((_dinero(t.ticks) * t.pasos / 10 for t in trades), Decimal(0)),
        )

    def mark(self, name: str, segundo: int) -> tuple[int, int]:
        """Its instant in ns and its price in ticks, in a second since T0."""
        return (
            segundo * S + 7_123_456 + segundo % 5 * 1_000_000,
            10_000 + (segundo * 3 + self.nombres.index(name)) % 17 - 8,
        )

    def tasa(self, name: str, at: datetime) -> Decimal:
        k = (at - EPOCA) // HORA + self.nombres.index(name)
        return Decimal(k % 199 - 99).scaleb(-8)

    # --- by REST -----------------------------------------------------------------------------

    def contrato(self, name: str) -> dict[str, Any]:
        base = name.removeprefix("PF_").removesuffix("USD")
        row = {
            "symbol": name,
            "type": "flexible_futures",
            "tickSize": "0.01",
            "contractSize": "1",
            "contractValueTradePrecision": "1",
            "tradeable": True,
            "suspended": False,
            "postOnly": False,
            "platformsPermitted": ["europa", "gb"],
            "base": base,
            "quote": "USD",
            "category": "Layer 1",
            "marginSchedules": {
                "europa": {
                    "retail": [
                        {
                            "numNonContractUnits": "0",
                            "initialMargin": "0.1",
                            "maintenanceMargin": "0.05",
                        },
                        {
                            "numNonContractUnits": "500000",
                            "initialMargin": "0.2",
                            "maintenanceMargin": "0.1",
                        },
                    ]
                }
            },
        }
        return row | self.filas.get(name, {})

    def _datos(self, ruta: str, symbol: str | None, params: dict[str, Any]) -> dict[str, Any]:
        if ruta == "instruments":
            return {"result": "success", "instruments": [self.contrato(n) for n in self.nombres]}
        if ruta == "tickers":
            return {
                "result": "success",
                "tickers": [
                    {
                        "symbol": n,
                        "volumeQuote": str(self.volumen.get(n, 1_000_000 - i)),
                        "bid": "100.00",
                        "ask": "100.01",
                        "suspended": False,
                    }
                    for i, n in enumerate(self.nombres)
                ],
            }
        if ruta == "funding":
            name = params["symbol"]
            last = (self.ahora - EPOCA) // HORA
            hours = [EPOCA + HORA * k for k in range(last - 200, last + 1)]
            return {
                "result": "success",
                "rates": [
                    {
                        "timestamp": f"{h:%Y-%m-%dT%H:00:00Z}",
                        "fundingRate": "0.5",
                        "relativeFundingRate": format(self.tasa(name, h), "f"),
                    }
                    for h in hours
                    if (name, h) not in self.sin_tasa
                ],
            }
        assert symbol is not None
        if ruta.startswith("velas."):
            return {"candles": self._velas(ruta, symbol, params), "more_candles": False}
        return self._historia(ruta, symbol, params)

    def _velas(self, ruta: str, name: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        minute = EPOCA + timedelta(seconds=params["from"])
        while minute <= min(EPOCA + timedelta(seconds=params["to"]), self.ahora):
            v = self.vela(name, minute)
            values = {"open": v.open, "high": v.high, "low": v.low, "close": v.close}
            volume = v.volume
            if ruta == "velas.spot":
                values = {k: x + Decimal("0.0305") for k, x in values.items()}
                volume = Decimal(0)
            if ruta != "velas.spot" or (name, minute) not in self.sin_index:
                rows.append(
                    {"time": str(ms(minute)), "volume": str(volume)}
                    | {k: str(x) for k, x in values.items()}
                )
            minute += MINUTO
        return rows

    def _historia(self, ruta: str, name: str, params: dict[str, Any]) -> dict[str, Any]:
        since, before = params["since"], min(params["before"], ms(self.ahora) + 1)
        rows: list[tuple[int, dict[str, Any]]] = []
        if ruta == "precios":
            start = (since - ms(T0)) // 1000
            for second in range(start, (before - ms(T0)) // 1000 + 1):
                ns, ticks = self.mark(name, second)
                minute = T0 + MINUTO * (second // 60)
                if second % 60 == 30 and (name, minute) in self.sin_mark:
                    continue
                at = ms(T0) + ns // 1_000_000
                rows.append((at, {"MarkPriceChanged": {"price": precio(ticks)}}))
        else:
            minute = EPOCA + timedelta(minutes=since // 60_000)
            while ms(minute) < before:
                for op in self.operaciones(name, minute):
                    if op.trade_id in self.sin_operacion:
                        continue
                    at = ms(T0) + op.ns // 1_000_000
                    trade = {
                        "uid": f"u{op.trade_id}",
                        "timestamp": str(at),
                        "price": precio(op.ticks),
                        "quantity": cantidad(op.pasos),
                    }
                    rows.append((at, {"Execution": {"execution": trade}}))
                minute += MINUTO
        rows = [r for r in rows if since < r[0] < before]
        first = int(params.get("continuationToken", "0"))
        page = rows[first : first + self.pagina]
        answer: dict[str, Any] = {
            "elements": [{"uid": f"e{at}", "timestamp": str(at), "event": e} for at, e in page]
        }
        if first + self.pagina < len(rows):
            answer["continuationToken"] = str(first + self.pagina)
        return answer

    async def pide(
        self,
        ruta: str,
        *,
        symbol: str | None = None,
        params: dict[str, Any] | None = None,
        intentos: int | None = None,
    ) -> Respuesta:
        self.peticiones.append((ruta, symbol, dict(params or {})))
        if self.tarda:
            began = asyncio.get_running_loop().time()
            try:
                await asyncio.sleep(self.tarda)
            finally:  # also if whoever asked does not wait any more
                self.gastado += asyncio.get_running_loop().time() - began
        if self.falla(ruta, symbol or (params or {}).get("symbol")):
            raise KrakenError(ruta, 503, "of the test")
        return Respuesta(ruta, "", self._datos(ruta, symbol, dict(params or {})), self.ahora, "")

    async def aclose(self) -> None:
        self.cerrada = True

    # --- by the WebSocket --------------------------------------------------------------------

    def ticker(self, name: str, segundo: int) -> dict[str, Any]:
        ns, ticks = self.mark(name, segundo)
        at = T0 + timedelta(seconds=segundo)
        hour = EPOCA + HORA * ((at - EPOCA) // HORA)
        row = {
            "symbol": name,
            "mark": precio(ticks),
            "timestamp": hora(ns),
            "relative_funding_rate": format(self.tasa(name, hour), "f"),
            "relative_funding_rate_prediction": format(self.tasa(name, hour + HORA), "f"),
            "next_funding_rate_time": f"{hour + HORA:%Y-%m-%dT%H:%M:%SZ}",
        }
        return {"channel": "ticker", "type": "update", "data": [row]}

    def mensajes(self, name: str, minuto: datetime, cada: int = 5) -> Iterator[tuple[int, Any]]:
        """What the connection gives of a contract in a minute, with its instant in ns: a mark
        and a change of the book every ``cada`` seconds, and each trade. The first one of a book
        is its snapshot, which the caller asks for (``libro``)."""
        k = (minuto - T0) // MINUTO
        found: list[tuple[int, Any]] = []
        for second in range(k * 60, k * 60 + 60, cada):
            found.append((self.mark(name, second)[0], self.ticker(name, second)))
        for op in self.operaciones(name, minuto):
            message = operacion(op.trade_id, op.ns, op.ticks, op.pasos, op.lado, name)
            found.append((op.ns, message))
        yield from sorted(found, key=lambda x: x[0])


def libro(name: str, profundidad: int, niveles: int = 60) -> Kraken:
    """The book of a contract, with as many levels on each side."""
    kraken = Kraken(profundidad, name)
    for i in range(niveles):
        kraken.libro.bids[10_000 - i] = 5 + i
        kraken.libro.asks[10_001 + i] = 7 + i
    return kraken
