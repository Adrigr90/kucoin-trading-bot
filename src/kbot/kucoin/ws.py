"""Public WebSocket client for KuCoin UTA market data (spec 02 §3.1).

Every outgoing message passes ``check_outgoing``: only pings and SUBSCRIBE or UNSUBSCRIBE
of the public market channels listed in ``CHANNELS`` are sent. Authentication, private
channels, order channels and any other message are refused before they leave the process.

Protocol facts confirmed against the live endpoints on 6 November 2026: the welcome
message carries ``pingInterval`` in ms (18000 that day), ``{"id", "type": "ping"}`` is
answered with ``{"type": "pong", ...}``, and acknowledgements are ``{"id", "result": true}``.
KuCoin announced on 25 August 2026 that the welcome would say ``"data": "welcome"`` instead
of ``"message": "welcome"`` and carry ``pingTimeout``, and postponed the change on 27 August
without a new date: both forms are accepted.

Every failure of a connection, from the handshake on, is a disconnection that the stream
reports and recovers from by itself (incident of 17 November 2026: an HTTP 400 on a
reconnection ended the Spot stream in silence for six hours). Attempts that fail in a row
wait longer each time, never less than ``RECONNECT_DELAY_SECONDS``. Anything else, such as
an error in a handler, ends the stream with that error, so that its owner sees it.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import random
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from kbot.core.clock import Clock, SystemClock
from kbot.kucoin.jsonparse import loads

log = structlog.get_logger("kbot.kucoin.ws")

PUBLIC_ENDPOINTS: Mapping[str, str] = {
    "SPOT": "wss://x-push-spot.kucoin.com",
    "FUTURES": "wss://x-push-futures.kucoin.com",
}
ACTIONS = frozenset({"SUBSCRIBE", "UNSUBSCRIBE"})
MESSAGE_ID = re.compile(r"[A-Za-z0-9_.\-]{1,40}")
SYMBOL = re.compile(r"[A-Z0-9]{1,20}(-[A-Z0-9]{1,20})?")

MAX_TOPICS_PER_CONNECTION = 100
MAX_CONNECTIONS = 5
MIN_SECONDS_BETWEEN_CONNECTIONS = 5.0
# The documented ceiling is 300 client messages every 10 s; the same page recommends 100.
MAX_MESSAGES_PER_WINDOW = 100
MESSAGE_WINDOW_SECONDS = 10.0
# KuCoin gives 3 s only as an example ("such as 3 second"). With 3 s the Spot connection
# was dropped 30 times in under 7 hours on the server (17 November 2026), so the client
# waits longer, and never less than a pingTimeout the welcome may carry.
PONG_TIMEOUT_SECONDS = 10.0
# Slower pongs are logged with where the time went, to measure the wait with real data.
SLOW_PONG_SECONDS = 1.0
ACK_TIMEOUT_SECONDS = 10.0
RECONNECT_DELAY_SECONDS = 5.0
# Upper bound of the wait between attempts that keep failing; there are never fast retries.
MAX_RECONNECT_DELAY_SECONDS = 60.0
# 2**30 times the base wait is far beyond any upper bound: the doublings stop there.
MAX_DOUBLINGS = 30
# KuCoin closes every connection after 24 h; reconnecting earlier keeps the gap planned.
MAX_SESSION_SECONDS = 23.5 * 3600


class ForbiddenMessage(RuntimeError):
    """An outgoing WebSocket message outside the whitelist."""


class ProtocolViolation(RuntimeError):
    """The server answered in a way the client does not accept."""


@dataclass(frozen=True)
class ChannelSpec:
    trade_types: frozenset[str]
    extra: Mapping[str, frozenset[str]] = field(default_factory=dict)


CHANNELS: Mapping[str, ChannelSpec] = {
    "obu": ChannelSpec(frozenset({"SPOT", "FUTURES"}), {"depth": frozenset({"5", "50"})}),
    "trade": ChannelSpec(frozenset({"SPOT", "FUTURES"})),
    "ticker": ChannelSpec(frozenset({"SPOT", "FUTURES"})),
    "kline": ChannelSpec(frozenset({"SPOT", "FUTURES"}), {"interval": frozenset({"1min"})}),
    "mark-price": ChannelSpec(frozenset({"FUTURES"})),
}


@dataclass(frozen=True)
class Subscription:
    channel: str
    trade_type: str
    symbol: str
    options: tuple[tuple[str, str], ...] = ()

    def message(self, action: str, message_id: str) -> dict[str, str]:
        message = {
            "id": message_id,
            "action": action,
            "channel": self.channel,
            "tradeType": self.trade_type,
            "symbol": self.symbol,
            **dict(self.options),
        }
        check_outgoing(message)
        return message


def check_endpoint(url: str, trade_type: str) -> None:
    """Only the public endpoint of the trade type; there are no exceptions."""
    if PUBLIC_ENDPOINTS.get(trade_type) != url:
        raise ForbiddenMessage(f"endpoint not allowed for {trade_type}: {url}")


def check_outgoing(message: Mapping[str, object]) -> None:
    """Raise ForbiddenMessage unless ``message`` is a ping or a public (un)subscription."""
    keys = set(message)
    message_id = message.get("id")
    if not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
        raise ForbiddenMessage("every message needs a plain id")
    if message.get("type") == "ping":
        if keys != {"id", "type"}:
            raise ForbiddenMessage("a ping carries only id and type")
        return
    if message.get("action") not in ACTIONS:
        raise ForbiddenMessage(f"message not allowed: {sorted(keys)}")
    channel = message.get("channel")
    spec = CHANNELS.get(channel) if isinstance(channel, str) else None
    if spec is None:
        raise ForbiddenMessage(f"channel not in the whitelist: {channel!r}")
    expected = {"id", "action", "channel", "tradeType", "symbol", *spec.extra}
    if keys != expected:
        raise ForbiddenMessage(f"{channel}: fields must be exactly {sorted(expected)}")
    if message["tradeType"] not in spec.trade_types:
        raise ForbiddenMessage(f"{channel}: trade type not allowed: {message['tradeType']!r}")
    symbol = message["symbol"]
    if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
        raise ForbiddenMessage(f"{channel}: symbol not allowed: {symbol!r}")
    for name, allowed in spec.extra.items():
        if message[name] not in allowed:
            raise ForbiddenMessage(f"{channel}: {name} not allowed: {message[name]!r}")


class MessageBudget:
    """At most ``limit`` client messages in any window of ``window`` seconds."""

    def __init__(
        self,
        *,
        limit: int = MAX_MESSAGES_PER_WINDOW,
        window: float = MESSAGE_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._limit = limit
        self._window = window
        self._clock = clock
        self._sleep = sleep
        self._sent: deque[float] = deque()

    def room(self) -> int:
        """How many messages may go now, without waiting."""
        now = self._clock()
        while self._sent and now - self._sent[0] >= self._window:
            self._sent.popleft()
        return self._limit - len(self._sent)

    async def reserve(self) -> None:
        while not self.room():
            await self._sleep(self._window - (self._clock() - self._sent[0]))
        self._sent.append(self._clock())


class ConnectionPacer:
    """At most ``max_connections`` open at once, opened at least ``min_interval`` apart."""

    def __init__(
        self,
        *,
        max_connections: int = MAX_CONNECTIONS,
        min_interval: float = MIN_SECONDS_BETWEEN_CONNECTIONS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._max = max_connections
        self._interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._last_open = -math.inf
        self._open = 0
        self._lock = asyncio.Lock()

    @property
    def open_connections(self) -> int:
        return self._open

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        async with self._lock:
            if self._open >= self._max:
                raise ProtocolViolation(f"more than {self._max} WebSocket connections")
            wait = self._last_open + self._interval - self._clock()
            if wait > 0:
                await self._sleep(wait)
            self._last_open = self._clock()
            self._open += 1
        try:
            yield
        finally:
            self._open -= 1


MessageHandler = Callable[[dict[str, Any], datetime], None]
StateHandler = Callable[[str, datetime, str], None]
# The only way to open a connection. It is not a parameter of PublicStream; the protocol
# tests replace it with pytest.monkeypatch, which production code never does.
_open_connection = websocket_connect


class SessionRotation(Exception):
    """The connection reached its planned lifetime and is reopened."""


def renewal_after(opened: datetime, minute: int, max_session: float) -> datetime:
    """When a session opened at ``opened`` is renewed: the last time that a clock says that
    minute of an hour within its longest life (02 §7.6.2). So it lasts at most that, and at least
    an hour less, whenever it began: a start, a cut or a retry needs no rule of its own."""
    limit = opened + timedelta(seconds=max_session)
    at = limit.replace(minute=minute, second=0, microsecond=0)
    return at if at <= limit else at - timedelta(hours=1)


def reconnect_delay(failures: int, *, base: float, cap: float, rng: random.Random) -> float:
    """Seconds to wait before the next connection attempt.

    ``failures`` counts the attempts in a row that never got connected: 0 after a session
    that was connected, 1 after the first attempt that failed. Both wait ``base``. Each
    further failure doubles the upper bound, up to ``cap``, and the wait is drawn at random
    from the upper half of the range, as the REST backoff does
    (``RestRateLimiter.overload``). The doublings stop counting at ``MAX_DOUBLINGS``, far
    beyond any cap, so a long outage never overflows the power (review GR-02)."""
    if failures <= 1:
        return base
    doublings = min(failures - 1, MAX_DOUBLINGS)
    upper = max(base, min(cap, base * 2.0**doublings))
    return rng.uniform(max(base, upper / 2), upper)


class PublicStream:
    """One public connection: subscriptions, keep-alive and reconnection.

    ``on_state`` receives ``connected`` and ``disconnected`` with the time, so that the
    data layer can record every gap (02 §3.5 and §3.7). ``on_control`` receives the
    server's welcome, acknowledgements and pongs. KuCoin closes connections after 24 h, so
    the stream reopens its connection itself before then, at the minute ``renewal`` of an hour
    if it is given (``renewal_after``). Every disconnection and every reconnection goes to the
    log as well.

    ``change`` replaces the subscriptions without closing the connection (02 §7.6.2): the
    session takes those confirmed to those wanted, first the ones that leave, and says
    ``subscribed`` when they are the same. Those that stay notice nothing.
    """

    def __init__(
        self,
        trade_type: str,
        subscriptions: Iterable[Subscription],
        *,
        on_message: MessageHandler,
        on_state: StateHandler | None = None,
        on_control: MessageHandler | None = None,
        pacer: ConnectionPacer,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wall_clock: Clock | None = None,
        pong_timeout: float = PONG_TIMEOUT_SECONDS,
        ack_timeout: float = ACK_TIMEOUT_SECONDS,
        reconnect_delay: float = RECONNECT_DELAY_SECONDS,
        max_reconnect_delay: float = MAX_RECONNECT_DELAY_SECONDS,
        max_session_seconds: float = MAX_SESSION_SECONDS,
        renewal: int | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._subscriptions = _checked(subscriptions, trade_type)
        # Whether the connection has confirmed the last list asked for, and nothing else.
        self._settled = False
        if trade_type not in PUBLIC_ENDPOINTS:
            raise ValueError(f"unknown trade type: {trade_type!r}")
        if renewal is not None and max_session_seconds < 3600:
            raise ValueError("a session shorter than an hour may have no minute to end at")
        # The URL is fixed and the transport is not a parameter: nothing that builds a
        # stream can point it elsewhere.
        self._url = PUBLIC_ENDPOINTS[trade_type]
        check_endpoint(self._url, trade_type)
        self._trade_type = trade_type
        self._on_message = on_message
        self._on_state = on_state or (lambda _state, _at, _detail: None)
        self._on_control = on_control or (lambda _message, _at: None)
        self._pacer = pacer
        self._clock = clock
        self._sleep = sleep
        self._wall = wall_clock or SystemClock()
        self._pong_timeout = pong_timeout
        self._ack_timeout = ack_timeout
        self._reconnect_delay = reconnect_delay
        self._max_reconnect_delay = max_reconnect_delay
        self._max_session = max_session_seconds
        self._renewal = renewal
        # The connections of planned renewals that are still closing.
        self._closing: set[asyncio.Task[None]] = set()
        self._rng = rng or random.SystemRandom()
        self._ids = itertools.count(1)
        # Wall time of the last message received in the current session: the last proof
        # that the connection was alive.
        self._last_alive: datetime | None = None
        # Whether the current attempt got every subscription confirmed.
        self._connected = False

    def change(self, subscriptions: Iterable[Subscription]) -> None:
        """The subscriptions wanted from now on. The connection open goes to them by itself,
        and one opened later starts with them; ``subscribed`` says when, also if they were
        the same. A change asked for before the last one ends takes its place."""
        self._subscriptions = _checked(subscriptions, self._trade_type)
        self._settled = False

    async def run(self, stop: asyncio.Event) -> None:
        try:
            await self._run(stop)
        finally:
            if self._closing:  # bounded by the close timeout of each connection
                await asyncio.wait(set(self._closing))

    async def _run(self, stop: asyncio.Event) -> None:
        failures = 0  # attempts in a row that never got connected
        while not stop.is_set():
            self._connected = False
            try:
                await self._session(stop)
            except (
                ConnectionClosed,
                # The server refused the handshake: HTTP 400 on a reconnection to Spot ended
                # the stream on 17 November 2026; it is one more failed attempt.
                InvalidHandshake,
                OSError,
                TimeoutError,
                ProtocolViolation,
                SessionRotation,
            ) as exc:
                # The connection is reported down from its last proof of life, not from the
                # moment the failure was noticed: nothing in between may count as healthy.
                down_since = self._last_alive or self._wall.now()
                self._last_alive = None
                detail = f"{type(exc).__name__}: {exc}"
                self._on_state("disconnected", down_since, detail)
                failures = 0 if self._connected else failures + 1
                # The wait is for failures: a planned renewal opens the next one at once.
                planned = isinstance(exc, SessionRotation) and self._connected
                delay = (
                    0.0
                    if planned
                    else reconnect_delay(
                        failures,
                        base=self._reconnect_delay,
                        cap=self._max_reconnect_delay,
                        rng=self._rng,
                    )
                )
                log.warning(
                    "ws_disconnected",
                    trade_type=self._trade_type,
                    detail=detail[:200],
                    down_since=down_since.isoformat(),
                    failed_attempts=failures,
                    retry_in_s=round(delay, 1),
                )
                if stop.is_set():
                    break
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=delay)

    async def _session(self, stop: asyncio.Event) -> None:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(self._pacer.slot())
            socket = await stack.enter_async_context(
                _open_connection(
                    self._url,
                    open_timeout=15,
                    close_timeout=5,
                    ping_interval=None,
                    max_size=2**22,
                )
            )
            try:
                await self._talk(socket, stop)
            except SessionRotation:
                # KuCoin does not answer the closing: waiting for it would only make the gap
                # of the renewal longer. Its slot is held until it is closed.
                task = asyncio.create_task(_close(stack.pop_all(), self._trade_type))
                self._closing.add(task)
                task.add_done_callback(self._closing.discard)
                raise

    def _pending(self, confirmed: Mapping[Subscription, None]) -> tuple[str, list[Subscription]]:
        """What is left to ask for, given what is ``confirmed``. What leaves goes first, so
        that there are never more topics than those of the larger list."""
        wanted = set(self._subscriptions)
        leave = [s for s in confirmed if s not in wanted]
        if leave:
            return "UNSUBSCRIBE", leave
        return "SUBSCRIBE", [s for s in self._subscriptions if s not in confirmed]

    async def _talk(self, socket: Any, stop: asyncio.Event) -> None:
        opened_at = self._clock()
        welcome = _decode(await asyncio.wait_for(socket.recv(), self._ack_timeout))
        if not _is_welcome(welcome):
            raise ProtocolViolation(f"unexpected first message: {str(welcome)[:200]}")
        ping_interval = _ping_interval_seconds(welcome)
        # Never shorter than what KuCoin says a pong may take, when it says it.
        pong_timeout = max(self._pong_timeout, _ping_timeout_seconds(welcome) or 0.0)
        self._last_alive = self._wall.now()
        renews_at = None
        if self._renewal is not None:
            renews_at = renewal_after(self._last_alive, self._renewal, self._max_session)
        last_received = self._clock()
        self._on_control(welcome, self._last_alive)
        budget = MessageBudget(clock=self._clock, sleep=self._sleep)
        confirmed: dict[Subscription, None] = {}  # in the order of their confirmation
        asked: dict[str, tuple[str, Subscription]] = {}  # by the id of the message
        self._settled = False
        ack_deadline = math.inf
        next_ping = self._clock() + ping_interval
        pong_deadline: float | None = None
        ping_sent: tuple[float, datetime] | None = None  # monotonic and wall time
        # Messages read since the last ping: a pong arrives after everything KuCoin
        # pushed before it on the same connection.
        since_ping = 0

        def settle(at: datetime) -> None:
            """Say that the connection has what was asked for, once."""
            if self._settled or asked or self._pending(confirmed)[1]:
                return
            self._settled = True
            if self._connected:
                self._on_state("subscribed", at, "")
                log.info("ws_subscribed", trade_type=self._trade_type, topics=len(confirmed))
                return
            self._connected = True
            self._on_state("connected", at, self._url)
            log.info(
                "ws_connected",
                trade_type=self._trade_type,
                ping_interval_s=ping_interval,
                pong_timeout_s=pong_timeout,
            )

        while not stop.is_set():
            if not self._settled and not asked:
                # Only what may go at once: a wait here would stop the reading.
                action, items = self._pending(confirmed)
                for subscription in items[: budget.room()]:
                    message_id = f"s{next(self._ids)}"
                    await self._send(socket, budget, subscription.message(action, message_id))
                    asked[message_id] = (action, subscription)
                ack_deadline = self._clock() + self._ack_timeout
                settle(self._wall.now())  # nothing to ask for: it had them already
            now = self._clock()
            if now - opened_at >= self._max_session:
                raise SessionRotation(f"planned reconnection after {self._max_session:.0f} s")
            if renews_at is not None and self._wall.now() >= renews_at:
                raise SessionRotation(f"planned reconnection at {renews_at:%H:%M} UTC")
            if asked and now >= ack_deadline:
                raise ProtocolViolation(f"no acknowledgement for {sorted(asked)}")
            if pong_deadline is not None and now >= pong_deadline:
                # Whether data kept arriving tells a late pong from a silent connection.
                raise ProtocolViolation(
                    f"no pong in time ({pong_timeout:g} s; {since_ping} messages received"
                    f" since the ping, the last {now - last_received:.1f} s before)"
                )
            if pong_deadline is None and now >= next_ping:
                await self._send(socket, budget, {"id": f"p{next(self._ids)}", "type": "ping"})
                pong_deadline = now + pong_timeout
                next_ping = now + ping_interval
                ping_sent = (now, self._wall.now())
                since_ping = 0
            deadlines = [next_ping if pong_deadline is None else pong_deadline]
            if asked:
                deadlines.append(ack_deadline)
            # Capped so that ``stop`` and a change of the subscriptions take effect within a
            # second even on a quiet feed.
            timeout = min(1.0, max(0.0, min(deadlines) - self._clock()))
            try:
                raw = await asyncio.wait_for(socket.recv(), timeout=timeout)
            except TimeoutError:
                continue
            received_at = self._wall.now()
            last_received = self._clock()
            self._last_alive = received_at
            message = _decode(raw)
            if message.get("type") == "pong":
                if ping_sent is not None:
                    waited = last_received - ping_sent[0]
                    self._measure_pong(message, waited, ping_sent[1], since_ping)
                pong_deadline = None
                ping_sent = None
                self._on_control(message, received_at)
            elif "result" in message:
                if message.get("result") is not True:
                    raise ProtocolViolation(f"subscription refused: {message!r}")
                action, subscription = asked.pop(str(message.get("id")), (None, None))
                if subscription is not None:
                    if action == "SUBSCRIBE":
                        confirmed[subscription] = None
                    else:
                        del confirmed[subscription]
                self._on_control(message, received_at)
            elif "T" in message:
                self._on_message(message, received_at)
            else:
                self._on_state("unexpected_message", received_at, str(message)[:200])
            since_ping += 1
            settle(received_at)

    def _measure_pong(
        self, pong: Mapping[str, Any], waited: float, sent_at: datetime, messages: int
    ) -> None:
        """A pong slower than ``SLOW_PONG_SECONDS`` goes to the log, with the messages read
        before it since the ping and, when its ``ts`` (when KuCoin sent it, in ns [H]) is
        plausible, where the time went: until KuCoin sent it, and from then until it was
        read here (the network, and the messages queued before it)."""
        if waited < SLOW_PONG_SECONDS:
            return
        fields: dict[str, Any] = {
            "trade_type": self._trade_type,
            "waited_ms": round(waited * 1000),
            "messages_before": messages,
        }
        ts = pong.get("ts")
        if isinstance(ts, int) and not isinstance(ts, bool) and ts >= _PLAUSIBLE_NS:
            sent_by_server = _EPOCH + timedelta(microseconds=ts // 1000)
            read_at = sent_at + timedelta(seconds=waited)
            fields["until_sent_ms"] = round((sent_by_server - sent_at) / timedelta(milliseconds=1))
            fields["after_sent_ms"] = round((read_at - sent_by_server) / timedelta(milliseconds=1))
        log.info("ws_slow_pong", **fields)

    async def _send(self, socket: Any, budget: MessageBudget, message: dict[str, str]) -> None:
        check_outgoing(message)
        await budget.reserve()
        await socket.send(_dumps(message))


async def _close(stack: AsyncExitStack[bool | None], trade_type: str) -> None:
    """Close a connection that a planned renewal left behind. Nothing depends on it: what
    goes wrong is logged."""
    try:
        await stack.aclose()
    except Exception as exc:
        log.warning("ws_not_closed", trade_type=trade_type, error=f"{type(exc).__name__}: {exc}")


def _checked(subscriptions: Iterable[Subscription], trade_type: str) -> tuple[Subscription, ...]:
    """The list of a connection of ``trade_type``, each one once."""
    result = tuple(dict.fromkeys(subscriptions))
    if not result:
        raise ValueError("a stream needs at least one subscription")
    if len(result) > MAX_TOPICS_PER_CONNECTION:
        raise ValueError(f"more than {MAX_TOPICS_PER_CONNECTION} topics on one connection")
    for subscription in result:
        if subscription.trade_type != trade_type:
            raise ValueError("every subscription must use the stream's trade type")
        subscription.message("SUBSCRIBE", "check")
    return result


def _dumps(message: Mapping[str, str]) -> str:
    return json.dumps(message, separators=(",", ":"))


def _decode(raw: str | bytes) -> dict[str, Any]:
    try:
        message = loads(raw)
    except ValueError as exc:
        raise ProtocolViolation(f"invalid JSON from the server: {exc}") from exc
    if not isinstance(message, dict):
        raise ProtocolViolation("messages must be JSON objects")
    return message


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_PLAUSIBLE_NS = 10**18  # a time in ns after 2001: anything smaller is not one


def _is_welcome(message: Mapping[str, Any]) -> bool:
    """The welcome as KuCoin sends it today, or as it announced it will (25 August 2026)."""
    return message.get("message") == "welcome" or message.get("data") == "welcome"


def _ping_interval_seconds(welcome: Mapping[str, Any]) -> float:
    value = welcome.get("pingInterval")
    if not isinstance(value, int) or isinstance(value, bool) or not 1000 <= value <= 120_000:
        raise ProtocolViolation(f"unusable pingInterval in the welcome: {value!r}")
    return value / 1000


def _ping_timeout_seconds(welcome: Mapping[str, Any]) -> float | None:
    """The announced ``pingTimeout``: how long a pong may take, in ms. None if absent."""
    if "pingTimeout" not in welcome:
        return None
    value = welcome["pingTimeout"]
    if not isinstance(value, int) or isinstance(value, bool) or not 1000 <= value <= 120_000:
        raise ProtocolViolation(f"unusable pingTimeout in the welcome: {value!r}")
    return value / 1000
