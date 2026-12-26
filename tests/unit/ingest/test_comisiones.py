"""The daily capture of the fees (02 §7.7.9): once a day, as many times as it takes, and without
ever touching what the recorder is for. The rule, as "PR13 | what failed", is of 02 §7.7.11.

The time is simulated: a loop that jumps to its next timer, so that days take no time."""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.capa.captura import FEE_PAGE, INDEX, VIP_TABLE, CapturaNoValida, identidades
from kbot.ingest import comisiones as module
from kbot.ingest.comisiones import (
    HORA,
    LIMITE,
    MIRA,
    REINTENTO,
    Comisiones,
    Recibida,
    observacion,
    tabla_vip,
    toca,
)
from kbot.ingest.service import CANDLES_WEIGHT, Recorder
from kbot.ingest.sinks import MemorySink
from kbot.kucoin.ratelimit import RestRateLimiter
from kbot.kucoin.rest import KucoinRestClient
from tests.unit.ingest.fake_kucoin import FakeKucoin
from tests.unit.test_calibracion_comisiones import PAGE

DAY = timedelta(days=1)
SEC = timedelta(seconds=1)
MIDNIGHT = datetime(2026, 12, 28, tzinfo=UTC)
DUE = MIDNIGHT + HORA
Factory = Callable[..., KucoinRestClient]


def check(good: bool, what: str) -> None:
    assert good, f"PR13 | {what}"


class SimulatedLoop(asyncio.SelectorEventLoop):
    """With nothing to run, its clock jumps to the next timer."""

    at = 0.0

    def time(self) -> float:
        return self.at

    def _run_once(self) -> None:
        timers: Any = self._scheduled  # type: ignore[attr-defined]
        while timers and timers[0]._cancelled:
            heapq.heappop(timers)._scheduled = False
        if timers and not self._ready:  # type: ignore[attr-defined]
            self.at = max(self.at, timers[0]._when)
        super()._run_once()  # type: ignore[misc]


@dataclass
class World:
    """KuCoin, its web page, the database and a clock, each of which fails when it is told."""

    test_client: Factory
    start: datetime = DUE - timedelta(hours=1)
    broken: Callable[[str, datetime], str] = lambda _what, _now: ""
    kept: list[dict[str, Any]] = field(default_factory=list)
    kept_at: list[datetime] = field(default_factory=list)
    asked: list[tuple[str, datetime]] = field(default_factory=list)
    rooms: list[float] = field(default_factory=list)
    loop: SimulatedLoop = field(default_factory=SimulatedLoop)

    def now(self) -> datetime:
        return self.start + timedelta(seconds=self.loop.time())

    async def thing(self, what: str) -> None:
        """It answers, fails or never ends."""
        self.asked.append((what, self.now()))
        how = self.broken(what, self.now())
        if how == "falla":
            raise httpx.ConnectError(f"{what} (simulated)")
        if how == "cuelga":
            await asyncio.sleep(10**9)

    def budget(self) -> RestRateLimiter:
        return RestRateLimiter(clock=lambda: self.now().timestamp(), sleep=asyncio.sleep)

    def task(self, limiter: RestRateLimiter) -> Comisiones:
        world = self

        class Kucoin(FakeKucoin):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                world.rooms.append(limiter.room())
                await world.thing("rest")
                if world.broken("rechazo", world.now()):
                    return httpx.Response(429, json={"code": "429000", "msg": "refused"})
                return httpx.Response(200, json=answer(request.url.path))

        async def page(_request: httpx.Request) -> httpx.Response:
            await world.thing("web")
            return httpx.Response(200, content=PAGE.encode())

        class Registro:
            def ultima(self) -> datetime | None:
                if world.broken("lee", world.now()):
                    raise OSError("no database (simulated)")
                times = [datetime.fromisoformat(k["received_at"]) for k in world.kept]
                return max(times, default=None)

            def guardar(self, given: str) -> bool:
                if world.broken("guarda", world.now()):
                    raise OSError("no database (simulated)")
                world.kept.append(json.loads(given))
                world.kept_at.append(world.now())
                return True

        rest = self.test_client(Kucoin(spot=[], futures=[]), limiter, clock=self)
        return Comisiones(
            rest,
            Registro(),
            self,
            CANDLES_WEIGHT,
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(page)),
        )

    def run(self, until: datetime, deaths: tuple[datetime, ...] = ()) -> None:
        """The task until ``until``, that dies and starts again at each one of ``deaths``."""

        async def go() -> None:
            limiter = self.budget()
            for end in (*sorted(deaths), until):
                running = asyncio.create_task(self.task(limiter).run(asyncio.Event()))
                await asyncio.sleep(max(0.0, (end - self.now()).total_seconds()))
                check(not running.done(), "the task ended by itself")
                running.cancel()
                await asyncio.wait({running})

        try:
            self.loop.run_until_complete(go())
        finally:
            self.loop.close()


def answer(path: str) -> dict[str, Any]:
    data: Any
    if path == "/api/v1/market/allTickers":
        ticker = {"symbol": "BTC-USDT", "takerFeeRate": "0.001", "takerCoefficient": "1"}
        data = {"time": 1, "ticker": [ticker]}
    elif path == "/api/v1/contracts/active":
        data = [{"symbol": "XBTUSDTM", "takerFeeRate": 0.0006}]
    else:
        pair = {"symbol": "BTC-USDT", "feeCategory": "classA", "takerFeeCoefficient": "1.00"}
        data = {"tradeType": "SPOT", "list": [pair]}
    return {"code": "200000", "data": data}


@pytest.fixture(autouse=True)
def _no_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def at_once(function: Callable[..., Any], *args: Any) -> Any:
        return function(*args)

    monkeypatch.setattr(module.asyncio, "to_thread", at_once)


def test_it_is_due_from_its_hour_until_it_is_taken() -> None:
    check(toca(DUE, None), "without any capture")
    check(not toca(DUE - SEC, DUE - DAY), "before its hour")
    check(toca(DUE, DUE - DAY), "at its hour")
    check(not toca(DUE + SEC, DUE), "already taken")
    check(toca(MIDNIGHT, DUE - DAY - SEC), "the one of yesterday, that nobody took")
    check(not toca(MIDNIGHT + DAY, DUE + SEC), "a new day before its hour")


def test_one_a_day_at_its_hour(test_client: Factory) -> None:
    world = World(test_client, start=DUE - DAY + timedelta(minutes=1))
    world.run(DUE + 2 * DAY + timedelta(hours=1))
    check(world.kept_at != [], "none at all")
    first, *rest = world.kept_at
    check(first - world.start <= MIRA, f"the one that is due waits: {first}")
    due = [DUE + k * DAY for k in range(3)]
    check(len(rest) == len(due), f"one a day, and it keeps {len(rest)}: {rest}")
    late = [at - then for at, then in zip(rest, due, strict=True)]
    check(all(timedelta(0) <= wait <= MIRA for wait in late), f"its hours: {rest}")
    check(len(world.asked) == 4 * len(world.kept), f"more questions than answers: {world.asked}")


def test_what_it_keeps_is_what_came(test_client: Factory) -> None:
    world = World(test_client, start=DUE)
    world.run(DUE + timedelta(minutes=1))
    check(len(world.kept) == 1, f"{len(world.kept)} captures")
    (kept,) = world.kept
    body: str = kept["body"]
    check(hashlib.sha256(body.encode()).hexdigest() == kept["body_sha256"], "its hash")
    files = {name: text.encode() for name, text in json.loads(body).items()}
    found = {(p["market"], p["symbol"]): p["identity"] for p in kept["pairs"]}
    check(found == identidades(files), f"other pairs: {found}")
    check(set(found) == {("SPOT", "BTC-USDT"), ("FUTURES", "XBTUSDTM")}, f"its pairs: {found}")
    check(files[VIP_TABLE] == PAGE.encode(), "the page, changed")
    index = json.loads(files[INDEX])["respuestas"]
    check({one["archivo"] for one in index} == set(files) - {INDEX}, f"its index: {index}")
    for one in index:
        at = datetime.fromisoformat(one.get("recibido", "1970-01-01T00:00:00+00:00"))
        check(DUE <= at <= DUE + timedelta(minutes=1), f"received at {at}: {one}")
        check(hashlib.sha256(files[one["archivo"]]).hexdigest() == one["sha256"], f"{one}")


def received(age: int, path: str, name: str) -> Recibida:
    return Recibida(name, "https://x", DUE - age * SEC, json.dumps(answer(path)).encode())


def three() -> list[Recibida]:
    return [
        received(3, "/api/v1/market/allTickers", "todos_los_tickers.json"),
        received(9, "/api/v1/contracts/active", "contratos_futures.json"),
        received(1, "/api/ua/v2/market/instrument", "instrumento_spot_todos.json"),
        Recibida(VIP_TABLE, "https://x", DUE, PAGE.encode()),
    ]


def test_its_age_is_that_of_its_oldest_answer() -> None:
    kept = json.loads(observacion(three()))
    at = datetime.fromisoformat(kept["received_at"])
    check(at == DUE - 9 * SEC, f"received at {at}")
    index = json.loads(json.loads(kept["body"])[INDEX])["respuestas"]
    check([r["archivo"] for r in index] == [r.archivo for r in three()], f"its index: {index}")
    times = [datetime.fromisoformat(r["recibido"]) for r in index]
    check(times == [r.at for r in three()], f"the times of its answers: {times}")


@pytest.mark.parametrize("empty", ["contratos_futures.json", "instrumento_spot_todos.json"])
def test_one_without_a_whole_market_is_none(empty: str) -> None:
    """The one before goes on: with this one, every pair of that market would lose its fee."""
    data: Any = {"list": []} if "spot" in empty else []
    content = json.dumps({"code": "200000", "data": data}).encode()
    given = [Recibida(empty, "u", DUE, content) if r.archivo == empty else r for r in three()]
    try:
        observacion(given)
    except CapturaNoValida:
        return
    check(False, f"a capture with an empty {empty}")


@pytest.mark.parametrize("what", ["rest", "web", "lee", "guarda", "rechazo"])
def test_what_fails_is_tried_again_in_half_an_hour(test_client: Factory, what: str) -> None:
    back = DUE + timedelta(minutes=70)
    world = World(
        test_client, start=DUE, broken=lambda thing, now: "falla" * (thing == what and now < back)
    )
    world.run(DUE + timedelta(hours=3))
    check(world.kept_at == [DUE + 3 * REINTENTO], f"kept at {world.kept_at}, back at {back}")
    tries = len({at for _, at in world.asked})
    check(tries <= 4, f"{tries} tries: {world.asked}")
    if what == "rechazo":
        check(len(world.asked) == 3 + 4, f"a refused question is asked again: {world.asked}")


@pytest.mark.parametrize("what", ["rest", "web"])
def test_what_never_ends_is_left(test_client: Factory, what: str) -> None:
    world = World(
        test_client,
        start=DUE,
        broken=lambda thing, now: "cuelga" * (thing == what and now < DUE + 5 * SEC),
    )
    world.run(DUE + timedelta(hours=3))
    check(world.kept_at == [DUE + LIMITE + REINTENTO], f"kept at {world.kept_at}")


def test_a_restart_does_not_repeat_it(test_client: Factory) -> None:
    world = World(test_client, start=DUE)
    world.run(DUE + timedelta(hours=5), tuple(DUE + k * timedelta(minutes=30) for k in (1, 2, 3)))
    check(len(world.kept) == 1, f"kept at {world.kept_at}")


def test_the_candles_keep_their_part_of_the_budget(test_client: Factory) -> None:
    """With everything spent but that part, it waits until there is more."""
    world = World(test_client, start=DUE)

    async def go() -> None:
        limiter = world.budget()
        spent = int(limiter.capacity - CANDLES_WEIGHT)
        limiter._spent.append((world.now().timestamp(), spent))
        running = asyncio.create_task(world.task(limiter).run(asyncio.Event()))
        await asyncio.sleep(120)
        running.cancel()

    world.loop.run_until_complete(go())
    world.loop.close()
    check(bool(world.kept), "it never came")
    early = [at for _, at in world.asked if at < DUE + 30 * SEC]
    check(not early, f"asked at {early}, with the budget used")
    check(min(world.rooms) >= CANDLES_WEIGHT, f"what it left: {world.rooms}")


FAULTS = st.lists(
    st.tuples(
        st.sampled_from(["rest", "web", "lee", "guarda", "rechazo"]),
        st.integers(-60, 48 * 60),  # minutes from the first hour
        st.integers(1, 6 * 60),
        st.sampled_from(["falla", "cuelga"]),
    ),
    max_size=6,
)


@given(faults=FAULTS, deaths=st.lists(st.integers(-50, 48 * 60), max_size=4))
@settings(max_examples=50, deadline=None)
def test_whatever_fails_each_day_has_its_capture(
    faults: list[tuple[str, int, int, str]], deaths: list[int]
) -> None:
    """Three days with faults and restarts at any time. Whatever they are, there is one capture
    of each day, as soon as everything answers for long enough, and never two."""
    from tests import conftest

    minute = timedelta(minutes=1)
    spans = [(w, DUE + a * minute, DUE + (a + n) * minute, how) for w, a, n, how in faults]

    def broken(what: str, now: datetime) -> str:
        hows = [how for w, a, b, how in spans if w == what and a <= now < b]
        return max(hows, default="")

    world = World(conftest.test_client.__wrapped__(), broken=broken)  # type: ignore[attr-defined]
    ends = tuple(DUE + d * minute for d in deaths)
    until = DUE + 3 * DAY
    world.run(until, ends)
    # what can hold it back: a fault, and after it the wait of the last try that met it
    settle = LIMITE + REINTENTO + 2 * MIRA
    for k in range(3):
        due = DUE + k * DAY
        taken = [at for at in world.kept_at if due <= at < due + DAY]
        good = max([due, *(b for _, _, b, _ in spans if b < due + DAY)]) + settle
        faulty = any(a < due + DAY and b > due for _, a, b, _ in spans)
        limit = good if faulty else due + MIRA + SEC
        check(len(taken) <= 1, f"day {k}: taken twice, at {taken}")
        if limit < due + DAY:
            check(bool(taken) and taken[0] <= limit, f"day {k}: {taken}, and not by {limit}")
    check(min(world.rooms, default=CANDLES_WEIGHT) >= CANDLES_WEIGHT, "the part of the candles")


def replies(*targets: str, status: int = 200) -> httpx.AsyncClient:
    left = list(targets)

    def answer_page(_request: httpx.Request) -> httpx.Response:
        if left:
            return httpx.Response(302, headers={"location": left.pop(0)})
        return httpx.Response(status, content=b"table")

    return httpx.AsyncClient(transport=httpx.MockTransport(answer_page))


@pytest.mark.parametrize(
    ("targets", "good"),
    [
        ((), True),
        (("?lang=en_US",), True),
        (("/en/a", "/en/b", "/en/c"), True),
        (("/en/a", "/en/b", "/en/c", "/en/d"), False),
        (("https://www.kucoin.example/a",), False),
        (("http://www.kucoin.com/a",), False),
        (("/en/a", "//other.example/a"), False),
    ],
)
def test_the_page_never_leaves_its_host(targets: tuple[str, ...], good: bool) -> None:
    async def go() -> tuple[str, bytes]:
        async with replies(*targets) as web:
            return await tabla_vip(web)

    try:
        url, content = asyncio.run(go())
    except RuntimeError:
        check(not good, f"not followed: {targets}")
        return
    check(good, f"followed: {targets}")
    host = httpx.URL(FEE_PAGE).host
    check(content == b"table" and httpx.URL(url).host == host, f"from {url}")


@pytest.mark.parametrize("status", [403, 404, 500, 503])
def test_a_page_of_an_error_is_no_table(status: int) -> None:
    async def go() -> None:
        async with replies("/en/a", status=status) as web:
            await tabla_vip(web)

    try:
        asyncio.run(go())
    except httpx.HTTPStatusError:
        return
    check(False, f"the page of a {status}, taken for the table")


@pytest.mark.parametrize("ends", [False, True])
def test_the_recorder_goes_on_whatever_happens_to_it(
    test_client: Factory, monkeypatch: pytest.MonkeyPatch, ends: bool
) -> None:
    """Even if the task itself ends: the recorder is not its supervisor, svc-watchdog is."""
    ran: list[str] = []

    async def run(_self: Comisiones, stop: asyncio.Event) -> None:
        ran.append("start")
        if ends:
            raise RuntimeError("its own error (simulated)")
        try:
            await asyncio.sleep(3600)
        finally:
            ran.append("cancelled")

    monkeypatch.setattr(Comisiones, "run", run)
    monkeypatch.setattr(Recorder, "_open_streams", lambda *_: [])
    fake = FakeKucoin(spot=["BTC-USDT"], futures=["XBTUSDTM"])
    rest = test_client(fake, RestRateLimiter(pool_weight=10**6))

    class Registro:
        def ultima(self) -> datetime | None:
            return None

        def guardar(self, _given: str) -> bool:
            return True

    recorder = Recorder(MemorySink(), rest=rest, comisiones=Registro())
    steps: list[datetime] = []

    async def step(now: datetime) -> None:
        steps.append(now)

    monkeypatch.setattr(recorder, "step", step)

    async def go() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(2.5, stop.set)
        await asyncio.wait_for(recorder.run(stop), timeout=20)
        await asyncio.sleep(0)
        ran.append("over")  # before the loop ends what is left

    asyncio.run(go())
    check(len(steps) >= 2, f"the recorder did not go on: {steps}")
    expected = ["start", "over"] if ends else ["start", "cancelled", "over"]
    check(ran == expected, f"the task: {ran}")
