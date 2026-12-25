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

from kbot.ingest.service import SETTLED_PER_STEP, Recorder
from kbot.ingest.sinks import MemorySink
from kbot.ingest.tasas import EVERY, FIRST, LIMIT, TasasEsperadas
from kbot.kucoin.ratelimit import RestRateLimiter
from kbot.kucoin.rest import KucoinRestClient
from tests.unit.ingest.fake_kucoin import FakeKucoin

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


@pytest.mark.parametrize("start", [-180, 10, 120])
def test_the_recorder_stores_it_as_soon_as_kucoin_gives_it(
    test_client: Factory, start: int
) -> None:
    """Started before the T_k, just after it, and when KuCoin already gives its rate: then the
    sweep of the start brings it, and nobody asks for it again."""
    clock = [TK + start * SEC]
    appears = TK + 57 * SEC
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
                if q["startAt"] == q["endAt"]:  # the sweep asks for a day
                    asked.append((q["symbol"], now))
                stamp = int(TK.timestamp() * 1000)
                there = now >= appears and int(q["startAt"]) <= stamp <= int(q["endAt"])
                data = {
                    "symbol": q["symbol"],
                    "list": [{"fundingRate": "0.0001", "ts": stamp}] if there else [],
                }
            else:
                return await super().handle_async_request(request)
            return httpx.Response(200, json={"code": "200000", "data": data})

    names = [f"C{k}USDTM" for k in range(8)]
    sink = MemorySink()
    fake = Kucoin(spot=["BTC-USDT"], futures=names)
    budget = RestRateLimiter(pool_weight=10**6)
    recorder = Recorder(sink, rest=test_client(fake, budget))

    async def go() -> None:
        await recorder.startup(clock[0])
        core = recorder.core
        assert core is not None
        for market in ("SPOT", "FUTURES"):
            core.on_state(market, "connected", clock[0], "wss://...")
        while clock[0] < TK + timedelta(minutes=3):
            clock[0] += SEC
            await recorder.step(clock[0])

    asyncio.run(go())
    stored = [f for f in sink.funding if f.kind == "liquidado"]
    assert Counter(f.symbol for f in stored) == Counter(names), "G4 | not each one once"
    assert {(f.funding_time, f.rate) for f in stored} == {(TK, Decimal("0.0001"))}, "G4 | other"
    if start == 120:
        assert not asked, "G4 | asked for what the sweep had brought"
        return
    assert max(at for _, at in asked) <= appears + EVERY + 2 * SEC, "G4 | late, or for ever"
    each = Counter(at for _, at in asked)
    assert max(each.values()) <= SETTLED_PER_STEP, "G4 | a step that asks for all of them"
