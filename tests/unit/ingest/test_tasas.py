"""The settled funding rate, about a minute after its T_k (02 §7.6.3, rule ``G4``): asked for
until it comes, stored with the first answer that brings it, and never for ever."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.ingest.alimento import Alta
from kbot.ingest.service import CANDLES_WEIGHT, SETTLED_PER_STEP, Recorder
from kbot.ingest.sinks import MemorySink
from kbot.ingest.tasas import EVERY, FIRST, LIMIT, TasasEsperadas
from kbot.kucoin.ratelimit import RestRateLimiter
from kbot.kucoin.rest import KucoinRestClient
from kbot.kucoin.routes import ROUTES
from tests.unit.ingest.fake_kucoin import FakeKucoin
from tests.unit.ingest.messages import trade

TK = datetime(2026, 12, 25, 8, tzinfo=UTC)
SEC = timedelta(seconds=1)
HOURS = timedelta(hours=8)
Factory = Callable[..., KucoinRestClient]


def test_it_is_asked_for_from_its_first_moment_until_it_comes() -> None:
    wait = TasasEsperadas()
    wait.anunciada("A", TK)
    assert wait.pedir(TK + FIRST - SEC, {"A"}, 5) == [], "G4 | before it can be there"
    assert wait.pedir(TK + FIRST, {"A"}, 5) == [("A", TK)]
    wait.anunciada("A", TK)  # the predicted rate of the next ten minutes says the same
    assert wait.pedir(TK + FIRST + EVERY - SEC, {"A"}, 5) == [], "G4 | asked for without a pause"
    assert wait.pedir(TK + FIRST + EVERY, {"A"}, 5) == [("A", TK)], "G4 | asked for only once"
    wait.llegada("A", TK)
    assert wait.pedir(TK + FIRST + 9 * EVERY, {"A"}, 5) == [], "G4 | it had come"
    wait.anunciada("A", TK)
    assert wait.pedir(TK + FIRST + 9 * EVERY, {"A"}, 5) == [], "G4 | it had come, again"


def test_one_that_never_comes_is_let_go_and_the_next_one_is_not() -> None:
    wait = TasasEsperadas()
    wait.anunciada("A", TK)
    wait.anunciada("A", TK + HOURS)
    now, asked = TK, 0
    while now < TK + timedelta(hours=2):
        asked += len(wait.pedir(now, {"A"}, 5))
        now += SEC
    assert asked == (LIMIT - FIRST) / EVERY, "G4 | for ever, or not enough"
    assert wait.pedir(TK + HOURS + FIRST, {"A"}, 5) == [("A", TK + HOURS)]


def test_a_contract_that_is_not_recorded_any_more_is_let_go() -> None:
    wait = TasasEsperadas()
    wait.anunciada("A", TK)
    assert wait.pedir(TK + FIRST, set(), 5) == [], "G4 | one that is not recorded"
    assert wait.pedir(TK + FIRST, {"A"}, 5) == [], "G4 | it was not let go"


def test_a_calendar_that_changes_leaves_each_moment_with_its_own_wait() -> None:
    """KuCoin takes a contract from a funding every 8 h to one every 4, or back. The T_k that is
    not announced any more is asked for all the same, and let go at its time."""
    sooner = TK - HOURS / 2
    wait = TasasEsperadas()
    wait.anunciada("A", TK)
    wait.anunciada("A", sooner)
    assert wait.pedir(sooner + FIRST, {"A"}, 5) == [("A", sooner)], "G4 | the new moment"
    wait.llegada("A", sooner)
    assert wait.pedir(TK + FIRST, {"A"}, 5) == [("A", TK)], "G4 | the later one was let go"

    wait = TasasEsperadas()
    wait.anunciada("A", sooner)
    wait.anunciada("A", TK)  # the one of before does not exist any more
    asked = [t for k in range(400) for _, t in wait.pedir(sooner + k * EVERY, {"A"}, 5)]
    assert set(asked) == {sooner}, "G4 | one that is not announced any more"
    assert len(asked) == (LIMIT - FIRST) / EVERY, "G4 | it was not let go at its time"
    assert wait.pedir(TK + FIRST, {"A"}, 5) == [("A", TK)], "G4 | the new moment"


@given(
    delays=st.lists(st.integers(0, 400), min_size=1, max_size=20),
    start=st.integers(-900, 600),
    most=st.integers(1, 7),
)
@settings(max_examples=150, deadline=None)
def test_each_rate_comes_with_the_first_question_after_it_appears(
    delays: list[int], start: int, most: int
) -> None:
    """A recorder that starts at any second around a T_k and steps every second."""
    wait = TasasEsperadas()
    names = {f"C{k}": TK + d * SEC for k, d in enumerate(delays)}
    came: dict[str, datetime] = {}
    questions: Counter[str] = Counter()
    now = TK + start * SEC
    begun = now
    while now < TK + LIMIT + 60 * SEC:
        if (now - begun) % timedelta(minutes=10) == timedelta(0):
            following = TK if now < TK else TK + HOURS
            for name in names:
                wait.anunciada(name, following)
                wait.anunciada(name, following - HOURS)
        asked = wait.pedir(now, set(names), most)
        assert len(asked) <= most and len(set(asked)) == len(asked), "G4 | too many at once"
        for name, moment in asked:
            assert moment == TK, "G4 | another T_k"
            questions[name] += 1
            if now >= names[name]:
                assert name not in came, "G4 | asked for after it came"
                came[name] = now
                wait.llegada(name, moment)
        now += SEC
    # Each round of all of them takes its steps, and each one has its pause.
    worst = max(EVERY, -(-len(names) // most) * SEC) + -(-len(names) // most) * SEC
    for name, there in names.items():
        assert name in came, "G4 | it never came"
        first = max(there, TK + FIRST, begun)
        assert came[name] - first <= worst, "G4 | later than the next question"
        assert questions[name] <= (LIMIT - FIRST) / EVERY, "G4 | too many questions"


APPEARS = TK + 57 * SEC
NAMES = [f"C{k}USDTM" for k in range(8)]
Script = Callable[[Recorder, MemorySink, RestRateLimiter, datetime], None]
Reply = Callable[[httpx.Response, datetime], httpx.Response]


def record(
    test_client: Factory,
    start: int,
    script: Script = lambda *_: None,
    reply: Reply = lambda answer, _: answer,
) -> tuple[MemorySink, list[tuple[str, datetime]]]:
    """A recorder from ``start`` seconds after the T_k to three minutes after it, a step every
    second, with what ``script`` does before each one. Returns what it stored, and what it
    asked for out of the sweep, that ``reply`` may answer in another way. A step that waits for
    the budget fails."""
    clock = [TK + start * SEC]
    asked: list[tuple[str, datetime]] = []

    class Kucoin(FakeKucoin):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            now, q = clock[0], dict(request.url.params)
            data: Any
            if request.url.path.endswith("/market/funding-rate"):
                following = TK if now < TK else TK + HOURS
                data = [
                    {
                        "symbol": q["symbol"],
                        "nextFundingRate": "0.0009",
                        "fundingTime": int(following.timestamp() * 1000),
                        "fundingRateCap": "0.003",
                        "fundingRateFloor": "-0.003",
                        "currentGranularity": 28800000,
                        "newGranularity": 28800000,
                        "newGranularityStartTime": 1750147200000,
                    }
                ]
            elif request.url.path.endswith("/market/funding-rate-history"):
                stamp = int(TK.timestamp() * 1000)
                there = now >= APPEARS and int(q["startAt"]) <= stamp <= int(q["endAt"])
                data = {
                    "symbol": q["symbol"],
                    "list": [{"fundingRate": "0.0001", "ts": stamp}] if there else [],
                }
                if q["startAt"] == q["endAt"]:  # the sweep asks for a day
                    asked.append((q["symbol"], now))
                    return reply(httpx.Response(200, json={"code": "200000", "data": data}), now)
            else:
                return await super().handle_async_request(request)
            return httpx.Response(200, json={"code": "200000", "data": data})

    async def waits(_seconds: float) -> None:
        raise AssertionError("G4 | a step waited for the budget")

    sink = MemorySink()
    fake = Kucoin(spot=["BTC-USDT"], futures=NAMES)
    budget = RestRateLimiter(clock=lambda: clock[0].timestamp(), sleep=waits)
    recorder = Recorder(sink, rest=test_client(fake, budget))

    async def go() -> None:
        await recorder.startup(clock[0])
        core = recorder.core
        assert core is not None
        for market in ("SPOT", "FUTURES"):
            core.on_state(market, "connected", clock[0], "wss://...")
        while clock[0] < TK + timedelta(minutes=3):
            clock[0] += SEC
            script(recorder, sink, budget, clock[0])
            await recorder.step(clock[0])

    asyncio.run(go())
    return sink, asked


@pytest.mark.parametrize("start", [-180, 10, 120])
def test_the_recorder_stores_it_as_soon_as_kucoin_gives_it(
    test_client: Factory, start: int
) -> None:
    """Started before the T_k, just after it, and when KuCoin already gives its rate: then the
    sweep of the start brings it, and nobody asks for it again."""
    sink, asked = record(test_client, start)
    stored = [f for f in sink.funding if f.kind == "liquidado"]
    assert Counter(f.symbol for f in stored) == Counter(NAMES), "G4 | not each one once"
    assert {(f.funding_time, f.rate) for f in stored} == {(TK, Decimal("0.0001"))}, "G4 | other"
    if start == 120:
        assert not asked, "G4 | asked for what the sweep had brought"
        return
    assert max(at for _, at in asked) <= APPEARS + EVERY + 2 * SEC, "G4 | late, or for ever"
    each = Counter(at for _, at in asked)
    assert max(each.values()) <= SETTLED_PER_STEP, "G4 | a step that asks for all of them"


@pytest.mark.parametrize("blocked", [False, True])
def test_it_leaves_the_budget_to_the_candles(test_client: Factory, blocked: bool) -> None:
    """With the budget used up, or refused by KuCoin, no step waits for a rate (``record``
    fails if one does), and what a candle of each instrument needs is always left."""
    free = TK + 75 * SEC
    rooms: list[tuple[datetime, float]] = []

    def script(_: Recorder, __: MemorySink, budget: RestRateLimiter, now: datetime) -> None:
        if now == TK + 40 * SEC and blocked:
            budget._block_for((free - now).total_seconds())
        if now == free - 30 * SEC and not blocked:  # what is spent weighs 30 s
            budget._spent.append((now.timestamp(), int(budget.room()) - CANDLES_WEIGHT - 4))
        if now >= TK + 40 * SEC:
            rooms.append((now, budget.room()))

    sink, asked = record(test_client, -180, script)
    late = [at for _, at in asked if at >= free]
    assert late, "G4 | not asked for with the budget free again"
    if blocked:
        assert min(at for _, at in asked) == free, "G4 | asked for with the budget blocked"
    else:
        between = [at for _, at in asked if free - 30 * SEC <= at < free]
        assert not between, "G4 | it took what is of the candles"
    assert min(room for at, room in rooms if at >= free) >= CANDLES_WEIGHT
    stored = Counter(f.symbol for f in sink.funding if f.kind == "liquidado")
    assert stored == Counter(NAMES), "G4 | not each one once"


@pytest.mark.parametrize("tight", [False, True])
@pytest.mark.parametrize("answer", ["overload", "quota", "used"])
def test_one_that_closes_the_budget_leaves_the_rest_for_later(
    test_client: Factory, answer: str, tight: bool
) -> None:
    """F5E3D-01, with eight contracts due: the first question is refused, or its answer says that
    the share of the IP is used. There is one attempt, no step waits (``record``), nobody asks
    while the budget is closed, and what the candles need was never spent."""
    used = {"gw-ratelimit-limit": "2000", "gw-ratelimit-reset": "20000"}
    used["gw-ratelimit-remaining"] = "0" if answer == "quota" else "900"
    rooms: list[float] = []

    def script(_: Recorder, __: MemorySink, budget: RestRateLimiter, now: datetime) -> None:
        if tight and now == TK + FIRST:  # only for the candles and one question
            question = ROUTES["uta.v2.funding_history"].weight
            spent = int(budget.room()) - CANDLES_WEIGHT - question
            budget._spent.append((now.timestamp(), spent))
        since = now.timestamp() - 30
        rooms.append(budget.capacity - sum(w for at, w in budget._spent if at > since))

    def reply(given: httpx.Response, now: datetime) -> httpx.Response:
        if len(asked_at) > 0:
            return given
        asked_at.append(now)
        if answer == "used":
            return httpx.Response(200, content=given.content, headers=used)
        refused = {"code": "429000", "msg": "refused"}
        return httpx.Response(429, json=refused, headers=used if answer == "quota" else {})

    asked_at: list[datetime] = []
    sink, asked = record(test_client, -180, script, reply)
    assert asked_at == [TK + FIRST], "G4 | the first question was not at its time"
    # 5 s of an overload, or the 20 s of the headers and a margin; and what was spent weighs 30 s
    closed = 30 if tight else 5 if answer == "overload" else 21
    assert asked[1][1] - asked[0][1] == closed * SEC, "G4 | not as soon as there is budget again"
    assert asked[1][0] != asked[0][0], "G4 | not the one waiting longest"
    assert min(rooms) >= CANDLES_WEIGHT, "G4 | it took what is of the candles"
    stored = Counter(f.symbol for f in sink.funding if f.kind == "liquidado")
    assert stored == Counter(NAMES), "G4 | not each one once"


def test_a_contract_out_of_the_universe_still_covered_has_its_rate(test_client: Factory) -> None:
    """A position open keeps its contract recorded (§7.3.3): its funding is charged too. One
    that nobody covers is not asked for."""
    leaves = TK - 60 * SEC

    def script(recorder: Recorder, sink: MemorySink, _: RestRateLimiter, now: datetime) -> None:
        if now == leaves - 30 * SEC:
            for market in ("SPOT", "FUTURES"):
                recorder._on_state(market, "connected", now - 0.9 * SEC, "wss://...")
            at = now - 0.8 * SEC
            recorder._on_message("FUTURES", trade("FUTURES", NAMES[0], at), at)
            sink.feed_altas.append(Alta(1, "FUTURES", NAMES[0], at + SEC / 2))
        if now == leaves:
            core = recorder.core
            assert core is not None
            stay = [s for s in core.specs if s.symbol not in NAMES[:2]]
            recorder._tomorrow = (now, stay)
            recorder._switch_day(now)
            assert {s.symbol for s in core.specs} & set(NAMES[:2]) == {NAMES[0]}

    sink, asked = record(test_client, -180, script)
    stored = Counter(f.symbol for f in sink.funding if f.kind == "liquidado")
    assert stored == Counter(set(NAMES) - {NAMES[1]}), "G4 | not those that are recorded"
    assert NAMES[0] in {name for name, _ in asked}, "G4 | the one that is covered"
