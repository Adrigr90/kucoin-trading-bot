"""The minutes without trades, shown by the list of the last public trades (02 §7.6.4).

A covered minute without a candle and without a trade received may have had one that never came.
KuCoin's public list of the last 100 trades of the instrument is another source: with a trade of
before the minute and one of after its end, and none inside, the minute is credited as without
trades. It is not a proof: it rests on ``lista_sin_saltos``, that a list never leaves out one of
the middle. So the answer is kept whole, and a trade of the minute that appears later undoes it.

**The one of after is needed.** The list may come late at its recent end, so that nothing of the
minute is in it says nothing until a later trade is.

**The requests are of a task apart** from the step of the recorder: one lap a minute, 30 s after
the end of the last one, and each request waits until the candles have their part of the budget
free. **What it finds is written by the step,** in the connection of the batches and after one of
them, as everything that a life reads: so a batch never leaves behind something of before its mark,
and a cut always says the same (§7.5.18). Nothing that fails here stops the recording: the minute
is still without its credit, and it is asked for again at the next lap."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final

import structlog

from kbot.core.clock import Clock
from kbot.ingest.comisiones import sin_prisa
from kbot.kucoin.rest import KucoinRestClient
from kbot.market.timeutil import MINUTE, floor_to, is_int

log = structlog.get_logger("kbot.ingest")

RUTA: Final = "uta.v2.trades"
INTERPRETE: Final = f"{RUTA}/1"  # who reads the list: another reading of it is another version
PRIMERA: Final = timedelta(seconds=30)  # after the end of a minute; then, every minute
HORIZONTE: Final = timedelta(hours=48)  # as long as the recorder asks for a candle (§3.8)
NS_MINUTO: Final = 60_000_000_000
NS_MAX: Final = 2**63  # what the base keeps a time in
EPOCA: Final = datetime(1970, 1, 1, tzinfo=UTC)

Minuto = tuple[str, str, datetime]  # market, symbol and start


@dataclass(frozen=True, order=True, slots=True)
class Publica:
    """A trade of the list: its time in nanoseconds and its sequence."""

    ts: int
    secuencia: int


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


class Dice(StrEnum):
    ACREDITA = "acredita"
    ESPERA = "espera"  # nothing of after the minute yet
    CON_OPERACIONES = "con_operaciones"
    TARDE = "tarde"  # the oldest one is not of before the minute any more


@dataclass(frozen=True, slots=True)
class Juicio:
    dice: Dice
    antes: Publica | None = None  # the nearest trades around the minute
    despues: Publica | None = None


@dataclass(frozen=True, slots=True)
class Prueba:
    """A list that credits some minutes of its instrument, as it came."""

    market: str
    symbol: str
    pedida: datetime
    recibida: datetime
    texto: str
    minutos: tuple[tuple[datetime, Publica, Publica], ...]

    def pedido(self) -> dict[str, Any]:
        """What ``market.record_quiet`` takes."""
        return {
            "market": self.market,
            "symbol": self.symbol,
            "requested_at": _iso(self.pedida),
            "received_at": _iso(self.recibida),
            "body": self.texto,
            "interpreter": INTERPRETE,
            "minutes": [
                {
                    "minute": _iso(minuto),
                    "before": str(antes.secuencia),
                    "after": str(despues.secuencia),
                }
                for minuto, antes, despues in self.minutos
            ],
        }


def leer(data: Any, market: str) -> list[Publica] | None:
    """The trades of an answer, or None if any of it is not what the list promises: with one
    trade that cannot be read, the list cannot say that there was none."""
    if not isinstance(data, Mapping) or data.get("tradeType") != market:
        return None
    rows = data.get("list")
    if not isinstance(rows, list):
        return None
    trades = []
    for row in rows:
        ts, sequence = (
            (row.get("ts"), row.get("sequence")) if isinstance(row, Mapping) else (None, None)
        )
        if not (is_int(ts) and is_int(sequence)) or not 0 < ts < NS_MAX or sequence < 0:
            return None
        trades.append(Publica(ts, sequence))
    return trades


def juzgar(trades: Collection[Publica], minuto: datetime) -> Juicio:
    """What a list says of a minute."""
    start = (minuto - EPOCA) // timedelta(microseconds=1) * 1000
    before = max((t for t in trades if t.ts < start), default=None)
    after = min((t for t in trades if t.ts >= start + NS_MINUTO), default=None)
    if any(start <= t.ts < start + NS_MINUTO for t in trades):
        return Juicio(Dice.CON_OPERACIONES)
    if before is None:
        return Juicio(Dice.TARDE if trades else Dice.ESPERA)
    if after is None:
        return Juicio(Dice.ESPERA)
    return Juicio(Dice.ACREDITA, before, after)


@dataclass
class Silencios:
    """The laps of requests, and what is left to write of them. ``reserva`` is the weight that a
    request leaves free in the budget."""

    rest: KucoinRestClient
    clock: Clock
    reserva: float
    pruebas: deque[Prueba] = field(default_factory=deque)  # not written yet
    # the minutes that no list will credit: they are not asked for again in this run
    fuera: set[Minuto] = field(default_factory=set)
    _proxima: datetime | None = None
    _tarea: asyncio.Task[None] | None = None

    def toca(self, now: datetime) -> bool:
        """Whether a lap begins now. The one before ends first."""
        busy = self._tarea is not None and not self._tarea.done()
        return not busy and (self._proxima is None or now >= self._proxima)

    def empieza(self, now: datetime) -> tuple[datetime, datetime]:
        """A lap begins: from when to when are the minutes that it looks at."""
        last = floor_to(now - PRIMERA, MINUTE)
        self._proxima = last + MINUTE + PRIMERA
        since = floor_to(now - HORIZONTE, MINUTE)
        self.fuera = {minute for minute in self.fuera if minute[2] >= since}
        return since, last

    def pedir(self, minutos: Collection[Minuto]) -> None:
        """Ask for the lists of the instruments of these minutes, one each."""
        asked: dict[tuple[str, str], list[datetime]] = {}
        for market, symbol, minuto in sorted(minutos):
            asked.setdefault((market, symbol), []).append(minuto)
        if asked:
            self._tarea = asyncio.create_task(self._vuelta(asked))

    async def _vuelta(self, asked: Mapping[tuple[str, str], list[datetime]]) -> None:
        for (market, symbol), minutos in asked.items():
            try:
                await self._mirar(market, symbol, minutos)
            except Exception as exc:  # whatever it is, the others go on
                log.warning(
                    "quiet_list_failed",
                    market=market,
                    symbol=symbol,
                    error=f"{type(exc).__name__}: {exc}"[:300],
                )

    async def _mirar(self, market: str, symbol: str, minutos: list[datetime]) -> None:
        asked_at = self.clock.now()
        params = {"tradeType": market, "symbol": symbol}
        answer = await sin_prisa(self.rest, self.reserva, RUTA, params)
        trades = leer(answer.data, market)
        if trades is None:
            log.warning("quiet_list_unreadable", market=market, symbol=symbol)
            return
        shown = []
        for minuto in minutos:
            said = juzgar(trades, minuto)
            if said.antes is not None and said.despues is not None:
                shown.append((minuto, said.antes, said.despues))
            elif said.dice is not Dice.ESPERA:
                self.fuera.add((market, symbol, minuto))
        if shown:
            self.pruebas.append(
                Prueba(market, symbol, asked_at, answer.received_at, answer.text, tuple(shown))
            )

    def registrada(self, prueba: Prueba, dicho: Mapping[str, str]) -> None:
        """What the base said of each minute of a list. A trade that came by another way and is
        not in the list says that a list can leave one out: it is told, and the minute is not asked
        for again (``por_acreditar`` does not look at the trades of the feed)."""
        for minuto, _, _ in prueba.minutos:
            if dicho[_iso(minuto)] == Dice.CON_OPERACIONES:
                self.fuera.add((prueba.market, prueba.symbol, minuto))
                log.error(
                    "quiet_list_with_a_gap",
                    market=prueba.market,
                    symbol=prueba.symbol,
                    minute=_iso(minuto),
                )

    def parar(self) -> None:
        if self._tarea is not None:
            self._tarea.cancel()


__all__ = [
    "HORIZONTE",
    "INTERPRETE",
    "PRIMERA",
    "RUTA",
    "Dice",
    "Juicio",
    "Minuto",
    "Prueba",
    "Publica",
    "Silencios",
    "juzgar",
    "leer",
]
