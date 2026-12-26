"""The minutes without trades that a list shows (02 §7.6.4): what a list says of a minute, and the
laps of requests of the recorder. The rule, as "G5 | what failed", is of 02 §7.6.7.

The time is simulated, as in ``test_comisiones``: a loop that jumps to its next timer."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import httpx
import psycopg
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.core.clock import SystemClock
from kbot.ingest.service import CANDLES_WEIGHT, Recorder
from kbot.ingest.silencios import (
    HORIZONTE,
    INTERPRETE,
    PRIMERA,
    Dice,
    Minuto,
    Prueba,
    Publica,
    Silencios,
    juzgar,
    leer,
)
from kbot.ingest.sinks import MemorySink
from kbot.kucoin.ratelimit import RestRateLimiter
from kbot.kucoin.rest import KucoinRestClient
from tests.unit.ingest.fake_kucoin import FakeKucoin
from tests.unit.ingest.test_comisiones import SimulatedLoop

SEC = timedelta(seconds=1)
MIN = timedelta(minutes=1)
START = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
BASE = int(START.timestamp()) * 10**9
QUIETO = ("SPOT", "CALLADO-USDT")
Factory = Callable[..., KucoinRestClient]


def check(good: bool, what: str) -> None:
    assert good, f"G5 | {what}"


def at(seconds: float, sequence: int = 0) -> Publica:
    return Publica(BASE + round(seconds * 10**9), sequence or round(seconds * 1000) + 10**6)


def rows(trades: list[Publica]) -> dict[str, Any]:
    return {
        "tradeType": "SPOT",
        "list": [
            {
                "sequence": t.secuencia,
                "tradeId": str(t.secuencia),
                "price": "1.5",
                "size": "2",
                "side": "SELL",
                "ts": t.ts,
            }
            for t in trades
        ],
    }


# What a list says ------------------------------------------------------------------------------

MINUTES = 6
# a history of trades around the borders of the minutes and anywhere else, in nanoseconds
INSTANT = st.one_of(
    st.integers(0, MINUTES * 60 * 10**9 - 1),
    st.builds(lambda k, d: max(0, k * 60 * 10**9 + d), st.integers(0, MINUTES), st.integers(-2, 2)),
)


@given(
    history=st.lists(INSTANT, max_size=14, unique=True),
    most=st.integers(1, 14),
    late=st.integers(0, 5),
    order=st.randoms(use_true_random=False),
    repeated=st.booleans(),
)
@settings(max_examples=600, deadline=None)
def test_a_list_without_jumps_never_credits_a_minute_with_trades(
    history: list[int], most: int, late: int, order: Any, repeated: bool
) -> None:
    """A list that comes late, cut at its two ends, in any order and with trades repeated: what
    it credits is what it can, and never a minute with a trade."""
    whole = [Publica(BASE + ns, k) for k, ns in enumerate(sorted(history), start=1)]
    shown = whole[: len(whole) - late][-most:]
    given_list = shown * (2 if repeated else 1)
    order.shuffle(given_list)
    read = leer(rows(given_list), "SPOT")
    if read is None:
        raise AssertionError(f"G5 | a good list is not read: {given_list}")
    for k in range(MINUTES):
        minute = START + k * MIN
        first, last = BASE + k * 60 * 10**9, BASE + (k + 1) * 60 * 10**9
        inside = [t for t in whole if first <= t.ts < last]
        before = [t for t in shown if t.ts < first]
        after = [t for t in shown if t.ts >= last]
        seen = [t for t in shown if first <= t.ts < last]
        said = juzgar(read, minute)
        check(not (said.dice is Dice.ACREDITA and inside), f"credited with {inside}: {shown}")
        expected = (
            Dice.CON_OPERACIONES
            if seen
            else Dice.ACREDITA
            if before and after
            else Dice.TARDE
            if shown and not before
            else Dice.ESPERA
        )
        check(said.dice is expected, f"{said.dice} and not {expected}: minute {k} of {shown}")
        around = (before[-1], after[0]) if expected is Dice.ACREDITA else (None, None)
        check((said.antes, said.despues) == around, f"the ones around it: {said}, not {around}")


def test_a_list_with_a_jump_credits_what_it_should_not() -> None:
    """``lista_sin_saltos`` is a supposition, not a proof: KuCoin could leave one out, and then
    the minute is credited with a trade in it. Nobody should read G5 as a guarantee."""
    history = [at(-30), at(30), at(90)]
    check(juzgar(history, START).dice is Dice.CON_OPERACIONES, "with all of them")
    check(juzgar([history[0], history[2]], START).dice is Dice.ACREDITA, "without that one")


@pytest.mark.parametrize(
    "broken",
    [
        None,
        [],
        {"tradeType": "SPOT"},
        {"tradeType": "SPOT", "list": None},
        {"tradeType": "FUTURES", "list": []},
        *(
            rows([at(-30), at(90)]) | {"list": [*rows([at(-30), at(90)])["list"], bad]}
            for bad in (
                None,
                "x",
                {},
                {"sequence": 5},
                {"ts": BASE},
                {"ts": str(BASE), "sequence": 5},
                {"ts": BASE, "sequence": "5"},
                {"ts": BASE + 0.5, "sequence": 5},
                {"ts": True, "sequence": 5},
                {"ts": 0, "sequence": 5},
                {"ts": 2**63, "sequence": 5},
                {"ts": BASE, "sequence": -1},
            )
        ),
    ],
)
def test_a_list_that_is_not_understood_says_nothing(broken: Any) -> None:
    """With one trade that cannot be read, it could be the one of the minute."""
    check(leer(broken, "SPOT") is None, f"read: {broken}")


def test_an_empty_list_waits() -> None:
    check(leer(rows([]), "SPOT") == [], "not read")
    check(juzgar([], START).dice is Dice.ESPERA, "it says something")


# The laps of the recorder ------------------------------------------------------------------------


@dataclass
class World:
    """An instrument, its trades, KuCoin's list of them and the recorder, second by second."""

    test_client: Factory
    history: list[Publica]
    delay: float = 0.0  # of the list, in seconds
    most: int = 100
    hidden: set[Publica] = field(default_factory=set)  # those that the list leaves out
    late: dict[Minuto, datetime] = field(default_factory=dict)  # when the base knows a trade
    unseen: set[Minuto] = field(default_factory=set)  # of those, not by who looks for minutes
    broken: Callable[[str, datetime], str] = lambda _what, _now: ""
    kept: dict[datetime, tuple[datetime, Prueba]] = field(default_factory=dict)
    asked: list[tuple[str, datetime]] = field(default_factory=list)
    looked: list[tuple[datetime, datetime, datetime]] = field(default_factory=list)
    rooms: list[float] = field(default_factory=list)
    steps: list[tuple[datetime, datetime]] = field(default_factory=list)
    others: tuple[tuple[str, str], ...] = ()
    loop: SimulatedLoop = field(default_factory=SimulatedLoop)

    def now(self) -> datetime:
        return START + timedelta(seconds=self.loop.time())

    def shown(self) -> list[Publica]:
        limit = BASE + round((self.loop.time() - self.delay) * 10**9)
        return [t for t in self.history if t.ts <= limit and t not in self.hidden][-self.most :]

    def quiet(self, minute: datetime) -> bool:
        first = round((minute - START).total_seconds()) * 10**9 + BASE
        return not any(first <= t.ts < first + 60 * 10**9 for t in self.history)

    def recorder(self, limiter: RestRateLimiter) -> Recorder:
        world = self

        class Kucoin(FakeKucoin):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                q = dict(request.url.params)
                world.rooms.append(limiter.room())
                world.asked.append((q["symbol"], world.now()))
                how = world.broken("rest", world.now()) or world.broken(q["symbol"], world.now())
                if how == "falla":
                    raise httpx.ConnectError("no network (simulated)")
                if how == "cuelga":
                    await asyncio.sleep(75)
                if how == "ilegible":
                    return httpx.Response(200, json={"code": "200000", "data": {"list": 1}})
                body = {"code": "200000", "data": rows(world.shown())}
                return httpx.Response(200, json=body)

        class Base(MemorySink):
            def quiet_candidates(
                self, since: datetime, until: datetime, skip: frozenset[Minuto]
            ) -> list[Minuto]:
                world.looked.append((world.now(), since, until))
                if world.broken("lee", world.now()):
                    raise psycopg.OperationalError("no base (simulated)")
                found = []
                for pair in (QUIETO, *world.others):
                    for k in range(math.ceil((until - START) / MIN)):
                        minute = START + k * MIN
                        key = (*pair, minute)
                        known = world.late.get(key)
                        if (
                            minute not in world.kept
                            and key not in skip
                            and (known is None or world.now() < known or key in world.unseen)
                            and minute + MIN <= until
                            and minute >= since
                        ):
                            found.append(key)
                return found

            def record_quiet(self, prueba: Prueba) -> dict[str, str]:
                if world.broken("guarda", world.now()):
                    raise psycopg.OperationalError("no base (simulated)")
                said = {}
                for minute, _, _ in prueba.minutos:
                    known = world.late.get((prueba.market, prueba.symbol, minute))
                    if known is not None and world.now() >= known:
                        said[minute.isoformat()] = "con_operaciones"
                    else:
                        world.kept.setdefault(minute, (world.now(), prueba))
                        said[minute.isoformat()] = "acreditado"
                return said

        rest = self.test_client(Kucoin(spot=[], futures=[]), limiter, clock=self)
        recorder = Recorder(Base(), rest=rest)
        recorder._silencios = Silencios(rest, self, CANDLES_WEIGHT)
        return recorder

    def run(
        self, seconds: int, deaths: tuple[int, ...] = (), spent: tuple[int, int] | None = None
    ) -> None:
        """The part of its step of a recorder that dies and starts again at each of ``deaths``.
        ``spent``: what the candles take of the budget, and at which second."""

        async def go() -> None:
            limiter = RestRateLimiter(clock=lambda: self.now().timestamp(), sleep=asyncio.sleep)
            recorder = self.recorder(limiter)
            for second in range(seconds):
                await asyncio.sleep(max(0.0, second - self.loop.time()))
                if spent is not None and second == spent[0]:
                    limiter._spent.append((self.now().timestamp(), spent[1]))
                if second in deaths:
                    assert recorder._silencios is not None
                    recorder._silencios.parar()
                    recorder = self.recorder(limiter)
                began = self.now()
                try:
                    await recorder._quiet_minutes(began)
                except psycopg.Error as error:
                    raise AssertionError(f"G5 | the step fails with the base: {error}") from error
                self.steps.append((began, self.now()))
            assert recorder._silencios is not None
            recorder._silencios.parar()
            await asyncio.sleep(0)

        try:
            self.loop.run_until_complete(go())
        finally:
            self.loop.close()


@pytest.fixture(autouse=True)
def _no_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def at_once(function: Callable[..., Any], *args: Any) -> Any:
        return function(*args)

    monkeypatch.setattr("kbot.ingest.service.asyncio.to_thread", at_once)


def test_a_minute_waits_for_the_next_trade(test_client: Factory) -> None:
    """Half a minute after it ends, and then once a minute, until a list has one of after it."""
    world = World(test_client, [at(-20), at(200)], delay=5)
    world.run(400)
    first = [t for _, t in world.asked]
    check(first[:4] == [START + k * MIN + PRIMERA for k in (1, 2, 3, 4)], f"asked at {first}")
    for k in range(3):  # until 3:20 there is nothing; the lap of 3:30 has it
        when, proof = world.kept.get(START + k * MIN, (START, None))
        check(proof is not None, f"minute {k} without its credit: {world.kept}")
        check(when - (START + 210 * SEC) <= 2 * SEC, f"minute {k}, credited at {when}")
    check(START + 3 * MIN not in world.kept, "the minute of the trade, credited")
    check(START + 4 * MIN not in world.kept, "a minute without one of after it, credited")


def test_what_is_written_is_what_came(test_client: Factory) -> None:
    world = World(test_client, [at(-20, 5), at(-10, 6), at(70, 7), at(75, 8)])
    world.run(100)
    _, proof = world.kept.get(START, (START, None))
    check(proof is not None, f"not credited in its first lap: {world.kept}")
    assert proof is not None
    given = proof.pedido()
    check(given["market"] == "SPOT" and given["symbol"] == QUIETO[1], f"of {given['symbol']}")
    check(given["interpreter"] == INTERPRETE, "who read it")
    check(
        given["minutes"] == [{"minute": START.isoformat(), "before": "6", "after": "7"}],
        f"its minutes: {given['minutes']}",
    )
    came = httpx.Response(200, json={"code": "200000", "data": rows(world.history)}).text
    check(given["body"] == came, f"its answer: {given['body']}")
    asked, received = (datetime.fromisoformat(given[k]) for k in ("requested_at", "received_at"))
    check(START + MIN + PRIMERA <= asked <= received <= world.now(), f"{asked}, {received}")


@pytest.mark.parametrize(
    ("history", "most", "why"),
    [
        ([at(-20), at(30), at(70)], 100, "it has a trade"),
        ([at(-20), at(30)], 100, "it has a trade, and nothing after it"),
        ([at(-20), at(61), at(62), at(63)], 3, "the list does not go back that far"),
    ],
)
def test_a_minute_that_no_list_will_credit_is_left(
    test_client: Factory, history: list[Publica], most: int, why: str
) -> None:
    """If it had a trade and another list left it out, it would be credited."""
    world = World(test_client, history, most=most)
    world.late = {(*QUIETO, START + k * MIN): START for k in range(1, 20)}  # only the first one
    world.run(400)
    check(START not in world.kept, f"credited: {why}")
    check(len(world.asked) == 1, f"asked {len(world.asked)} times: {why}")


def test_one_request_for_all_the_minutes_of_an_instrument(test_client: Factory) -> None:
    others = (("SPOT", "OTRO-USDT"), ("FUTURES", "XBTUSDTM"))
    world = World(test_client, [at(-20)], others=others)
    world.run(400)
    laps = {k: [s for s, t in world.asked if START + k * MIN <= t < START + (k + 1) * MIN]
            for k in range(7)}  # fmt: skip
    check(laps[0] == [], f"before any minute has ended: {laps[0]}")
    wanted = sorted([QUIETO[1], "OTRO-USDT", "XBTUSDTM"])
    check(all(sorted(laps[k]) == wanted for k in range(1, 6)), f"{laps}")


def test_with_nothing_to_look_at_nothing_is_asked(test_client: Factory) -> None:
    world = World(test_client, [at(-20)])
    world.late = {(*QUIETO, START + k * MIN): START for k in range(20)}
    world.run(400)
    check(not world.asked, f"asked: {world.asked}")
    looks = [when for when, _, _ in world.looked]
    check(looks == [START, *(START + k * MIN + PRIMERA for k in range(7))], f"it looks at {looks}")


@pytest.mark.parametrize("unseen", [False, True])
def test_a_trade_that_the_list_left_out_is_told(
    test_client: Factory, capsys: pytest.CaptureFixture[str], unseen: bool
) -> None:
    """The base knows it by another way: the minute is not credited, nor asked for again."""
    world = World(test_client, [at(-20), at(30), at(70)], hidden={at(30)})
    key = (*QUIETO, START)
    # known between the look at the minutes and what the base does with the list
    world.late = {(*QUIETO, START + k * MIN): START for k in range(1, 20)}
    world.late[key] = START + MIN + PRIMERA + 0.5 * SEC
    world.unseen = {key} if unseen else set()
    world.run(400)
    check(not world.kept, f"credited: {world.kept}")
    check(len(world.asked) == 1, f"asked {len(world.asked)} times")
    told = [line for line in capsys.readouterr().out.splitlines() if "with_a_gap" in line]
    as_error = ("[error", '"level": "error"')  # as the console says it, and as a service does
    check(len(told) == 1 and any(x in told[0] for x in as_error), f"nobody says it: {told}")


def test_the_candles_keep_their_part_of_the_budget(test_client: Factory) -> None:
    """What they took just before the lap leaves only their part: the list waits for it."""
    world = World(test_client, [at(-20), at(70)])
    capacity = RestRateLimiter().capacity
    world.run(200, spent=(89, int(capacity - CANDLES_WEIGHT)))
    check(START in world.kept, "it never came")
    check(min(world.rooms) >= CANDLES_WEIGHT, f"what it left: {world.rooms}")
    first = world.asked[0][1]
    check(first >= START + 119 * SEC, f"it did not wait for the budget: {first}")


def test_an_instrument_that_fails_does_not_stop_the_others(test_client: Factory) -> None:
    others = (("SPOT", "OTRO-USDT"),)
    world = World(test_client, [at(-20), at(70)], others=others)
    world.broken = lambda what, _: "falla" * (what == QUIETO[1])
    world.run(100)
    check([s for s, _ in world.asked] == [QUIETO[1], "OTRO-USDT"], f"asked: {world.asked}")
    kept = [(p.market, p.symbol) for _, p in world.kept.values()]
    check(kept == [*others], f"credited: {kept}")


def test_the_whole_recorder_asks_for_them_and_stops_with_it(
    test_client: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    class Kucoin(FakeKucoin):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if dict(request.url.params).get("symbol") != QUIETO[1]:
                return await super().handle_async_request(request)
            ran.append("asked")
            try:
                await asyncio.sleep(3600)
            finally:
                ran.append("cancelled")
            raise AssertionError("G5 | nobody stops it")

    class Base(MemorySink):
        def quiet_candidates(self, *_: Any) -> list[Minuto]:
            return [(*QUIETO, START)]

    monkeypatch.setattr(Recorder, "_open_streams", lambda *_: [])
    fake = Kucoin(spot=["BTC-USDT"], futures=["XBTUSDTM"])
    recorder = Recorder(Base(), rest=test_client(fake, RestRateLimiter(pool_weight=10**6)))

    async def go() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(2.5, stop.set)
        try:
            await asyncio.wait_for(recorder.run(stop), timeout=20)
        except AttributeError as error:
            raise AssertionError(f"G5 | the recorder has no laps: {error}") from error
        await asyncio.sleep(0)
        ran.append("over")  # before the loop ends what is left

    asyncio.run(go())
    check(ran == ["asked", "cancelled", "over"], f"its lap: {ran}")


def test_the_step_never_waits_for_a_list(test_client: Factory) -> None:
    world = World(test_client, [at(-20), at(70)], broken=lambda w, _: "cuelga" * (w == "rest"))
    world.run(400)
    slow = [(a, b) for a, b in world.steps if b - a > SEC]
    check(not slow, f"steps that wait: {slow[:3]}")
    check(START in world.kept, "it never came")
    times = [t for _, t in world.asked]
    check(all(b - a >= 75 * SEC for a, b in pairwise(times)), f"{times}")


def test_two_days_and_no_more(test_client: Factory) -> None:
    """What is older is not looked for, nor remembered."""
    quiet = Silencios(test_client(FakeKucoin([], []), RestRateLimiter()), SystemClock(), 0)
    check(timedelta(days=2) == HORIZONTE, f"it looks at the last {HORIZONTE}")
    old, recent = START - HORIZONTE - MIN, START - HORIZONTE + MIN
    quiet.fuera = {(*QUIETO, old), (*QUIETO, recent)}
    since, until = quiet.empieza(START + 45 * SEC)
    check((since, until) == (START - HORIZONTE, START), f"from {since} to {until}")
    check(quiet.fuera == {(*QUIETO, recent)}, f"it remembers {quiet.fuera}")
    check(not quiet.toca(START + 89 * SEC) and quiet.toca(START + 90 * SEC), "its next lap")


FAULTS = st.lists(
    st.tuples(
        st.sampled_from(["rest", "lee", "guarda"]),
        st.integers(0, 900),
        st.integers(1, 200),
        st.sampled_from(["falla", "cuelga", "ilegible"]),
    ),
    max_size=5,
)


@given(
    times=st.lists(st.integers(-100, 1100), min_size=1, max_size=12, unique=True),
    delay=st.sampled_from([0.0, 1.6, 26.9]),
    most=st.sampled_from([2, 5, 100]),
    faults=FAULTS,
    deaths=st.lists(st.integers(1, 1000), max_size=3),
)
@settings(max_examples=200, deadline=None)
def test_whatever_fails_the_quiet_minutes_are_credited_and_no_other(
    times: list[int],
    delay: float,
    most: int,
    faults: list[tuple[str, int, int, str]],
    deaths: list[int],
) -> None:
    """Twenty minutes with faults and restarts: no minute with a trade is ever credited, and one
    without any is, in the first lap in which everything answers and the list shows it."""
    from tests import conftest

    end = 1300

    def broken(what: str, now: datetime) -> str:
        second = (now - START).total_seconds()
        hows = [how for w, a, n, how in faults if w == what and a <= second < a + n]
        return max(hows, default="")

    history = [at(s + 0.5) for s in sorted(times)]
    client = conftest.test_client.__wrapped__()  # type: ignore[attr-defined]
    world = World(client, history, delay=delay, most=most, broken=broken)
    world.run(end, tuple(deaths))
    check(all(world.quiet(m) for m in world.kept), f"with trades: {sorted(world.kept)}")
    check(all(b - a <= SEC for a, b in world.steps), "a step waits")
    for minute, (_, proof) in world.kept.items():
        given = next(row for row in proof.minutos if row[0] == minute)
        first = BASE + round((minute - START).total_seconds()) * 10**9
        check(given[1].ts < first and given[2].ts >= first + 60 * 10**9, f"{minute}: {given}")
    # the last fault, and the lap that it can hold
    clear = max([0, *(a + n for _, a, n, _ in faults), *deaths]) + 80
    for k in range(end // 60 - 1):
        minute = START + k * MIN
        if not world.quiet(minute) or minute in world.kept:
            continue
        # it is still asked for: no list of a lap from then on shows it
        for lap in range(k + 1, end // 60):
            second = lap * 60 + 30
            if second < clear or second > end - 5:
                continue
            limit = BASE + round((second - delay) * 10**9)
            shown = [t for t in history if t.ts <= limit][-most:]
            check(
                juzgar(shown, minute).dice is not Dice.ACREDITA,
                f"minute {k} was not credited by the list of {second}: {times}",
            )
