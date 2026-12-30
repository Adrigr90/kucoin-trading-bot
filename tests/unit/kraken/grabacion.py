"""The recorder of Kraken through simulated time, against ``Plaza``: what it is told by the
WebSocket goes in at its instant, and each step of its clock runs as in the service."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from kbot.kraken.almacen import Almacen
from kbot.kraken.grabador import Corriente, GrabadorKraken
from kbot.kraken.traductor import nombre
from kbot.kucoin.ws import ConnectionPacer
from kbot.market.timeutil import MINUTE, floor_to
from tests.unit.kraken.kraken_falso import T0, Kraken
from tests.unit.kraken.plaza import Plaza, S, libro

TARDA = timedelta(milliseconds=40)  # from Kraken's instant to its reading


class Reloj:
    def __init__(self, plaza: Plaza) -> None:
        self.plaza = plaza

    def now(self) -> datetime:
        return self.plaza.ahora


class CorrienteMuda(Corriente):
    """Without a network: the tests give it what it receives."""

    async def run(self, stop: asyncio.Event) -> None:
        await stop.wait()


class Grabacion:
    def __init__(self, plaza: Plaza, sink: Almacen, *, cada: int = 5, previos: int = 0) -> None:
        self.plaza, self.sink, self.cada = plaza, sink, cada
        rest: Any = plaza
        self.recorder = GrabadorKraken(
            sink,
            rest=rest,
            reloj=lambda: (plaza.ahora - T0).total_seconds() + plaza.gastado,
            dias_previos=previos,
        )
        self.libros: dict[str, Kraken] = {}
        self.perdidas: set[int] = set()  # the numbers of the trades that never arrive
        self.conectada = False

    @property
    def simbolos(self) -> list[str]:
        assert self.recorder.core is not None
        return [s.symbol for s in self.recorder.core.specs]

    @property
    def corriente(self) -> Corriente:
        found = self.recorder._corriente
        assert found is not None
        return found

    async def arranca(self) -> None:
        self.recorder._clock = Reloj(self.plaza)
        await self.recorder.startup(self.plaza.ahora)
        self.recorder._streams = self.recorder._open_streams(ConnectionPacer())
        self.conecta()

    def conecta(self) -> None:
        self.corriente.estado("connected", self.plaza.ahora, "")
        self.libros.clear()
        self.conectada = True
        self._snapshots()

    def corta(self, desde: datetime) -> None:
        self.corriente.estado("disconnected", desde, "ConnectionClosed: of the test")
        self.conectada = False

    def _snapshots(self) -> None:
        assert self.recorder.core is not None
        now = self.plaza.ahora
        for spec in self.recorder.core.specs:
            if spec.symbol not in self.libros:
                book = libro(nombre(spec.symbol), 100 if spec.l50 else 10)
                self.libros[spec.symbol] = book
                self.corriente.recibe(
                    book.snapshot((now - T0) // timedelta(microseconds=1) * 1000), now
                )

    def _mensajes(self, desde: datetime, hasta: datetime) -> list[tuple[datetime, dict[str, Any]]]:
        """What is read in (desde, hasta], in order."""
        found: list[tuple[datetime, int, dict[str, Any]]] = []
        for symbol in self.simbolos:
            minute = floor_to(desde - TARDA, MINUTE)
            while minute <= hasta:
                for ns, message in self.plaza.mensajes(nombre(symbol), minute, self.cada):
                    read = T0 + timedelta(microseconds=ns // 1000) + TARDA
                    lost = message["channel"] == "trade" and (
                        int(message["data"][0]["trade_id"]) in self.perdidas
                    )
                    if desde < read <= hasta and not lost:
                        found.append((read, ns, message))
                minute += MINUTE
        return [(read, message) for read, _, message in sorted(found, key=lambda x: x[:2])]

    async def avanza(self, hasta: datetime, paso: float = 5.0) -> None:
        while self.plaza.ahora < hasta:
            before = self.plaza.ahora
            now = min(before + timedelta(seconds=paso), hasta)
            if self.conectada:
                for read, message in self._mensajes(before, now):
                    self.plaza.ahora = read
                    self.corriente.recibe(message, read)
                self.plaza.ahora = now
                self._mueve_libros(now)
                self.recorder._on_control("FUTURES", now)
            self.plaza.ahora = now
            await self.recorder.step(now)
            if self.conectada and set(self.simbolos) != set(self.libros):
                self.corriente.estado("subscribed", now, "")
                self.libros = {k: b for k, b in self.libros.items() if k in self.simbolos}
                self._snapshots()

    def _mueve_libros(self, now: datetime) -> None:
        ns = (now - T0) // timedelta(microseconds=1) * 1000
        turn = ns // S
        for symbol, book in self.libros.items():
            if symbol in self.simbolos:
                self.corriente.recibe(
                    book.cambia(
                        ns, turn % 2 == 0, 9_999 if turn % 2 == 0 else 10_002, 1 + turn % 7
                    ),
                    now,
                )
        self.corriente.pulso(now)

    async def para(self) -> None:
        for stream in self.recorder._streams:
            stream.stop.set()
        await asyncio.gather(*(s.task for s in self.recorder._streams))
        await self.recorder._record_stop(self.plaza.ahora, self.plaza.ahora)
        await self.recorder._close_rest()
