"""Public WebSocket client for Kraken's perpetuals (02 §7.10.8).

One endpoint and one kind of connection: the unified public one. Every outgoing message passes
``comprueba``: a ping, or the subscription or unsubscription of one contract to ``book``,
``trade`` or ``ticker``. Nothing else leaves the process, and no message may carry a ``token``.

Protocol facts measured on 27 December 2026: the connection starts with a ``status`` message;
each subscription is answered with ``{"method", "req_id", "success", "result"}``, its data may
come before the answer; ``{"method": "ping"}`` is answered with ``{"method": "pong"}``; and a
``heartbeat`` comes every second with nothing else to say. Asking for a book again leaves about
0.4 s without it.

Every failure of a connection is a disconnection that the stream reports and recovers from, with
the waits of KuCoin's client. Anything else, such as an error in a handler, ends the stream.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import random
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from kbot.core.clock import Clock, SystemClock
from kbot.kraken.traductor import PROFUNDIDAD, PROFUNDIDAD_L50, Contrato, lee
from kbot.kucoin.ws import (
    ConnectionPacer,
    ForbiddenMessage,
    MessageBudget,
    ProtocolViolation,
    reconnect_delay,
)

log = structlog.get_logger("kbot.kraken.ws")

ENDPOINT = "wss://uws.kraken.com/v2/public"
CANALES: Mapping[str, frozenset[int] | None] = {
    "book": frozenset({PROFUNDIDAD, PROFUNDIDAD_L50}),
    "trade": None,
    "ticker": None,
}
NOMBRE = re.compile(r"PF_[A-Z0-9]{1,18}")

# Kraken allows 100 requests a second on a connection [H]; a start needs three per contract.
MAX_MENSAJES, VENTANA_S = 25, 1.0
PING_S = 20.0
PONG_S = 10.0
SILENCIO_S = 10.0  # with a heartbeat every second, a connection this quiet is dead
RESPUESTA_S = 10.0
PASO_S = 0.25  # how often the connection looks at its deadlines and at what is left to ask for
RECONEXION_S, MAX_RECONEXION_S = 5.0, 60.0
# Asking for a broken book again: the first time at once, and then ever less often.
REPETIR_S, MAX_REPETIR_S = 5.0, 300.0
OLVIDO_S = 600.0  # so long without a failure, and the next one is a first one


@dataclass(frozen=True)
class Suscripcion:
    canal: str
    nombre: str  # Kraken's
    profundidad: int | None = None

    def mensaje(self, metodo: str, req_id: int) -> dict[str, Any]:
        params: dict[str, Any] = {
            "channel": self.canal,
            "asset_class": "derivatives",
            "symbol": [self.nombre],
        }
        if self.profundidad is not None:
            params["depth"] = self.profundidad
        message = {"method": metodo, "req_id": req_id, "params": params}
        comprueba(message)
        return message


def suscripciones(contratos: Iterable[Contrato]) -> list[Suscripcion]:
    """What is asked of each contract, first the trades: a book that arrives waits for no one."""
    todos = list(contratos)
    return [
        *(Suscripcion("trade", c.nombre) for c in todos),
        *(Suscripcion("ticker", c.nombre) for c in todos),
        *(Suscripcion("book", c.nombre, c.profundidad) for c in todos),
    ]


def comprueba(message: Mapping[str, Any]) -> None:
    """Raise ForbiddenMessage unless it is a ping or a public (un)subscription (KR1)."""
    metodo, req_id = message.get("method"), message.get("req_id")
    if type(req_id) is not int or req_id < 1:
        raise ForbiddenMessage("every message needs a whole number as its req_id")
    if metodo == "ping":
        if set(message) != {"method", "req_id"}:
            raise ForbiddenMessage("a ping carries only its method and its req_id")
        return
    if metodo not in ("subscribe", "unsubscribe") or set(message) != {"method", "req_id", "params"}:
        raise ForbiddenMessage(f"message not allowed: {sorted(message)}")
    params = message["params"]
    canal = params.get("channel") if isinstance(params, dict) else None
    if not isinstance(canal, str) or canal not in CANALES:
        raise ForbiddenMessage(f"channel not in the whitelist: {canal!r}")
    depths = CANALES[canal]
    fields = {"channel", "asset_class", "symbol"} | ({"depth"} if depths else set())
    if set(params) != fields:
        raise ForbiddenMessage(f"{canal}: fields must be exactly {sorted(fields)}")
    if params["asset_class"] != "derivatives":
        raise ForbiddenMessage(f"{canal}: asset class not allowed: {params['asset_class']!r}")
    names = params["symbol"]
    if not isinstance(names, list) or len(names) != 1 or not isinstance(names[0], str):
        raise ForbiddenMessage(f"{canal}: one contract in each message")
    if not NOMBRE.fullmatch(names[0]):
        raise ForbiddenMessage(f"{canal}: contract not allowed: {names[0]!r}")
    if depths and (type(params["depth"]) is not int or params["depth"] not in depths):
        raise ForbiddenMessage(f"{canal}: depth not allowed: {params['depth']!r}")


MessageHandler = Callable[[dict[str, Any], datetime], None]
StateHandler = Callable[[str, datetime, str], None]


class SinDesvios(websocket_connect):
    """The library follows a redirect of the handshake to another wss address, of any host or
    path. This one follows none: it is a failure of the connection, as any other answer, and
    nothing is opened towards it (KR1)."""

    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


# The only way to open a connection: not a parameter. The tests replace it with a patch.
_open_connection = SinDesvios


@dataclass
class _Repeticion:
    """When a broken book may be asked for again."""

    fallos: int = 0
    ultimo: float = -math.inf
    desde: float = 0.0


class Conexion:
    """The public connection: subscriptions, keep-alive and reconnection.

    ``on_state`` receives, with their time, ``connected`` (every subscription confirmed),
    ``subscribed`` (a change of them, done), ``disconnected`` (since the last proof of life) and
    ``unexpected_message``. ``on_message`` receives the messages of the three channels, their
    numbers as text, and ``on_control`` the rest that Kraken sends.
    """

    def __init__(
        self,
        pedidas: Iterable[Suscripcion],
        *,
        on_message: MessageHandler,
        on_state: StateHandler,
        on_control: MessageHandler | None = None,
        pacer: ConnectionPacer,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wall_clock: Clock | None = None,
        ping: float = PING_S,
        pong: float = PONG_S,
        silencio: float = SILENCIO_S,
        respuesta: float = RESPUESTA_S,
        reconexion: float = RECONEXION_S,
        max_reconexion: float = MAX_RECONEXION_S,
        rng: random.Random | None = None,
    ) -> None:
        self._pedidas = _comprobadas(pedidas)
        self._on_message = on_message
        self._on_state = on_state
        self._on_control = on_control or (lambda _message, _at: None)
        self._pacer = pacer
        self._clock = clock
        self._sleep = sleep
        self._wall = wall_clock or SystemClock()
        self._ping, self._pong, self._silencio = ping, pong, silencio
        self._respuesta = respuesta
        self._reconexion, self._max_reconexion = reconexion, max_reconexion
        self._rng = rng or random.SystemRandom()
        self._ids = itertools.count(1)
        self._viva: datetime | None = None  # the last proof of life of the session
        self._conectada = False  # whether this attempt had every subscription confirmed
        self._hecho = False  # whether the connection has what was asked for last
        self._decirlo = True  # and whether that has to be said: not after a repeated book
        self._repetir: dict[str, _Repeticion] = {}  # by contract
        self._rotos: set[str] = set()  # the contracts whose book is to be asked for again

    def cambia(self, pedidas: Iterable[Suscripcion]) -> None:
        """The subscriptions wanted from now on. The open connection goes to them by itself, and
        ``subscribed`` says when."""
        self._pedidas = _comprobadas(pedidas)
        self._hecho, self._decirlo = False, True
        self._rotos &= {s.nombre for s in self._pedidas if s.canal == "book"}

    def repite(self, nombres: Iterable[str]) -> None:
        """Ask for the books of these contracts again: what is known of them is not right. The
        first time at once; if it goes on, after ever longer waits, so that a contract whose
        checksum never matches does not become a flood."""
        now = self._clock()
        for nombre in nombres:
            if nombre in self._rotos:
                continue
            state = self._repetir.setdefault(nombre, _Repeticion())
            if now - state.ultimo > OLVIDO_S:
                state.fallos = 0
            wait = 0.0
            if state.fallos:
                wait = reconnect_delay(
                    state.fallos, base=REPETIR_S, cap=MAX_REPETIR_S, rng=self._rng
                )
            state.fallos, state.ultimo, state.desde = state.fallos + 1, now, now + wait
            self._rotos.add(nombre)

    async def run(self, stop: asyncio.Event) -> None:
        failures = 0  # attempts in a row that never got connected
        while not stop.is_set():
            self._conectada = False
            try:
                await self._sesion(stop)
            except (
                ConnectionClosed,
                InvalidHandshake,
                OSError,
                TimeoutError,
                ProtocolViolation,
            ) as exc:
                # Down since its last proof of life: nothing after it may count as healthy.
                down_since = self._viva or self._wall.now()
                self._viva = None
                detail = f"{type(exc).__name__}: {exc}"
                self._on_state("disconnected", down_since, detail)
                failures = 0 if self._conectada else failures + 1
                delay = reconnect_delay(
                    failures, base=self._reconexion, cap=self._max_reconexion, rng=self._rng
                )
                log.warning(
                    "ws_disconnected",
                    detail=detail[:200],
                    down_since=down_since.isoformat(),
                    failed_attempts=failures,
                    retry_in_s=round(delay, 1),
                )
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=delay)

    async def _sesion(self, stop: asyncio.Event) -> None:
        async with (
            self._pacer.slot(),
            _open_connection(
                ENDPOINT,
                open_timeout=15,
                close_timeout=5,
                ping_interval=None,
                max_size=2**22,
                proxy=None,  # never one of the environment
            ) as socket,
        ):
            await self._habla(socket, stop)

    def _siguiente(
        self, confirmadas: Mapping[Suscripcion, None], now: float
    ) -> tuple[str, list[Suscripcion]]:
        """What is left to ask for: first what leaves, or is to be asked for again."""
        wanted = set(self._pedidas)
        leave = [s for s in confirmadas if s not in wanted or self._rota(s, now)]
        if leave:
            return "unsubscribe", leave
        return "subscribe", [s for s in self._pedidas if s not in confirmadas]

    def _rota(self, s: Suscripcion, now: float) -> bool:
        if s.canal != "book" or s.nombre not in self._rotos:
            return False
        return self._repetir[s.nombre].desde <= now

    async def _habla(self, socket: Any, stop: asyncio.Event) -> None:
        self._viva = self._wall.now()
        ultimo = self._clock()  # when the last message was read
        budget = MessageBudget(
            limit=MAX_MENSAJES, window=VENTANA_S, clock=self._clock, sleep=self._sleep
        )
        confirmadas: dict[Suscripcion, None] = {}
        enviadas: dict[str, tuple[str, Suscripcion]] = {}  # by their req_id
        self._hecho, self._decirlo = False, True
        self._rotos.clear()  # every book starts again with the connection
        limite = math.inf  # of the answers
        next_ping = ultimo + self._ping
        pong_limite: float | None = None
        revisar = -math.inf  # when to look again at what is left to ask for

        while not stop.is_set():
            now = self._clock()
            if not enviadas and (not self._hecho or (self._rotos and now >= revisar)):
                metodo, items = self._siguiente(confirmadas, now)
                for s in items[: budget.room()]:
                    req_id = next(self._ids)
                    await self._envia(socket, budget, s.mensaje(metodo, req_id))
                    enviadas[str(req_id)] = (metodo, s)
                if enviadas:
                    limite = now + self._respuesta
                elif not items and not self._hecho:
                    self._cumplida(len(confirmadas))
                revisar = now + PASO_S
            if enviadas and now >= limite:
                raise ProtocolViolation(f"no answer to {sorted(enviadas)}")
            if now - ultimo >= self._silencio:
                raise ProtocolViolation(f"nothing received in {self._silencio:g} s")
            if pong_limite is not None and now >= pong_limite:
                raise ProtocolViolation(f"no pong in {self._pong:g} s")
            if pong_limite is None and now >= next_ping:
                await self._envia(socket, budget, {"method": "ping", "req_id": next(self._ids)})
                pong_limite, next_ping = now + self._pong, now + self._ping
            # One wait for all the messages of a moment, and not one for each: there are
            # thousands a second. Short, so that ``stop``, a change and a book to repeat take
            # effect on a quiet feed.
            with suppress(TimeoutError):
                async with asyncio.timeout(PASO_S):
                    while True:
                        raw = await socket.recv()
                        self._viva, ultimo = self._wall.now(), self._clock()
                        message = _lee(raw)
                        if message.get("channel") in CANALES:
                            self._on_message(message, self._viva)
                            continue
                        if message.get("method") == "pong":
                            pong_limite = None
                        elif "method" in message:
                            self._respondida(message, confirmadas, enviadas)
                        elif message.get("channel") not in ("heartbeat", "status"):
                            self._on_state("unexpected_message", self._viva, str(message)[:200])
                            continue
                        self._on_control(message, self._viva)
                        if not self._hecho and not enviadas:
                            break  # the next ones to ask for, or all of them confirmed

    def _respondida(
        self,
        message: Mapping[str, Any],
        confirmadas: dict[Suscripcion, None],
        enviadas: dict[str, tuple[str, Suscripcion]],
    ) -> None:
        """The answer to a subscription. A refused one ends the session: without it, what the
        connection gives is not what was asked for."""
        if message.get("success") is not True:
            raise ProtocolViolation(f"refused: {str(message)[:300]}")
        metodo, s = enviadas.pop(str(message.get("req_id")), (None, None))
        if s is None or metodo != message.get("method"):
            raise ProtocolViolation(f"an answer to nothing asked: {str(message)[:300]}")
        if metodo == "subscribe":
            confirmadas[s] = None
            return
        del confirmadas[s]
        if s.canal == "book":
            self._rotos.discard(s.nombre)
        self._hecho = self._hecho and s not in self._pedidas  # it has to be asked for again

    def _cumplida(self, topics: int) -> None:
        """The connection has what was asked for."""
        self._hecho = True
        if not self._decirlo:
            return
        self._decirlo = False
        at = self._wall.now()
        if not self._conectada:
            self._conectada = True
            self._on_state("connected", at, ENDPOINT)
            log.info("ws_connected", topics=topics)
        else:
            self._on_state("subscribed", at, "")
            log.info("ws_subscribed", topics=topics)

    async def _envia(self, socket: Any, budget: MessageBudget, message: dict[str, Any]) -> None:
        comprueba(message)
        await budget.reserve()
        await socket.send(json.dumps(message, separators=(",", ":")))


def _comprobadas(pedidas: Iterable[Suscripcion]) -> tuple[Suscripcion, ...]:
    result = tuple(dict.fromkeys(pedidas))
    if not result:
        raise ValueError("a connection needs at least one subscription")
    books = [s.nombre for s in result if s.canal == "book"]
    if len(books) != len(set(books)):
        raise ValueError("one book for each contract: its messages do not say their depth")
    for s in result:
        s.mensaje("subscribe", 1)
    return result


def _lee(raw: str | bytes) -> dict[str, Any]:
    try:
        message = lee(raw if isinstance(raw, str) else raw.decode())
    except ValueError as exc:
        raise ProtocolViolation(f"invalid JSON from the server: {exc}") from exc
    if not isinstance(message, dict):
        raise ProtocolViolation("messages must be JSON objects")
    return message
