"""Kraken's public messages, in the form that the recorder's core takes (02 §7.10.4), without I/O.

The core was written for KuCoin's messages. What follows turns Kraken's into the same ones:
the book of 5 and 50 levels (``obu``), the trades, the candle of the minute built from them
with the rule of Kraken's REST candles, and the marks. Nothing here reads a clock: the
instants are those of the messages and those of the caller.

The numbers arrive as text, as ``lee`` reads them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any

from kbot.core.decimal import accounting
from kbot.kraken.libro import LibroError, LibroLocal, contiene, finito, positivo
from kbot.market.timeutil import MINUTE, as_utc, floor_to, from_nanoseconds

MARKET = "FUTURES"
ENTRE_LIBROS = timedelta(milliseconds=100)  # one book of each contract and depth, at most
PROFUNDIDAD = 10  # subscribed for the 5 levels
PROFUNDIDAD_L50 = 100  # and for the 50
SEGUNDO_NS = 1_000_000_000
HORA_NS = 3600 * SEGUNDO_NS

_NOMBRE = re.compile(r"PF_([A-Z0-9]{1,18})")
_HORA = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?Z")
_EPOCA = datetime(1970, 1, 1, tzinfo=UTC)


_LECTOR = json.JSONDecoder(parse_float=str, parse_int=str, parse_constant=str)


def lee(raw: str) -> Any:
    """A message of Kraken with every number as the text it was sent in (KR12)."""
    return _LECTOR.decode(raw)


class MensajeError(ValueError):
    """A message of a known channel without what it has to carry."""


def simbolo(nombre: str) -> str | None:
    """Our symbol of a perpetual of Kraken, or None for a name we cannot keep (KR12)."""
    match = _NOMBRE.fullmatch(nombre)
    return f"PF{match[1]}" if match else None


def nombre(simbolo_: str) -> str:
    """Kraken's name of our symbol: the inverse of ``simbolo``."""
    if not simbolo_.startswith("PF") or simbolo(f"PF_{simbolo_[2:]}") != simbolo_:
        raise ValueError(f"not the symbol of a perpetual: {simbolo_!r}")
    return f"PF_{simbolo_[2:]}"


def a_ns(value: object) -> int:
    """An instant of Kraken, in nanoseconds since the epoch, exact."""
    match = _HORA.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise MensajeError(f"not an instant: {value!r}")
    return _segundo_ns(match[1]) + int((match[2] or "").ljust(9, "0"))


@lru_cache(maxsize=64)  # thousands of messages name the same second
def _segundo_ns(value: str) -> int:
    try:
        whole = datetime.fromisoformat(f"{value}+00:00")
    except ValueError:
        raise MensajeError(f"not an instant: {value!r}") from None
    seconds = (whole - _EPOCA) // timedelta(seconds=1)
    if seconds < 0:
        raise MensajeError(f"before the epoch: {value!r}")
    return seconds * SEGUNDO_NS


@dataclass(frozen=True)
class Contrato:
    symbol: str  # ours
    decimales_precio: int
    decimales_cantidad: int
    l50: bool

    @property
    def nombre(self) -> str:
        return nombre(self.symbol)

    @property
    def profundidad(self) -> int:
        return PROFUNDIDAD_L50 if self.l50 else PROFUNDIDAD


@dataclass(frozen=True)
class Salto:
    """Trades that Kraken numbered and never arrived: between the last one received and the one
    that shows it. ``desde`` and ``hasta`` are the minutes of both."""

    symbol: str
    desde: datetime
    hasta: datetime
    perdidas: int


@dataclass(frozen=True)
class Tasa:
    """The funding that a ticker says to be in force: from ``desde`` and for an hour."""

    symbol: str
    desde: datetime
    valor: str  # relative, of an hour
    prevista: str | None  # for the next hour, as it goes
    recibida: datetime


@dataclass
class Salida:
    """What a message gives: messages for the core, in order, and what has to be known."""

    mensajes: list[dict[str, Any]] = field(default_factory=list)
    saltos: list[Salto] = field(default_factory=list)
    repetir: list[str] = field(default_factory=list)  # Kraken's names: subscribe the book again
    anomalias: list[str] = field(default_factory=list)
    retrocesos: int = 0  # changes of a book with a time before that of the last one

    def suma(self, otra: Salida) -> None:
        self.mensajes += otra.mensajes
        self.saltos += otra.saltos
        self.repetir += otra.repetir
        self.anomalias += otra.anomalias
        self.retrocesos += otra.retrocesos


@dataclass
class _Vela:
    minuto: datetime
    o: Decimal
    h: Decimal
    low: Decimal
    c: Decimal
    v: Decimal = Decimal(0)
    a: Decimal = Decimal(0)
    hora: int = 0  # of its last trade
    abierta: bool = True  # False: the price it opens at is not known yet


class _Estado:
    """What is followed of one contract."""

    def __init__(self, contrato: Contrato) -> None:
        self.contrato = contrato
        self.libro: LibroLocal | None = None  # None until its snapshot
        self.hora_ns = 0  # of the last change applied
        self.suma = 0  # the checksum that came with it
        self.secuencia = 0  # the last C given
        self.emitido: datetime | None = None
        self.dados: dict[int, object] = {}  # by depth, the levels given last
        self.pendiente = False
        self.trade_id: int | None = None
        self.trade: tuple[object, ...] | None = None
        self.ultima: tuple[datetime, Decimal] | None = None  # its minute and its price
        self.vela: _Vela | None = None
        self.vela_ns = 0  # the time given to the last candle
        self.tasa: Tasa | None = None

    @property
    def niveles(self) -> tuple[int, ...]:
        return (5, 50) if self.contrato.l50 else (5,)


class Traductor:
    """One connection's worth of messages at a time: ``conexion`` when it starts again."""

    def __init__(self, contratos: Iterable[Contrato]) -> None:
        self._estados = {c.nombre: _Estado(c) for c in contratos}

    def contratos(self, contratos: Iterable[Contrato]) -> None:
        """The contracts followed from now on. Those that stay unchanged lose nothing."""
        new: dict[str, _Estado] = {}
        for contrato in contratos:
            old = self._estados.get(contrato.nombre)
            if old is not None and old.contrato == contrato:
                new[contrato.nombre] = old
                continue
            state = _Estado(contrato)
            if old is not None:  # another depth: its book starts again, its trades go on
                state.secuencia, state.trade_id = old.secuencia, old.trade_id
                state.trade, state.ultima, state.vela = old.trade, old.ultima, old.vela
            new[contrato.nombre] = state
        self._estados = new

    def conexion(self) -> None:
        """A new connection: no book is known until its snapshot. The trades go on by number."""
        for state in self._estados.values():
            state.libro, state.pendiente = None, False
            state.dados.clear()

    def mensaje(self, message: Mapping[str, Any], received_at: datetime) -> Salida:
        received_at = as_utc(received_at, "received_at")
        out = Salida()
        channel, kind = message.get("channel"), message.get("type")
        rows = message.get("data")
        if channel not in ("book", "trade", "ticker") or not isinstance(rows, list):
            out.anomalias.append(f"unexpected message: {channel!r}")
            return out
        for row in rows:
            state = self._estados.get(row.get("symbol")) if isinstance(row, dict) else None
            if state is None:
                out.anomalias.append(f"{channel}: a contract not followed")
                continue
            try:
                if channel == "book":
                    self._libro(state, row, kind == "snapshot", received_at, out)
                elif channel == "trade":
                    self._operacion(state, row, out)
                else:
                    self._mark(state, row, out)
                    self._tasa(state, row, received_at)
            except (LibroError, MensajeError) as error:
                out.anomalias.append(f"{channel} {state.contrato.symbol}: {error}")
                if channel == "book":
                    self._rompe(state, out)
                elif channel == "trade":
                    out.mensajes.append(_mensaje("trade", {"s": state.contrato.symbol}))
        return out

    # --- the book -----------------------------------------------------------------------------

    def _libro(
        self, state: _Estado, row: Mapping[str, Any], snapshot: bool, at: datetime, out: Salida
    ) -> None:
        if not snapshot and state.libro is None:
            return  # of a book thrown away: its new snapshot has not arrived
        hora = a_ns(row.get("timestamp"))
        suma = _entero(row.get("checksum"), "checksum")
        later = hora // SEGUNDO_NS > state.hora_ns // SEGUNDO_NS
        if state.libro is not None and state.pendiente and later:
            self._emite(state, at, out)  # the book at the end of that second (KR3)
        contrato, book = state.contrato, state.libro
        if snapshot or book is None:
            state.libro = book = LibroLocal(
                contrato.profundidad, contrato.decimales_precio, contrato.decimales_cantidad
            )
            state.dados.clear()
        elif hora < state.hora_ns:
            out.retrocesos += 1  # some ms, now and then: its checksum says if the book is right
        book.aplica(row.get("bids"), row.get("asks"))
        state.hora_ns, state.suma, state.pendiente = max(hora, state.hora_ns), suma, True
        if state.emitido is None or at - state.emitido >= ENTRE_LIBROS:
            self._emite(state, at, out)

    def tasas(self) -> list[Tasa]:
        """The last funding known of each contract. It carries its hour: an old one says so."""
        return [state.tasa for state in self._estados.values() if state.tasa is not None]

    def pendientes(self, now: datetime) -> Salida:
        """The books held back by the pace of 100 ms whose turn has come."""
        now, out = as_utc(now, "now"), Salida()
        for state in self._estados.values():
            if state.pendiente and (state.emitido is None or now - state.emitido >= ENTRE_LIBROS):
                try:
                    self._emite(state, now, out)
                except LibroError as error:
                    out.anomalias.append(f"book {state.contrato.symbol}: {error}")
                    self._rompe(state, out)
        return out

    def _emite(self, state: _Estado, at: datetime, out: Salida) -> None:
        """The book as it is, if its checksum is the one Kraken sent with it (KR2)."""
        if state.libro is None:
            return
        if state.libro.suma() != state.suma:
            raise LibroError("the checksum does not match")
        state.pendiente = False
        for depth in state.niveles:
            bids, asks = state.libro.niveles(depth)
            if state.dados.get(depth) == (bids, asks):
                continue
            state.dados[depth] = (bids, asks)
            state.emitido = at
            out.mensajes.append(self._obu(state, depth, contiene(bids), contiene(asks)))

    def _rompe(self, state: _Estado, out: Salida) -> None:
        """The book is not known any more: an invalid one says so, and it is asked again."""
        if state.libro is not None:
            for depth in state.niveles:
                out.mensajes.append(self._obu(state, depth, None, None))
        state.libro, state.pendiente = None, False
        state.dados.clear()
        out.repetir.append(state.contrato.nombre)

    def _obu(
        self, state: _Estado, depth: int, bids: list[Any] | None, asks: list[Any] | None
    ) -> dict[str, Any]:
        # Kraken gives no sequence for the book and repeats times: C only grows (KR4)
        state.secuencia = max(state.hora_ns, state.secuencia + 1)
        data = {"s": state.contrato.symbol, "C": state.secuencia, "M": state.hora_ns}
        return {
            "T": f"obu.{MARKET}",
            "dp": str(depth),
            "P": state.hora_ns,
            "d": {**data, "b": bids, "a": asks},
        }

    # --- the trades ---------------------------------------------------------------------------

    def _operacion(self, state: _Estado, row: Mapping[str, Any], out: Salida) -> None:
        symbol = state.contrato.symbol
        number = _entero(row.get("trade_id"), "trade_id")
        hora = a_ns(row.get("timestamp"))
        price, size, side = positivo(row.get("price")), positivo(row.get("qty")), row.get("side")
        minute = floor_to(from_nanoseconds(hora), MINUTE)
        if side not in ("buy", "sell"):
            raise MensajeError(f"side {side!r}")
        content = (number, hora, Decimal(price), Decimal(size), side)
        if state.trade_id is not None and number <= state.trade_id:
            if number < state.trade_id or content != state.trade:
                out.anomalias.append(f"trade {symbol}: {number} after {state.trade_id}")
            return
        before, primera = state.ultima, state.trade_id is None
        if state.trade_id is not None and before is not None and number != state.trade_id + 1:
            first, last = sorted((before[0], minute))
            out.saltos.append(Salto(symbol, first, last, number - state.trade_id - 1))
            before = state.vela = None  # what the minute had before this trade is not known
        state.trade_id, state.trade = number, content
        state.ultima = (minute, Decimal(price))
        out.mensajes.append(
            _mensaje(
                "trade", {"s": symbol, "M": hora, "E": number, "p": price, "q": size, "S": side}
            )
        )
        self._vela(state, before, state.ultima, Decimal(size), hora, out, primera=primera)

    def _vela(
        self,
        state: _Estado,
        before: tuple[datetime, Decimal] | None,
        trade: tuple[datetime, Decimal],
        size: Decimal,
        hora: int,
        out: Salida,
        *,
        primera: bool,
    ) -> None:
        """The candle of the minute with the rule of Kraken's REST: it opens at the close of
        the minute before, the price of the trade before, which its high and its low include
        (02 §7.10.2). After a hole the minute has no candle here. That of the first trade of all
        waits for that close, which its official candle gives (``cierre``)."""
        minute, price = trade
        candle = state.vela
        if candle is None or candle.minuto != minute:
            state.vela = None
            # Before the first trade only an official close is known: nobody says that there was
            # no trade in the minutes after its own.
            stale = primera and (before is None or before[0] < minute - MINUTE)
            if before is not None and before[0] < minute and not stale:
                candle = _Vela(minute, before[1], before[1], before[1], before[1])
            elif stale:
                candle = _Vela(minute, price, price, price, price, abierta=False)
            else:
                return
            state.vela = candle
        with accounting():
            candle.h, candle.low = max(candle.h, price), min(candle.low, price)
            candle.c = price
            candle.v += size
            candle.a += price * size
        candle.hora = hora
        if candle.abierta:
            out.mensajes.append(_kline(state, candle))

    def esperan(self) -> list[tuple[str, datetime]]:
        """The contracts whose first candle waits for the close of the minute before, with it."""
        return [
            (state.contrato.symbol, state.vela.minuto - MINUTE)
            for state in self._estados.values()
            if state.vela is not None and not state.vela.abierta
        ]

    def cierre(self, symbol: str, minuto: datetime, precio: Decimal) -> Salida:
        """The close of an official candle, for a contract without any trade yet: what the next
        candle opens at. With a trade received, its price is that close, and this says nothing."""
        out = Salida()
        state = self._estados.get(nombre(symbol))
        if state is None:
            return out
        if state.trade_id is None:
            if state.ultima is None or state.ultima[0] < minuto:
                state.ultima = (minuto, precio)  # a trade of the next minute opens at it
            return out
        candle = state.vela
        if candle is not None and not candle.abierta and candle.minuto == minuto + MINUTE:
            candle.o, candle.abierta = precio, True
            candle.h, candle.low = max(candle.h, precio), min(candle.low, precio)
            out.mensajes.append(_kline(state, candle))
        return out

    def _mark(self, state: _Estado, row: Mapping[str, Any], out: Salida) -> None:
        hora = a_ns(row.get("timestamp"))
        value = positivo(row.get("mark"))
        # ``ts`` in ms, as everything that reads a mark expects, and the exact time (KR12)
        data = {"s": state.contrato.symbol, "ts": hora // 1_000_000, "ns": hora, "mp": value}
        out.mensajes.append({"T": "mark-price", "d": data})

    def _tasa(self, state: _Estado, row: Mapping[str, Any], received_at: datetime) -> None:
        """The ticker gives the rate with the hour in which it ends (KR9). One without them, as
        that of a contract without funding, leaves what was known."""
        value, end = row.get("relative_funding_rate"), row.get("next_funding_rate_time")
        if value is None or end is None:
            return
        until = a_ns(end)
        if until % HORA_NS:
            raise MensajeError(f"the funding does not end on the hour: {end!r}")
        since = _EPOCA + timedelta(seconds=until // SEGUNDO_NS) - timedelta(hours=1)
        next_ = row.get("relative_funding_rate_prediction")
        state.tasa = Tasa(
            symbol=state.contrato.symbol,
            desde=since,
            valor=finito(value),
            prevista=None if next_ is None else finito(next_),
            recibida=received_at,
        )


def _kline(state: _Estado, candle: _Vela) -> dict[str, Any]:
    """With the time of its last trade, or a µs more than the candle before if that is later: of
    a minute, the candle with the latest time is kept, and it has to be the last one given, which
    has every trade. Two trades may have the same time (seen on 27 December 2026)."""
    state.vela_ns = max(candle.hora, (state.vela_ns // 1000 + 1) * 1000)
    start = int((candle.minuto - _EPOCA) // timedelta(seconds=1))
    data = {"s": state.contrato.symbol, "O": start, "C": start + 60}
    values = {"o": candle.o, "h": candle.h, "l": candle.low, "c": candle.c}
    values |= {"v": candle.v, "a": candle.a}
    data |= {key: format(value, "f") for key, value in values.items()}
    return {"T": f"kline.{MARKET}", "P": state.vela_ns, "d": data}


def _mensaje(topic: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"T": f"{topic}.{MARKET}", "d": data}


def _entero(value: object, what: str) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise MensajeError(f"{what} is not a whole number: {value!r}")
    return int(value)
