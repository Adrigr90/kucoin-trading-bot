"""The change of the subscriptions of an open connection, and its planned renewal (02 §7.6.2).

``G1``: those that stay lose nothing, and the connection stays open. ``G2``: what the
connection has confirmed ends as the last list asked for, whatever comes in between, and it
never has more topics than KuCoin allows. ``G3``: a renewal comes at its time, once, and does
not wait. The transport is the local one of ``test_ws_stream``."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Coroutine
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from websockets.asyncio.server import ServerConnection, serve

from kbot.kucoin import ws as ws_module
from kbot.kucoin.ws import (
    MAX_SESSION_SECONDS,
    MAX_TOPICS_PER_CONNECTION,
    ConnectionPacer,
    PublicStream,
    Subscription,
    renewal_after,
)
from tests.unit.kucoin.test_ws_stream import Observed, local_transport

Topic = tuple[str, str]


def trade(symbol: str) -> Subscription:
    return Subscription("trade", "SPOT", symbol)


def trades(*names: str) -> tuple[Subscription, ...]:
    return tuple(trade(f"{name}-USDT") for name in names)


@dataclass
class Exchange:
    """KuCoin's side: the topics of each connection. Each one gives a numbered message every
    ``beat`` seconds. ``refuse`` are the requests, by their order, answered with an error;
    ``cut`` the ones after which the connection falls. Each one is answered after ``slow``."""

    beat: float = 0.01
    ping_ms: int = 1000
    slow: float = 0.0
    refuse: frozenset[int] = frozenset()
    cut: frozenset[int] = frozenset()
    answers_close: bool = True
    topics: list[set[Topic]] = field(default_factory=list)  # of each connection, as it is now
    most: int = 0  # the most topics of a connection at a time
    asked: list[tuple[int, str, str]] = field(default_factory=list)
    opened: list[float] = field(default_factory=list)
    sent: int = 0
    falling: bool = False  # it has what was asked for, and it is about to be cut

    async def handler(self, connection: ServerConnection) -> None:
        mine: set[Topic] = set()
        self.topics.append(mine)
        self.opened.append(time.monotonic())
        number = len(self.topics)
        welcome = {"sessionId": "x", "message": "welcome", "pingInterval": self.ping_ms}
        await connection.send(json.dumps(welcome))
        beats = asyncio.create_task(self._beats(connection, mine))
        try:
            async for raw in connection:
                message = json.loads(raw)
                if message.get("type") == "ping":
                    await connection.send(json.dumps({"type": "pong", "id": message["id"]}))
                    continue
                self.asked.append((number, message["action"], message["symbol"]))
                order = len(self.asked)
                topic = (message["channel"], message["symbol"])
                refused = order in self.refuse
                self.falling = order in self.cut
                if not refused and message["action"] == "SUBSCRIBE":
                    mine.add(topic)
                elif not refused:
                    assert topic in mine, "G2 | a topic was left that was not there"
                    mine.discard(topic)
                self.most = max(self.most, len(mine))
                result = {"code": "400"} if refused else True
                await asyncio.sleep(self.slow)
                await connection.send(json.dumps({"id": message["id"], "result": result}))
                if order in self.cut:
                    connection.transport.abort()
                    return
        finally:
            beats.cancel()
            mine.clear()
            self.falling = False

    async def _beats(self, connection: ServerConnection, mine: set[Topic]) -> None:
        while True:
            await asyncio.sleep(self.beat)
            self.sent += 1
            for channel, symbol in sorted(mine):
                await connection.send(
                    json.dumps({"T": f"{channel}.SPOT", "P": self.sent, "d": {"s": symbol}})
                )


def play(
    exchange: Exchange,
    script: Callable[[PublicStream, Observed], Coroutine[Any, Any, None]],
    first: tuple[Subscription, ...],
    **options: Any,
) -> Observed:
    observed = Observed()

    async def go() -> None:
        with ExitStack() as stack:
            async with serve(exchange.handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                stack.enter_context(local_transport(port, observed.targets))
                stop = asyncio.Event()
                stream = PublicStream(
                    "SPOT",
                    first,
                    on_message=observed.on_message,
                    on_state=observed.on_state,
                    on_control=observed.on_control,
                    pacer=ConnectionPacer(min_interval=0.0),
                    pong_timeout=1.0,
                    ack_timeout=1.0,
                    reconnect_delay=options.pop("reconnect_delay", 0.02),
                    max_reconnect_delay=0.05,
                    **options,
                )
                task = asyncio.create_task(stream.run(stop))
                try:
                    await script(stream, observed)
                finally:
                    stop.set()
                    await asyncio.wait_for(task, timeout=8.0)

    asyncio.run(go())
    return observed


async def until(condition: Callable[[], bool], limit: float, said: str) -> None:
    """Wait for it. ``said`` is the rule that is broken if it does not come."""
    try:
        async with asyncio.timeout(limit):
            while not condition():
                await asyncio.sleep(0.005)
    except TimeoutError:
        raise AssertionError(said) from None


def states(observed: Observed) -> list[str]:
    return [state for state, _ in observed.states]


def numbers(observed: Observed, name: str) -> list[int]:
    return [m["P"] for m, _ in observed.messages if m["d"]["s"] == f"{name}-USDT"]


def test_those_that_stay_lose_nothing_when_others_leave_and_enter() -> None:
    exchange = Exchange()

    async def script(stream: PublicStream, observed: Observed) -> None:
        await until(lambda: len(numbers(observed, "A")) > 5, 5, "G1 | nothing comes")
        stream.change(trades("A", "C"))
        await until(lambda: "subscribed" in states(observed), 5, "G1, G2 | never subscribed")
        await until(lambda: len(numbers(observed, "C")) > 5, 5, "G1 | what enters does not come")

    observed = play(exchange, script, trades("A", "B"))
    assert states(observed) == ["connected", "subscribed"], "G1 | the connection was closed"
    assert len(exchange.topics) == 1, "G1 | another connection was opened"
    stays = numbers(observed, "A")
    assert stays == list(range(stays[0], stays[-1] + 1)), "G1 | one that stays lost a message"
    assert exchange.asked == [
        (1, "SUBSCRIBE", "A-USDT"),
        (1, "SUBSCRIBE", "B-USDT"),
        (1, "UNSUBSCRIBE", "B-USDT"),
        (1, "SUBSCRIBE", "C-USDT"),
    ], "G1 | what stays was asked for again, or what leaves was not left first"


def test_subscribed_comes_after_the_last_answer_and_only_once() -> None:
    exchange = Exchange()

    async def script(stream: PublicStream, observed: Observed) -> None:
        await until(lambda: "connected" in states(observed), 5, "G2 | never connected")
        stream.change(trades("B", "C", "D"))
        await until(lambda: "subscribed" in states(observed), 5, "G2 | never subscribed")
        assert exchange.topics[-1] == {("trade", f"{n}-USDT") for n in "BCD"}, (
            "G2 | subscribed was said before the exchange had it all"
        )
        before = len(numbers(observed, "D"))
        await until(lambda: len(numbers(observed, "D")) > before + 20, 5, "G2 | it does not come")

    observed = play(exchange, script, trades("A", "B"))
    assert states(observed) == ["connected", "subscribed"], "G2 | subscribed was said twice"


def test_a_change_to_the_same_list_also_says_subscribed() -> None:
    async def script(stream: PublicStream, observed: Observed) -> None:
        await until(lambda: "connected" in states(observed), 5, "G2 | never connected")
        stream.change(trades("A"))
        await until(lambda: "subscribed" in states(observed), 3, "G2 | nobody said it was there")

    exchange = Exchange(beat=60.0, ping_ms=60_000)  # nothing else comes that could say it
    observed = play(exchange, script, trades("A"))
    assert states(observed) == ["connected", "subscribed"], "G2 | it was said twice"
    assert len(exchange.asked) == 1, "G2 | something was asked for again"


def test_a_change_without_connection_is_what_the_next_one_opens_with() -> None:
    exchange = Exchange(cut=frozenset({1}))

    async def script(stream: PublicStream, observed: Observed) -> None:
        await until(lambda: "disconnected" in states(observed), 5, "G2 | it did not fall")
        stream.change(trades("B"))
        await until(lambda: states(observed)[-1:] == ["connected"], 5, "G2 | never connected")

    play(exchange, script, trades("A"), reconnect_delay=0.3)
    assert exchange.asked[1:] == [(2, "SUBSCRIBE", "B-USDT")], "G2 | not with the last list"


def test_a_change_during_another_takes_its_place() -> None:
    exchange = Exchange(slow=0.05)

    async def script(stream: PublicStream, observed: Observed) -> None:
        await until(lambda: "connected" in states(observed), 5, "G2 | never connected")
        stream.change(trades("A", "B"))
        await until(lambda: len(exchange.asked) == 2, 5, "G2 | the change was not asked for")
        stream.change(trades("A", "C"))
        await until(lambda: "subscribed" in states(observed), 5, "G2 | never subscribed")
        assert exchange.topics[-1] == {("trade", f"{n}-USDT") for n in "AC"}, (
            "G2 | subscribed without the last list"
        )

    observed = play(exchange, script, trades("A"))
    assert states(observed) == ["connected", "subscribed"], "G2 | the first one was said too"


def test_a_refused_request_is_no_yes() -> None:
    exchange = Exchange(refuse=frozenset({2}))

    async def script(stream: PublicStream, observed: Observed) -> None:
        await until(lambda: "connected" in states(observed), 5, "G2 | never connected")
        stream.change(trades("A", "B"))
        both = {("trade", "A-USDT"), ("trade", "B-USDT")}
        await until(lambda: exchange.topics[-1] == both, 5, "G2 | a refusal was taken for a yes")
        await until(lambda: states(observed)[-1] == "connected", 5, "G2 | never connected again")

    observed = play(exchange, script, trades("A"))
    assert states(observed) == ["connected", "disconnected", "connected"], (
        "G2 | subscribed after a refusal"
    )


def test_a_change_never_has_more_topics_than_a_connection_may_have(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ws_module, "MessageBudget", partial(ws_module.MessageBudget, window=0.5))
    whole = [f"T{n}" for n in range(MAX_TOPICS_PER_CONNECTION)]
    exchange = Exchange(beat=0.2)

    async def script(stream: PublicStream, observed: Observed) -> None:
        await until(lambda: "connected" in states(observed), 5, "G2 | never connected")
        stream.change(trades(*whole[:-3], "X", "Y", "Z"))
        await until(lambda: "subscribed" in states(observed), 14, "G2 | never subscribed")

    play(exchange, script, trades(*whole))
    assert exchange.most == MAX_TOPICS_PER_CONNECTION, "G2 | what enters was asked for first"


@pytest.mark.parametrize("wrong", [(), trades(*(f"T{n}" for n in range(101)))])
def test_a_list_that_no_connection_may_have_is_refused(wrong: tuple[Subscription, ...]) -> None:
    async def script(stream: PublicStream, observed: Observed) -> None:
        await until(lambda: "connected" in states(observed), 5, "G2 | never connected")
        try:
            stream.change(wrong)
        except ValueError:
            return
        raise AssertionError("G2 | a list that no connection may have")

    play(Exchange(), script, trades("A"))


@given(
    lists=st.lists(st.sets(st.sampled_from("ABCDEF"), min_size=1), min_size=1, max_size=5),
    waits=st.lists(st.sampled_from([0.0, 0.005, 0.03]), min_size=5, max_size=5),
    refuse=st.frozensets(st.integers(1, 12), max_size=2),
    cut=st.frozensets(st.integers(1, 12), max_size=2),
    slow=st.sampled_from([0.0, 0.004]),
    open_first=st.booleans(),
)
@settings(max_examples=60, deadline=None)
def test_the_exchange_ends_with_the_last_list_whatever_happens(
    lists: list[set[str]],
    waits: list[float],
    refuse: frozenset[int],
    cut: frozenset[int],
    slow: float,
    open_first: bool,
) -> None:
    exchange = Exchange(refuse=refuse, cut=cut, slow=slow)
    last = {("trade", f"{n}-USDT") for n in lists[-1]}
    seen: list[str] = []

    async def script(stream: PublicStream, observed: Observed) -> None:
        if open_first:  # and the changes come during one another
            await until(lambda: "connected" in states(observed), 8, "G2 | never connected")
        for names, wait in zip(lists, waits, strict=False):
            stream.change(trades(*sorted(names)))
            await asyncio.sleep(wait)

        def there() -> bool:
            # the exchange may have the last list for a moment, on its way from one to another
            if not stream._settled or exchange.falling:
                return False
            return bool(exchange.topics) and exchange.topics[-1] == last and seen_up(observed)

        await until(there, 8, "G2 | it never has the last list")
        await asyncio.sleep(0.03)
        asked = len(exchange.asked)
        await asyncio.sleep(0.03)
        assert exchange.topics[-1] == last, "G2 | it went on changing"
        assert len(exchange.asked) == asked, "G2 | it went on asking"
        assert seen_up(observed), "G2 | it fell without a reason"
        seen.extend(states(observed))

    play(exchange, script, trades("A"))
    up = False
    for state in seen:
        assert state != "subscribed" or up, "G2 | subscribed without a connection"
        assert state != "connected" or not up, "G2 | connected twice"
        up = state != "disconnected"


def seen_up(observed: Observed) -> bool:
    return bool(observed.states) and observed.states[-1][0] in ("connected", "subscribed")


class Wall:
    """The time of day, as fast as it is told."""

    def __init__(self, start: datetime, speed: float) -> None:
        self._start, self._speed, self._zero = start, speed, time.monotonic()

    def now(self) -> datetime:
        return self._start + timedelta(seconds=(time.monotonic() - self._zero) * self._speed)


@settings(max_examples=300, deadline=None)
@given(
    start=st.datetimes(datetime(2026, 1, 1), datetime(2027, 1, 1), timezones=st.just(UTC)),
    minute=st.sampled_from((37, 52)),
    cuts=st.lists(
        st.tuples(
            st.one_of(st.none(), st.floats(0, 24)),  # hours until it falls by itself, if it does
            st.floats(0, 3 * 3600),  # seconds until it is open again
        ),
        min_size=1,
        max_size=8,
    ),
)
# its minute is just when the 23.5 h end, and just before
@example(datetime(2026, 12, 25, 14, 7, tzinfo=UTC), 37, [(None, 0.0)])
@example(datetime(2026, 12, 25, 14, 6, 59, 999999, tzinfo=UTC), 37, [(None, 0.0)])
def test_each_session_ends_at_its_minute_and_never_reaches_its_limit(
    start: datetime, minute: int, cuts: list[tuple[float | None, float]]
) -> None:
    """Over several days, whenever each one began: a start, a cut or a retry are the same."""
    opened = start
    for cut, wait in cuts:
        ends = renewal_after(opened, minute, MAX_SESSION_SECONDS)
        said = (ends.minute, ends.second, ends.microsecond)
        assert said == (minute, 0, 0), "G3 | a renewal at another minute"
        lasts = ends - opened
        assert lasts <= timedelta(hours=23.5), "G3 | a session of more than 23.5 h"
        assert lasts > timedelta(hours=22.5), "G3 | a session renewed too early"
        fell = None if cut is None else opened + timedelta(hours=cut)
        ends = ends if fell is None else min(ends, fell)
        opened = ends + timedelta(seconds=wait)


def test_a_renewal_comes_at_its_time_once_and_does_not_wait() -> None:
    exchange = Exchange()
    # two days in about three seconds
    wall = Wall(datetime(2026, 12, 25, 2, 0, tzinfo=UTC), 60_000.0)

    async def script(_stream: PublicStream, observed: Observed) -> None:
        await until(lambda: states(observed).count("connected") == 3, 8, "G3 | it is not renewed")

    observed = play(
        exchange,
        script,
        trades("A"),
        renewal=37,
        wall_clock=wall,
        reconnect_delay=5.0,
    )
    downs = [d for s, d in observed.states if s == "disconnected"]
    ups = [at for s, at in observed.moments if s == "connected"]
    assert len(downs) == 2, "G3 | not once"
    for up, down in zip(ups, downs, strict=False):
        found = re.fullmatch(r"SessionRotation: planned reconnection at (\d\d):37 UTC", down)
        assert found, f"G3 | it did not end at its minute: {down}"
        # the hour it says, the first one from 22 h after the session was open
        at = (up + timedelta(hours=22)).replace(minute=37, second=0, microsecond=0)
        while at.hour != int(found[1]):
            at += timedelta(hours=1)
        assert at - up <= timedelta(hours=23.5), "G3 | a session of more than 23.5 h"
    gaps = [
        up[1] - down[1]
        for down, up in zip(observed.moments[1:], observed.moments[2:], strict=False)
        if down[0] == "disconnected"
    ]
    # 5 s of wait would be more than three days of this clock
    assert max(gaps) < timedelta(days=1), "G3 | a planned renewal waited as a failure"


def test_a_session_too_short_to_have_its_minute_is_refused() -> None:
    with pytest.raises(ValueError, match="shorter than an hour"):
        PublicStream(
            "SPOT",
            trades("A"),
            on_message=lambda _message, _at: None,
            pacer=ConnectionPacer(),
            max_session_seconds=3599.0,
            renewal=37,
        )


def test_a_renewal_does_not_wait_for_the_answer_to_the_closing() -> None:
    """KuCoin does not answer it: with the wait, five seconds without data every day."""
    closing: list[float] = []

    class Deaf(Exchange):
        async def handler(self, connection: ServerConnection) -> None:
            if not self.topics:
                write = connection.transport.write

                def lost(data: Any) -> None:
                    if bytes(data)[:1] != b"\x88":  # its close frame never leaves
                        write(data)

                connection.transport.write = lost
                connection.transport.write_eof = lambda: None  # nor does it end its side
            await super().handler(connection)

    exchange = Deaf()
    wall = Wall(datetime(2026, 12, 25, 2, 36, 59, tzinfo=UTC), 1.0)

    async def script(_stream: PublicStream, observed: Observed) -> None:
        await until(lambda: states(observed).count("connected") == 2, 8, "G3 | it is not renewed")
        closing.append(time.monotonic())

    # with an hour at most, it ends at the next minute 37: in a second
    observed = play(
        exchange, script, trades("A"), renewal=37, wall_clock=wall, max_session_seconds=3600.0
    )
    down = next(at for s, at in observed.moments if s == "disconnected")
    up = [at for s, at in observed.moments if s == "connected"][1]
    assert up - down < timedelta(seconds=2), "G3 | the new connection waited for the old one"
