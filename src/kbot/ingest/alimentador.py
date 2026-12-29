"""What the recorder receives, as rows of the feed (02 §7.3.13, F5-E3c c2), without I/O.

The service calls it from the callbacks of its two streams, in the event loop and in the
order they come (``kbot.kucoin.ws`` takes ``received_at`` and calls them with no wait in
between), and once a step it sets the frontiers of its markets at ``now``: everything
received before ``now`` is already in (§7.3.4). Each message received, and each pong or
acknowledgement, is a proof of life of its connection (§7.3.5). The rows are KuCoin's text:

- a trade (``trade.<market>``): ``M`` and ``E`` as digits, ``p``, ``q`` and ``S``;
- a mark (``mark-price``): ``ts`` as digits and ``mp``; and, from Kraken, ``ns`` (02 §7.10.3);
- a book (``obu.<market>``, depth 5 or 50): valid when it passes the checks of §3.3 in its
  subscription, as the recorder's depth channel does (``parse_snapshot`` with the greatest
  ``C`` and ``P`` of its consistent books since it was confirmed; the same ``C`` as the last
  one again is ignored); otherwise invalid, with its reason and without levels. A book
  received while its connection is not confirmed is invalid too.

A message that makes no row the base can hold (another topic, a malformed trade) is counted
in ``anomalias`` and makes only its proof. A disconnection is written once, when a
connection that was up goes down: from its last proof of life since it came up, detected
when the stream says so; a stall of the process is a ``proceso_detenido`` of every
connection up, and they count as up again at its end (``RecorderCore.on_stall``).

A row received before a frontier of its market means the wall clock went back: the feed
cannot place it, and ``RelojAtrasado`` stops the recorder, as a stream that ends does; the
next run writes the interval lost.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any

from kbot.ingest.alimento import (
    Alimento,
    AlimentoError,
    Desconexion,
    Fila,
    Libro,
    Mark,
    Operacion,
    Prueba,
    _clave,
)
from kbot.market.depth import parse_snapshot
from kbot.market.gaps import GapCause, cause_from_state_detail
from kbot.market.reglas import KUCOIN, Reglas
from kbot.market.timeutil import as_utc

DEPTH = {"5": 5, "50": 50}


class _SinFila(Exception):
    """A message that makes no row the base can hold: an anomaly."""


class RelojAtrasado(RuntimeError):
    """A reading of the wall clock before the last one (a message, a control, a state told,
    a stall or a step): the clock went back, and nothing read from then on can be placed
    until the recorder starts again (R9)."""


def _digits(value: Any) -> str:
    """An integer of KuCoin as the digits of the base; anything else is no row."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return str(value)
    raise AlimentoError(f"not a whole number: {value!r}")


class Alimentador:
    """The rows, frontiers and disconnections of one run of the recorder for its feed."""

    def __init__(self, feed: Alimento, reglas: Reglas = KUCOIN) -> None:
        self.feed = feed
        self.reglas = reglas
        self.anomalias = 0
        self._up: dict[str, datetime | None] = dict.fromkeys(reglas.mercados)  # when it came up
        self._alive: dict[str, datetime | None] = dict.fromkeys(reglas.mercados)  # its last proof
        # the greatest C and P of the consistent books of each subscription, and its last C
        self._books: dict[tuple[str, str, int], tuple[int | None, datetime | None, Any]] = {}
        self._universo: set[tuple[str, str, int]] = set()  # with the depth of each book
        self._frontera: datetime | None = None
        self._lectura: datetime | None = None  # the last reading of the streams' clock
        # How many rows of each key the last reading gave: the next one goes after them (R7).
        self._ordenes: dict[tuple[object, ...], int] = {}

    # -- the streams -------------------------------------------------------------------------

    def universo(
        self, instrumentos: Iterable[tuple[str, str]], l50: Iterable[tuple[str, str]] = ()
    ) -> None:
        """The instruments the recorder records from now on, and those with depth 50. In a
        connection that goes on (02 §7.6.2), what it did not record before waits for its
        subscription, and what leaves forgets its books: they would come with a new one."""
        now = {(*key, 5) for key in instrumentos}
        if self.reglas.libro_50:
            now |= {(*key, 50) for key in l50}
        nuevos = {
            (market, symbol)
            for market, symbol, _ in now - self._universo
            if self._up[market] is not None
        }
        for book in [k for k in self._books if k not in now]:
            del self._books[book]
        self._universo = now
        self.feed.universo(
            {(m, s) for m, s, _ in now}, l50={(m, s) for m, s, depth in now if depth == 50}
        )
        self.feed.espera(nuevos)

    def mensaje(self, market: str, message: dict[str, Any], received_at: datetime) -> None:
        """A message of ``market``'s stream (``on_message``)."""
        received_at = self._leer(as_utc(received_at, "received_at"))
        self._give(Prueba(market, received_at))
        try:
            row = self._row(market, message, received_at)
        except (_SinFila, AlimentoError, KeyError, TypeError, ValueError):
            self.anomalias += 1
            return
        if row is not None:  # None: the same book again
            self._dar(row)

    def control(self, market: str, at: datetime) -> None:
        """A pong, an acknowledgement or a welcome (``on_control``): a proof of life."""
        self._give(Prueba(market, self._leer(as_utc(at, "at"))))

    def estado(self, market: str, state: str, at: datetime, detail: str, now: datetime) -> None:
        """A state of ``market``'s stream (``on_state``), told at ``now``. ``connected`` at
        ``at`` opens it: an alta never opens its coverage before (§7.3.3), and its books are
        a new subscription. ``subscribed`` does the same only for the instruments that a
        change of the universe brings (02 §7.6.2). ``disconnected`` from ``at`` (its last
        proof, as the stream says) is written once, if it was up."""
        at, now = as_utc(at, "at"), self._leer(as_utc(now, "now"))
        if state == "connected":
            self._open(market, at)
        elif state == "subscribed":
            self.feed.suscrito(market, at)
        elif state == "disconnected":
            self._down(market, at, now, cause_from_state_detail(detail).value)

    def parada(self, start: datetime, end: datetime) -> None:
        """The process did not run from ``start`` to ``end`` (the watchdog): every connection
        up is down from its last proof, never after ``start``, and up again at ``end``. ``end``
        is a reading of the step or of the watchdog, like a frontier (R9)."""
        start, end = as_utc(start, "start"), self._paso(as_utc(end, "end"))
        for market in self.reglas.mercados:
            if self._up[market] is None:
                continue
            alive = self._alive[market]
            began = min(start, alive) if alive is not None else start
            self._down(market, began, end, GapCause.PROCESO_DETENIDO.value)
            self._open(market, end)

    # -- the step ----------------------------------------------------------------------------

    @property
    def retenidas(self) -> int:
        """The rows held to write (§7.3.8): the adapter gives each one at once."""
        return self.feed.retenidas

    @property
    def mas_antigua(self) -> datetime | None:
        """The reading of the oldest row held to write."""
        return self.feed.mas_antigua

    def frontera(self, now: datetime) -> None:
        """Everything received before ``now`` is in: the streams deliver what they read
        before anything else runs. ``now`` is the step's reading, taken before the event loop
        gave what came meanwhile, so it may be before the streams' last reading; never before
        the last frontier (R9)."""
        now = self._paso(as_utc(now, "now"))
        self._frontera = now
        for market in self.reglas.mercados:
            self.feed.frontera(market, now)

    # -- inside ------------------------------------------------------------------------------

    def _paso(self, reading: datetime) -> datetime:
        """A reading of the step or of the watchdog: taken before the event loop gave what
        came meanwhile, so it may be before the streams' last reading; never before the last
        frontier (R9)."""
        if self._frontera is not None and reading < self._frontera:
            raise RelojAtrasado(f"the clock went back from {self._frontera} to {reading}")
        return reading

    def _leer(self, reading: datetime) -> datetime:
        """A reading of the streams' clock, never before their last one nor before the last
        frontier (R9): the streams take each reading and give it before anything else runs."""
        last = max((r for r in (self._lectura, self._frontera) if r is not None), default=None)
        if last is not None and reading < last:
            raise RelojAtrasado(f"the clock went back from {last} to {reading}")
        self._lectura = reading
        return reading

    def _dar(self, row: Fila) -> None:
        """A row at its reading, given at once (R7). The clock can give two rows of a key the
        same reading: each one is kept, never moved to another instant, with its place among
        them (``orden``, 0 for the first), so the key of its table tells them apart."""
        key = _clave(row)
        if key is None:  # never: a trade, a mark or a book
            raise AlimentoError("a row with no key of its table")
        if any(k[-2] != row.recibido for k in self._ordenes):
            self._ordenes = {}  # a new reading: its rows start again at 0
        orden = self._ordenes.get(key, 0)
        self._ordenes[key] = orden + 1
        self._give(replace(row, orden=orden) if orden else row)

    def _give(self, row: Fila) -> None:
        if isinstance(row, Prueba):
            alive = self._alive[row.market]
            if alive is None or row.recibido > alive:
                self._alive[row.market] = row.recibido
        self.feed.recibir(row)

    def _open(self, market: str, at: datetime) -> None:
        self._up[market] = at
        self._alive[market] = at
        self.feed.reconexion(market, at)
        for key in [k for k in self._books if k[0] == market]:
            del self._books[key]

    def _down(self, market: str, at: datetime, now: datetime, cause: str) -> None:
        up = self._up[market]
        if up is None:
            return  # already down: the same gap, from the same last proof (§7.3.5)
        self._up[market] = None
        began = max(at, up)
        self._give(Desconexion(market, began, max(now, began), cause))

    def _row(self, market: str, message: dict[str, Any], received_at: datetime) -> Fila | None:
        topic = message.get("T")
        data = message.get("d")
        if not isinstance(data, dict):
            raise _SinFila
        symbol = data.get("s")
        if topic == f"trade.{market}":
            return Operacion(
                market,
                symbol,
                _digits(data["M"]),
                _digits(data["E"]),
                data["p"],
                data["q"],
                data["S"],
                received_at,
            )
        if topic == "mark-price" and market == "FUTURES":
            whole = _digits(data["ns"]) if self.reglas.mark_con_ns else None
            return Mark(symbol, _digits(data["ts"]), data["mp"], received_at, hora_ns=whole)
        if topic == f"obu.{market}":
            depth = DEPTH.get(str(message.get("dp")))
            if depth is None or not isinstance(symbol, str):
                raise _SinFila
            if depth == 50 and not self.reglas.libro_50:
                return None  # it is recorded, and nothing is executed with it (KS4)
            return self._book(market, symbol, depth, message, received_at)
        raise _SinFila  # a candle, or a topic of no feed table

    def _book(
        self, market: str, symbol: str, depth: int, message: dict[str, Any], received_at: datetime
    ) -> Libro | None:
        if self._up[market] is None:
            return Libro(market, symbol, depth, received_at, False, reason="not subscribed")
        key = (market, symbol, depth)
        greatest, latest, last = self._books.get(key, (None, None, None))
        sequence = (message.get("d") or {}).get("C")
        if last is not None and sequence == last:
            return None  # the same book again: the depth channel ignores it too
        try:
            snapshot = parse_snapshot(message, received_at, greatest, latest)
        except ValueError:  # as the depth channel: a malformed book has no sequence
            self._books[key] = (greatest, latest, None)
            return Libro(market, symbol, depth, received_at, False, reason="malformed message")
        if snapshot.consistent:
            if greatest is None or snapshot.sequence > greatest:
                greatest = snapshot.sequence
            if latest is None or snapshot.published_at > latest:  # type: ignore[operator]
                latest = snapshot.published_at
        self._books[key] = (greatest, latest, snapshot.sequence)
        if not snapshot.consistent:
            return _libro(
                market,
                symbol,
                depth,
                received_at,
                snapshot.sequence,
                snapshot.published_at,
                reason=snapshot.problem,
            )
        data = message["d"]
        return _libro(
            market,
            symbol,
            depth,
            received_at,
            snapshot.sequence,
            snapshot.published_at,
            (data["b"], data["a"]),
        )


def _libro(
    market: str,
    symbol: str,
    depth: int,
    received_at: datetime,
    sequence: int | None,
    published_at: datetime | None,
    levels: tuple[Any, Any] | None = None,
    reason: str | None = None,
) -> Libro:
    """The row of a book: valid with its levels, or invalid with its reason. A book the base
    cannot hold (a sequence out of int8, levels it cannot keep) is still a book that changes
    what is known: its invalid row, with what cannot be held left empty (R7)."""
    try:
        if levels is not None:
            return Libro(market, symbol, depth, received_at, True, sequence, published_at, *levels)
        return Libro(
            market, symbol, depth, received_at, False, sequence, published_at, reason=reason
        )
    except AlimentoError:
        return Libro(
            market, symbol, depth, received_at, False, reason=reason or "unrepresentable book"
        )
