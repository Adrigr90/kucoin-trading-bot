"""The whole recorder (service and core) through simulated time, with a fake KuCoin REST.

From 23:57:30 to 00:02:30 UTC: start-up, a recorded minute with its REST candles and own
mark and index candles, funding, tomorrow's universe at 23:59, a disconnection whose index
minute is rebuilt from Classic, the switch of day and the close of the day.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from structlog.testing import capture_logs

from kbot.ingest.core import MAX_CANDLE_ATTEMPTS
from kbot.ingest.service import EVALUATION_TIME, INDEX_ATTEMPTS, INDEX_DELAY, Recorder
from kbot.ingest.sinks import MemorySink
from kbot.kucoin.ratelimit import RestRateLimiter
from kbot.kucoin.rest import KucoinRestClient
from kbot.market.depth import SlotState
from kbot.market.gaps import GapCause
from kbot.market.last_candles import CandleState
from kbot.market.mark_candles import Evidence, FlowState
from tests.unit.ingest.fake_kucoin import FakeKucoin
from tests.unit.ingest.messages import beat, book, kline, mark, rest_row, seconds, trade
from tests.unit.sim.reglas import rechaza

DAY = datetime(2026, 11, 7, tzinfo=UTC)
MIDNIGHT = DAY + timedelta(days=1)
START = MIDNIGHT - timedelta(minutes=2, seconds=30)

Factory = Callable[..., KucoinRestClient]


def candles(market: str, symbol: str, start: int, end: int) -> list[list[object]]:
    """A REST candle for every minute in the range (newest first, as KuCoin answers)."""
    first = start - start % 60 + 60
    return [
        rest_row(datetime.fromtimestamp(s, UTC))
        for s in range(end - end % 60, first - 1, -60)
        if s < seconds(MIDNIGHT)
    ]


def feed(recorder: Recorder, minute: datetime) -> None:
    core = recorder.core
    assert core is not None
    for second in range(0, 60, 10):
        moment = minute + timedelta(seconds=second + 1)
        sequence = int(moment.timestamp())
        core.on_message("SPOT", book("SPOT", "BTC-USDT", sequence, moment), moment)
        core.on_message("SPOT", book("SPOT", "BTC-USDT", sequence, moment, "50"), moment)
        core.on_message("FUTURES", book("FUTURES", "XBTUSDTM", sequence, moment), moment)
        core.on_message("FUTURES", book("FUTURES", "XBTUSDTM", sequence, moment, "50"), moment)
    at = minute + timedelta(seconds=30)
    for market, symbol in (("SPOT", "BTC-USDT"), ("FUTURES", "XBTUSDTM")):
        core.on_message(market, trade(market, symbol, at), at)
        core.on_message(market, kline(market, symbol, minute, at), at)
    for second in range(60):
        moment = minute + timedelta(seconds=second)
        core.on_message("FUTURES", mark("XBTUSDTM", moment), moment)


def run(coroutine: object) -> None:
    asyncio.run(coroutine)  # type: ignore[arg-type]


@pytest.fixture
def setup(test_client: Factory) -> tuple[Recorder, MemorySink, FakeKucoin]:
    fake = FakeKucoin(spot=["BTC-USDT"], futures=["XBTUSDTM"], candles=candles)
    sink = MemorySink()
    budget = RestRateLimiter(pool_weight=10**6)  # tests never wait for the real budget
    return Recorder(sink, rest=test_client(fake, budget)), sink, fake


def test_five_simulated_minutes_around_midnight(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, fake = setup

    async def scenario() -> None:
        await recorder.startup(START)
        core = recorder.core
        assert core is not None
        assert [(s.market, s.symbol, s.l50, s.index_symbol) for s in core.specs] == [
            ("SPOT", "BTC-USDT", True, None),
            ("FUTURES", "XBTUSDTM", True, ".KXBTUSDT"),
        ]
        assert {e.evaluated_at for e in sink.universe} == {START}
        assert [r.symbol for r in sink.instruments] == ["BTC-USDT", "XBTUSDTM"]
        assert [t.level for t in sink.risk_tiers["XBTUSDTM"]] == [1, 2]

        for market in ("SPOT", "FUTURES"):
            core.on_state(market, "connected", START + timedelta(seconds=1), "wss://...")
        minute = MIDNIGHT - timedelta(minutes=2)  # 23:58
        feed(recorder, minute)
        await beat(recorder, minute)
        assert {(f.kind, f.symbol) for f in sink.funding} == {
            ("previsto", "XBTUSDTM"),
            ("liquidado", "XBTUSDTM"),
        }

        # 23:59:00: tomorrow's universe is evaluated, effective at midnight.
        await beat(recorder, MIDNIGHT - timedelta(minutes=1))
        assert {e.evaluated_at for e in sink.universe} == {START, MIDNIGHT}

        # 23:59:16: minute 23:58 closed, its REST candles decided, its own candles built.
        feed(recorder, MIDNIGHT - timedelta(minutes=1))
        core.on_state(
            "FUTURES",
            "disconnected",
            MIDNIGHT - timedelta(seconds=40),
            "ConnectionClosedError: no close frame received or sent",
        )
        core.on_state("FUTURES", "connected", MIDNIGHT - timedelta(seconds=35), "wss://...")
        await beat(recorder, MIDNIGHT - timedelta(seconds=44))
        decided = {(d.symbol, d.minute): d.state for d in sink.last_candles}
        assert decided[("BTC-USDT", minute)] is CandleState.CERRADA_CRUZADA
        assert decided[("XBTUSDTM", minute)] is CandleState.CERRADA_CRUZADA
        before = minute - timedelta(minutes=1)  # 23:57, started half-way: S2, REST alone
        assert decided[("BTC-USDT", before)] is CandleState.CERRADA_REST
        own = [(c.series, c.open_time, c.evidence) for t in sink.ticks for c in t.own_candles]
        assert own == [("mark", minute, Evidence.FLOW), ("index", minute, Evidence.FLOW)]

        # Midnight: the day switches; 00:00:16 the last minute is decided and the day closed.
        await beat(recorder, MIDNIGHT)
        assert recorder.restart_streams is False, "same universe: no new subscriptions"
        await beat(recorder, MIDNIGHT + timedelta(seconds=16))
        last = MIDNIGHT - timedelta(minutes=1)
        decided = {(d.symbol, d.minute): d.state for d in sink.last_candles}
        assert decided[("BTC-USDT", last)] is CandleState.CERRADA_CRUZADA
        assert decided[("XBTUSDTM", last)] is CandleState.CERRADA_REST, "S2: the outage"
        assert sorted(sink.closed_days) == [
            ("FUTURES", "XBTUSDTM", DAY),
            ("SPOT", "BTC-USDT", DAY),
        ]

        # 00:02:01: the index minute of the outage is rebuilt from Classic (23:57, the
        # half-recorded first minute, was rebuilt at midnight).
        await beat(recorder, MIDNIGHT + timedelta(minutes=2, seconds=1))
        assert [(c.series, c.open_time, c.evidence, c.samples) for c in sink.index_candles] == [
            ("index", before, Evidence.CLASSIC, 60),
            ("index", last, Evidence.CLASSIC, 60),
        ]
        assert sink.index_candles[0].open == Decimal(75000)

    run(scenario())

    gaps = [(g.channel, g.cause) for t in sink.ticks for g in t.gaps]
    assert ("trade", GapCause.DESCONEXION) in gaps
    states = [s.state for t in sink.ticks for s in t.slots if s.symbol == "BTC-USDT"]
    assert SlotState.VALIDA in states
    assert all(path.startswith("/api/") for path in fake.requests)


def test_a_new_universe_renews_the_subscriptions(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, fake = setup

    async def scenario() -> None:
        await recorder.startup(START)
        fake.spot = ["BTC-USDT", "ETH-USDT"]  # ETH appears in tomorrow's listings
        await beat(recorder, MIDNIGHT - timedelta(minutes=1))
        await beat(recorder, MIDNIGHT)
        assert recorder.restart_streams is True
        core = recorder.core
        assert core is not None
        assert [s.symbol for s in core.specs] == ["BTC-USDT", "XBTUSDTM", "ETH-USDT"]

    run(scenario())
    tomorrow = [e.symbol for e in sink.universe if e.evaluated_at == MIDNIGHT]
    assert sorted(tomorrow) == ["BTC-USDT", "ETH-USDT", "XBTUSDTM"]


def test_start_up_fails_without_listings(test_client: Factory) -> None:
    fake = FakeKucoin(spot=[], futures=[], candles=candles)
    recorder = Recorder(MemorySink(), rest=test_client(fake, RestRateLimiter(pool_weight=10**6)))
    with pytest.raises(RuntimeError, match="listings"):
        run(recorder.startup(START))


def test_a_stored_universe_of_the_day_is_reused(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, fake = setup
    run(recorder.startup(START))
    stored = list(sink.universe)
    restarted = Recorder(sink, rest=recorder._rest)
    fake.spot = ["BTC-USDT", "ETH-USDT"]  # the listings changed, but not the day
    run(restarted.startup(START + timedelta(minutes=1)))
    assert sink.universe == stored, "no second evaluation within the same day"
    assert restarted.core is not None
    assert [s.symbol for s in restarted.core.specs] == ["BTC-USDT", "XBTUSDTM"]


def connect_both(recorder: Recorder, moment: datetime) -> None:
    core = recorder.core
    assert core is not None
    for market in ("SPOT", "FUTURES"):
        core.on_state(market, "connected", moment, "wss://...")


def drop_futures(recorder: Recorder, minute: datetime) -> None:
    """A short Futures outage inside ``minute``: its mark-price minute is S2."""
    core = recorder.core
    assert core is not None
    core.on_state(
        "FUTURES",
        "disconnected",
        minute + timedelta(seconds=40),
        "ConnectionClosedError: no close frame received or sent",
    )
    core.on_state("FUTURES", "connected", minute + timedelta(seconds=45), "wss://...")


def test_pending_rest_candles_survive_a_restart(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Audit E2-01: the process stops after minute 23:58 is closed and written, before its
    REST candle is asked for. The next start-up asks for it again and decides it from the
    stored WebSocket candle; a second restart finds nothing left to decide."""
    recorder, sink, _fake = setup
    minute = MIDNIGHT - timedelta(minutes=2)

    async def first_run() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        feed(recorder, minute)
        await beat(recorder, minute + timedelta(seconds=62))  # its REST candle is due at :15

    run(first_run())
    assert {(d.minute, d.state) for d in sink.last_candles} == {
        (minute - timedelta(minutes=1), CandleState.CERRADA_REST)
    }, "only 23:57, which was due"
    stored = {(w.symbol, w.candle.open_time) for t in sink.ticks for w in t.ws_candles}
    assert stored == {("BTC-USDT", minute), ("XBTUSDTM", minute)}

    restarted = Recorder(sink, rest=recorder._rest)

    async def second_run() -> None:
        await restarted.startup(minute + timedelta(seconds=70))
        core = restarted.core
        assert core is not None
        assert core.awaiting_minutes("SPOT", "BTC-USDT") == [minute]
        assert core.awaiting_minutes("FUTURES", "XBTUSDTM") == [minute]
        await beat(restarted, minute + timedelta(seconds=75))

    run(second_run())
    decided = {(d.symbol, d.minute): d for d in sink.last_candles}
    for symbol in ("BTC-USDT", "XBTUSDTM"):
        decision = decided[(symbol, minute)]
        assert decision.state is CandleState.CERRADA_CRUZADA, "never discrepant for lack of it"
        assert decision.ws is not None and decision.ws.volume == Decimal(2)

    again = Recorder(sink, rest=recorder._rest)
    run(again.startup(minute + timedelta(seconds=80)))
    assert again.core is not None
    assert again.core.awaiting_until(MIDNIGHT + timedelta(days=1)) == 0, "nothing twice"


def test_two_different_rest_candles_are_logged_and_none_is_written(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """The REST answer brings two different candles for 23:58 of BTC-USDT, as KuCoin did for
    DOT-USDT on 18 November 2026: the conflict is logged, no candle is written for that
    minute and it stays pending, while XBTUSDTM is decided. Once KuCoin gives one candle
    again, the minute is decided with it, contrasted with its WebSocket candle."""
    recorder, sink, fake = setup
    minute = MIDNIGHT - timedelta(minutes=2)
    partial = [seconds(minute), "100", "100", "100", "100", "0.1", "10"]

    def conflicting(market: str, symbol: str, start: int, end: int) -> list[list[object]]:
        rows = candles(market, symbol, start, end)
        twice = symbol == "BTC-USDT" and start <= seconds(minute) <= end
        return [*rows, partial] if twice else rows

    fake.candles = conflicting

    async def first() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        feed(recorder, minute)
        await beat(recorder, minute + timedelta(seconds=76))

    with capture_logs() as logs:
        run(first())
    conflicts = [(e["symbol"], e["minute"]) for e in logs if e["event"] == "rest_candle_conflict"]
    assert conflicts == [("BTC-USDT", minute.isoformat())]
    decided = {(d.symbol, d.minute) for d in sink.last_candles}
    assert ("XBTUSDTM", minute) in decided and ("BTC-USDT", minute) not in decided
    assert recorder.core is not None
    assert recorder.core.awaiting_minutes("SPOT", "BTC-USDT") == [minute]

    fake.candles = candles  # KuCoin gives one candle again
    run(beat(recorder, minute + timedelta(seconds=140)))
    (decision,) = [d for d in sink.last_candles if (d.symbol, d.minute) == ("BTC-USDT", minute)]
    assert decision.state is CandleState.CERRADA_CRUZADA


def test_pending_index_rebuilds_survive_a_restart(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Audit E2-02: index minutes waiting for Classic when the process stops (23:57 not
    recorded, 23:58 with an outage) are rebuilt after the restart, and not again later."""
    recorder, sink, _fake = setup
    minute = MIDNIGHT - timedelta(minutes=2)

    async def first_run() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        feed(recorder, minute)
        drop_futures(recorder, minute)
        await beat(recorder, minute + timedelta(seconds=62))  # Classic is asked 3 min later

    run(first_run())
    assert sink.index_candles == []
    restarted = Recorder(sink, rest=recorder._rest)

    async def second_run() -> None:
        await restarted.startup(minute + timedelta(seconds=70))
        await beat(restarted, minute + timedelta(minutes=3, seconds=1))

    run(second_run())
    assert [(c.open_time, c.evidence, c.samples) for c in sink.index_candles] == [
        (minute - timedelta(minutes=1), Evidence.CLASSIC, 60),
        (minute, Evidence.CLASSIC, 60),
    ]
    again = Recorder(sink, rest=recorder._rest)
    run(again.startup(minute + timedelta(minutes=3, seconds=5)))
    assert all(m > minute for _, m in again._index), "rebuilt minutes are not asked again"


@pytest.mark.parametrize(
    ("value", "recorded"),
    [
        (0, True),  # Classic answers, never with a complete minute: given up, recorded
        ("unreadable", False),  # Classic never gives a usable answer: still pending
    ],
)
def test_an_index_minute_that_cannot_be_rebuilt(
    setup: tuple[Recorder, MemorySink, FakeKucoin], value: object, recorded: bool
) -> None:
    """Audit E2-02: rebuilt, pending and given up are told apart. A minute that Classic
    cannot complete is given up once and the database says so; one that Classic never
    answered for stays pending for the next start-up."""
    recorder, sink, fake = setup
    fake.index_value = lambda ms: value
    minute = MIDNIGHT - timedelta(minutes=2)

    async def scenario() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        feed(recorder, minute)
        drop_futures(recorder, minute)
        moment = minute + timedelta(seconds=62)
        await beat(recorder, moment)
        for _ in range(INDEX_ATTEMPTS):
            moment += INDEX_DELAY
            await beat(recorder, moment)

    run(scenario())
    assert sink.index_candles == []
    given_up = [(m.minute, m.flow_state, n) for m, n in sink.exhausted_index if m.minute <= minute]
    expected = [
        (minute - timedelta(minutes=1), FlowState.S3, INDEX_ATTEMPTS),
        (minute, FlowState.S2, INDEX_ATTEMPTS),
    ]
    assert given_up == (expected if recorded else [])
    restarted = Recorder(sink, rest=recorder._rest)
    run(restarted.startup(minute + timedelta(minutes=10)))
    resumed = sorted(m for _, m in restarted._index if m <= minute)
    assert resumed == ([] if recorded else [minute - timedelta(minutes=1), minute])


def test_a_stall_across_midnight_evaluates_the_day_that_started(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Audit E2-04: the recorder is suspended from 23:58 to 00:10 and misses the 23:59
    evaluation. The universe of the day that started is evaluated at 00:10, stored with
    that time and applied at once; the next evaluation is at 23:59, for the next day."""
    recorder, sink, fake = setup
    late = MIDNIGHT + timedelta(minutes=10)

    async def scenario() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        recorder._last_beat = MIDNIGHT - timedelta(minutes=2)  # as run() does
        await beat(recorder, MIDNIGHT - timedelta(minutes=2))  # the last beat before the stall
        fake.spot = ["BTC-USDT", "ETH-USDT"]  # ETH enters the listings of the new day
        await beat(recorder, late)
        core = recorder.core
        assert core is not None
        assert {e.evaluated_at for e in sink.universe} == {START, late}
        assert recorder.restart_streams is True
        assert [s.symbol for s in core.specs] == ["BTC-USDT", "XBTUSDTM", "ETH-USDT"]
        assert recorder._next_evaluation == MIDNIGHT + EVALUATION_TIME
        assert recorder._tomorrow is None
        recorder._last_beat = None
        await beat(recorder, late + timedelta(seconds=30))

    run(scenario())
    eth = [s.slot_start for t in sink.ticks for s in t.slots if s.symbol == "ETH-USDT"]
    assert eth and min(eth) == late, "ETH is recorded from the late evaluation on"
    stalled = {g.channel for t in sink.ticks for g in t.gaps if g.symbol == "BTC-USDT"}
    assert "trade" in stalled
    assert sorted(sink.closed_days) == [
        ("FUTURES", "XBTUSDTM", DAY),
        ("SPOT", "BTC-USDT", DAY),
    ], "the day before is closed with the universe it had"


def test_a_stop_across_midnight_evaluates_the_new_day_at_start_up(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Audit E2-04: stopped at 23:58 and started again at 00:10, the recorder evaluates the
    universe of the new day with the time of the evaluation; the next one is at 23:59."""
    recorder, sink, fake = setup
    run(recorder.startup(START))
    fake.spot = ["BTC-USDT", "ETH-USDT"]
    late = MIDNIGHT + timedelta(minutes=10)
    restarted = Recorder(sink, rest=recorder._rest)
    run(restarted.startup(late))
    assert {e.evaluated_at for e in sink.universe} == {START, late}
    assert restarted.core is not None
    assert [s.symbol for s in restarted.core.specs] == ["BTC-USDT", "ETH-USDT", "XBTUSDTM"]
    assert restarted._next_evaluation == MIDNIGHT + EVALUATION_TIME


def test_a_restart_before_midnight_reuses_tomorrows_evaluation(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Tomorrow's universe is evaluated once: a restart between 23:59 and midnight reuses
    the stored evaluation instead of making a second one for the same midnight."""
    recorder, sink, fake = setup
    run(recorder.startup(START))
    run(beat(recorder, MIDNIGHT - timedelta(minutes=1)))
    stored = [e for e in sink.universe if e.evaluated_at == MIDNIGHT]
    assert stored
    fake.spot = ["BTC-USDT", "ETH-USDT"]  # the listings change before the restart
    restarted = Recorder(sink, rest=recorder._rest)

    async def scenario() -> None:
        await restarted.startup(MIDNIGHT - timedelta(seconds=30))
        await beat(restarted, MIDNIGHT - timedelta(seconds=29))
        await beat(restarted, MIDNIGHT)

    run(scenario())
    assert [e for e in sink.universe if e.evaluated_at == MIDNIGHT] == stored
    assert restarted.core is not None
    assert [s.symbol for s in restarted.core.specs] == ["BTC-USDT", "XBTUSDTM"]
    assert restarted.restart_streams is False


def test_a_candle_that_can_still_be_recovered_keeps_its_day_open(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Review of E2, second round: KuCoin's REST does not answer for XBTUSDTM (network
    errors) six times in a row. Its day stays open while its candles can be recovered;
    after a restart within 48 h REST answers, the candles are decided from the stored
    evidence and only then is the day closed. BTC-USDT closes on time; nothing twice."""
    recorder, sink, fake = setup
    fake.unreachable = {"XBTUSDTM"}
    minute = MIDNIGHT - timedelta(minutes=2)  # 23:58
    # 23:58 is first asked at 00:00:02, then again 1, 2, 4, 8 and 15 minutes later.
    steps = [minute + timedelta(seconds=62), MIDNIGHT + timedelta(seconds=2)]
    steps += [MIDNIGHT + timedelta(seconds=16)]
    steps += [MIDNIGHT + timedelta(minutes=m, seconds=2) for m in (1, 3, 7, 15, 30)]

    async def first_run() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        feed(recorder, minute)
        feed(recorder, minute + timedelta(minutes=1))
        for moment in steps:
            await beat(recorder, moment)

    run(first_run())
    assert sink.closed_days == [("SPOT", "BTC-USDT", DAY)], "XBTUSDTM can still be recovered"
    core = recorder.core
    assert core is not None
    waiting = [m for m in core.awaiting_minutes("FUTURES", "XBTUSDTM") if m < MIDNIGHT]
    assert waiting == [minute - timedelta(minutes=1), minute, minute + timedelta(minutes=1)]

    fake.unreachable = set()  # the network is back
    restarted = Recorder(sink, rest=recorder._rest)

    async def second_run() -> None:
        await restarted.startup(MIDNIGHT + timedelta(hours=9))
        await beat(restarted, MIDNIGHT + timedelta(hours=9, seconds=1))

    run(second_run())
    decided = {d.minute: d.state for d in sink.last_candles if d.symbol == "XBTUSDTM"}
    assert decided == {
        minute - timedelta(minutes=1): CandleState.CERRADA_REST,  # started half-way: S2
        minute: CandleState.CERRADA_CRUZADA,  # with the WebSocket candle kept from 23:58
        minute + timedelta(minutes=1): CandleState.CERRADA_CRUZADA,
    }
    assert sorted(sink.closed_days) == [("FUTURES", "XBTUSDTM", DAY), ("SPOT", "BTC-USDT", DAY)]

    again = Recorder(sink, rest=recorder._rest)
    run(again.startup(MIDNIGHT + timedelta(hours=9, minutes=5)))
    run(beat(again, MIDNIGHT + timedelta(hours=9, minutes=5, seconds=1)))
    assert again.core is not None
    assert [m for m in again.core.awaiting_minutes("FUTURES", "XBTUSDTM") if m < MIDNIGHT] == []
    assert len(sink.closed_days) == 2, "no day is closed twice"


def test_a_day_left_open_is_closed_after_a_restart_beyond_48_hours(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Review of E2, third round (I-E2-06): XBTUSDTM's day stays open because KuCoin never
    answers for its candles, and the process starts again three days later. Its minutes can
    no longer be recovered, but the day is found in the database and closed as it is;
    another start changes nothing."""
    recorder, sink, fake = setup
    fake.unreachable = {"XBTUSDTM"}
    minute = MIDNIGHT - timedelta(minutes=2)

    async def first_run() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        feed(recorder, minute)
        for moment in (minute + timedelta(seconds=62), MIDNIGHT + timedelta(seconds=16)):
            await beat(recorder, moment)

    run(first_run())
    assert sink.closed_days == [("SPOT", "BTC-USDT", DAY)]
    later = MIDNIGHT + timedelta(days=3, hours=1)
    restarted = Recorder(sink, rest=recorder._rest)

    async def second_run() -> None:
        await restarted.startup(later)
        await beat(restarted, later + timedelta(seconds=1))

    run(second_run())
    assert restarted.core is not None
    waiting = restarted.core.awaiting_minutes("FUTURES", "XBTUSDTM")
    assert [m for m in waiting if m < MIDNIGHT] == [], "older than 48 h: not asked again"
    of_the_day = sorted(d for d in sink.closed_days if d[2] == DAY)
    assert of_the_day == [("FUTURES", "XBTUSDTM", DAY), ("SPOT", "BTC-USDT", DAY)]
    closed = len(sink.closed_days)
    again = Recorder(sink, rest=recorder._rest)
    run(again.startup(later + timedelta(minutes=5)))
    run(beat(again, later + timedelta(minutes=5, seconds=1)))
    assert len(sink.closed_days) == closed, "nothing is closed twice"


def test_the_day_waits_for_the_proof_of_life_of_its_last_minute(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Review of E2, fourth round (R4-E2-01), the reviewer's sequence on a quiet connection:
    the trade and the candle of 23:59 arrive, a pong at 00:00:00 and the next one at
    00:00:18, with no pong in between. At 00:00:15 the minute still waits for its proof of
    life, so the day is not closed; at 00:00:18 the minute closes as S1, its candle is
    decided and only then is the day closed. A restart changes nothing."""
    recorder, sink, _fake = setup
    minute = MIDNIGHT - timedelta(minutes=1)

    def trade_flows() -> dict[str, FlowState]:
        return {
            f.symbol: f.flow_state
            for t in sink.ticks
            for f in t.flows
            if f.channel == "trade" and f.minute == minute
        }

    async def scenario() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        await beat(recorder, minute)  # 23:59:00: tomorrow's universe
        feed(recorder, minute)
        await beat(recorder, MIDNIGHT)  # the pong at 00:00:00
        await recorder.step(MIDNIGHT + timedelta(seconds=15))  # no pong since then
        assert trade_flows() == {} and sink.closed_days == [], "23:59 is not closed yet"
        await beat(recorder, MIDNIGHT + timedelta(seconds=18))  # the next pong

    run(scenario())
    assert trade_flows() == {"BTC-USDT": FlowState.S1, "XBTUSDTM": FlowState.S1}
    decided = {(d.symbol, d.minute): d.state for d in sink.last_candles}
    assert decided[("BTC-USDT", minute)] is CandleState.CERRADA_CRUZADA
    assert decided[("XBTUSDTM", minute)] is CandleState.CERRADA_CRUZADA
    assert sorted(sink.closed_days) == [("FUTURES", "XBTUSDTM", DAY), ("SPOT", "BTC-USDT", DAY)]
    restarted = Recorder(sink, rest=recorder._rest)
    run(restarted.startup(MIDNIGHT + timedelta(minutes=1)))
    run(beat(restarted, MIDNIGHT + timedelta(minutes=1, seconds=1)))
    assert len(sink.closed_days) == 2, "nothing is closed twice"


def late_scenario(
    test_client: Factory, channel: str, rest: str, *, restart: bool
) -> tuple[Recorder, MemorySink]:
    """23:59 closes as S1 with neither a trade nor a candle at 00:00:02; a trade or a candle
    of 23:59 arrives at 00:00:07, on the same connection or on the one opened after a
    restart at 00:00:05; its REST candle is asked for at 00:00:16, and KuCoin answers with
    none (``empty``) or with a flat one of volume 0 (``zero``)."""
    minute = MIDNIGHT - timedelta(minutes=1)

    def answer(market: str, symbol: str, start: int, end: int) -> list[list[object]]:
        if rest == "empty" or market != "SPOT":
            return []
        flat = ["100", "100", "100", "100", "0", "0"]
        return [[s, *flat] for s in range(end - end % 60, start - start % 60, -60)]

    fake = FakeKucoin(spot=["BTC-USDT"], futures=["XBTUSDTM"], candles=answer)
    sink = MemorySink()
    rest_client = test_client(fake, RestRateLimiter(pool_weight=10**6))
    recorder = Recorder(sink, rest=rest_client)
    late_at = MIDNIGHT + timedelta(seconds=7)
    message = (
        trade("SPOT", "BTC-USDT", minute + timedelta(seconds=59.5))
        if channel == "trade"
        else kline("SPOT", "BTC-USDT", minute, late_at)
    )

    async def scenario() -> None:
        nonlocal recorder
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        await beat(recorder, minute)
        await beat(recorder, MIDNIGHT + timedelta(seconds=2))  # 23:59 closed, nothing seen
        if restart:
            recorder = Recorder(sink, rest=rest_client)
            await recorder.startup(MIDNIGHT + timedelta(seconds=5))
            connect_both(recorder, MIDNIGHT + timedelta(seconds=6))
        assert recorder.core is not None
        recorder.core.on_message("SPOT", message, late_at)
        await beat(recorder, MIDNIGHT + timedelta(seconds=16))

    run(scenario())
    return recorder, sink


@pytest.mark.parametrize("channel", ["trade", "kline"])
@pytest.mark.parametrize("rest", ["empty", "zero"])
def test_late_evidence_after_a_restart_counts_as_without_one(
    test_client: Factory, channel: str, rest: str
) -> None:
    """Review of E2, fifth round (R5-E2-01): what a late trade or candle changes is judged
    from what the database holds, so a restart in between changes nothing. Without a REST
    candle 23:59 keeps waiting for one instead of being a probable absence of trades; a
    zero-volume REST candle is a discrepancy."""
    minute = MIDNIGHT - timedelta(minutes=1)
    outcomes = []
    for restart in (False, True):
        recorder, sink = late_scenario(test_client, channel, rest, restart=restart)
        assert recorder.core is not None
        waiting = minute in recorder.core.awaiting_minutes("SPOT", "BTC-USDT")
        decided = [(d.state, d.differences) for d in sink.last_candles if d.minute == minute]
        kept = (len(sink.late_trades), len(sink.late_ws_candles))
        outcomes.append((waiting, decided, kept))
    assert outcomes[0] == outcomes[1], "the same with and without the restart"
    waiting, decided, kept = outcomes[0]
    assert kept == ((1, 0) if channel == "trade" else (0, 1))
    if rest == "empty":
        assert waiting and decided == [], "pending: KuCoin may still give its candle"
    else:
        assert not waiting
        assert [state for state, _ in decided] == [CandleState.DISCREPANTE]


def test_a_minute_settled_without_its_candle_is_final_once_its_day_is_closed(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """KuCoin answers five times without the candle of 23:59, which the WebSocket saw: the
    minute is decided without a candle, the day is closed, and a later restart does not
    ask for it again. What is closed never changes."""
    recorder, sink, fake = setup
    minute = MIDNIGHT - timedelta(minutes=1)

    def without_it(market: str, symbol: str, start: int, end: int) -> list[list[object]]:
        return [row for row in candles(market, symbol, start, end) if row[0] != seconds(minute)]

    fake.candles = without_it

    async def scenario() -> None:
        await recorder.startup(START)
        connect_both(recorder, START + timedelta(seconds=1))
        feed(recorder, minute)
        for answers in range(MAX_CANDLE_ATTEMPTS + 2):  # 23:59 is first asked at 00:01:02
            await beat(recorder, MIDNIGHT + timedelta(minutes=answers, seconds=2))
            assert (len(sink.closed_days) == 2) is (answers >= MAX_CANDLE_ATTEMPTS)

    run(scenario())
    assert sorted(sink.closed_days) == [("FUTURES", "XBTUSDTM", DAY), ("SPOT", "BTC-USDT", DAY)]
    assert not any(d.minute == minute and d.has_candle for d in sink.last_candles)
    restarted = Recorder(sink, rest=recorder._rest)
    run(restarted.startup(MIDNIGHT + timedelta(hours=1)))
    assert restarted.core is not None
    for market, symbol in (("SPOT", "BTC-USDT"), ("FUTURES", "XBTUSDTM")):
        assert minute not in restarted.core.awaiting_minutes(market, symbol)


def test_incomplete_listings_are_evaluated_again_soon(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """Review of E2, second round: with incomplete listings at 23:59 nothing is stored and
    the evaluation is tried again 30 s later, still for midnight; the current universe
    stays in force meanwhile."""
    recorder, sink, fake = setup
    run(recorder.startup(START))
    fake.futures = []  # KuCoin lists no contract at 23:59
    run(beat(recorder, MIDNIGHT - timedelta(minutes=1)))
    assert {e.evaluated_at for e in sink.universe} == {START}
    assert recorder._next_evaluation == MIDNIGHT - timedelta(seconds=30)
    fake.futures = ["XBTUSDTM"]
    run(beat(recorder, MIDNIGHT - timedelta(seconds=30)))
    assert {e.evaluated_at for e in sink.universe} == {START, MIDNIGHT}, "on time, for midnight"
    assert recorder._next_evaluation == MIDNIGHT + EVALUATION_TIME


def test_listings_missing_until_after_midnight_give_a_late_evaluation(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, fake = setup
    late = MIDNIGHT + timedelta(seconds=30)

    async def scenario() -> None:
        await recorder.startup(START)
        fake.futures = []
        for moment in (MIDNIGHT - timedelta(minutes=1), MIDNIGHT - timedelta(seconds=30), MIDNIGHT):
            await beat(recorder, moment)
        assert {e.evaluated_at for e in sink.universe} == {START}, "never a partial universe"
        fake.futures = ["XBTUSDTM"]
        fake.spot = ["BTC-USDT", "ETH-USDT"]
        await beat(recorder, late)

    run(scenario())
    assert {e.evaluated_at for e in sink.universe} == {START, late}
    assert recorder.restart_streams is True
    assert recorder.core is not None
    assert [s.symbol for s in recorder.core.specs] == ["BTC-USDT", "XBTUSDTM", "ETH-USDT"]
    assert recorder._next_evaluation == MIDNIGHT + EVALUATION_TIME


def test_a_stall_is_an_outage_never_a_healthy_connection(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """The live run on 8 November 2026 froze for 17 minutes when the PC was suspended:
    that time must be recorded as a gap and its slots as desconectado."""
    recorder, sink, _fake = setup

    async def scenario() -> None:
        await recorder.startup(START)
        core = recorder.core
        assert core is not None
        for market in ("SPOT", "FUTURES"):
            core.on_state(market, "connected", START + timedelta(seconds=1), "wss://...")
        recorder._last_beat = START + timedelta(seconds=2)  # as run() does
        await beat(recorder, START + timedelta(seconds=3))  # one second later: no stall
        frozen_until = START + timedelta(minutes=2)
        await beat(recorder, frozen_until)  # the next beat comes two minutes late

    run(scenario())
    gaps = [g for t in sink.ticks for g in t.gaps if g.cause is GapCause.PROCESO_DETENIDO]
    assert {g.channel for g in gaps} == {"obu5", "obu50", "trade", "kline", "mark-price"}
    assert {(g.start_at, g.end_at) for g in gaps} == {
        (START + timedelta(seconds=3), START + timedelta(minutes=2))
    }
    frozen = [
        s
        for t in sink.ticks
        for s in t.slots
        if START + timedelta(seconds=10) <= s.slot_start < START + timedelta(minutes=1, seconds=50)
    ]
    assert frozen and {s.state for s in frozen} == {SlotState.DESCONECTADO}


# -- the feed of the simulator (F5-E3c c2, 02 §7.3.13): rule R10 -----------------------------


def test_r10_the_feed_writes_its_batches_from_the_streams_and_retries_one_not_written(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    import psycopg

    from kbot.ingest.alimento import Alta

    recorder, sink, _ = setup
    written: list[int] = []
    failing = [True]
    write = sink.write_feed

    def flaky(lote: object) -> bool:
        if failing[0]:
            failing[0] = False
            raise psycopg.OperationalError("the base is down")
        written.append(lote.batch_id)  # type: ignore[attr-defined]
        return write(lote)  # type: ignore[arg-type]

    sink.write_feed = flaky  # type: ignore[method-assign]

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", t), t + timedelta(seconds=0.1))
        recorder._on_control("FUTURES", t + timedelta(seconds=0.2))  # a pong: a proof of life
        sink.feed_altas.append(Alta(1, "SPOT", "BTC-USDT", t + timedelta(seconds=0.5)))
        try:
            await beat(recorder, t + timedelta(seconds=1))  # its batch fails
        except psycopg.Error as exc:
            raise AssertionError(f"R10 | the recorder stopped at one failure: {exc}") from exc
        assert sink.feed_batches == [], "R10 | a batch written while the base is down"
        await beat(recorder, t + timedelta(seconds=2))  # the same batch, written
        recorder.report_stall(t + timedelta(seconds=2.5), t + timedelta(seconds=9))
        await beat(recorder, t + timedelta(seconds=10))

    run(scenario())
    assert written[0] == 1, f"R10 | the first batch {written}"
    first = sink.feed_batches[0]
    assert [(o.symbol, o.price) for o in first.operaciones] == [("BTC-USDT", "100.1")], (
        f"R10 | {first.operaciones}"
    )
    assert [(r.interest_id, r.kind) for r in first.cobertura] == [(1, "abierta")], (
        f"R10 | {first.cobertura}"
    )
    proofs = [(p.market, p.recibido) for p in first.pruebas]
    assert ("FUTURES", START + timedelta(seconds=1.2)) in proofs, f"R10 | {proofs}"
    downs = [(d.market, d.cause) for b in sink.feed_batches for d in b.desconexiones]
    assert downs == [("SPOT", "proceso_detenido"), ("FUTURES", "proceso_detenido")], (
        f"R10 | {downs}"
    )
    ids = [b.batch_id for b in sink.feed_batches]
    assert ids == list(range(1, len(ids) + 1)), f"R10 | the chain {ids}"


def test_r10_the_recorder_stops_only_after_its_limit_of_batches_not_written_in_a_row(
    setup: tuple[Recorder, MemorySink, FakeKucoin], monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    from kbot.ingest import service

    monkeypatch.setattr(service, "FEED_RETRY_LIMIT", 3)
    recorder, sink, _ = setup
    down = [True]
    write = sink.write_feed

    def flaky(lote: object) -> bool:
        if down[0]:
            raise psycopg.OperationalError("the base is down")
        return write(lote)  # type: ignore[arg-type]

    sink.write_feed = flaky  # type: ignore[method-assign]

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        for n, up in enumerate([False, False, True, False, False], 1):
            down[0] = not up
            try:
                await beat(recorder, t + timedelta(seconds=n))
            except psycopg.Error as exc:
                raise AssertionError(f"R10 | stopped at step {n}: {exc}") from exc
        down[0] = True
        with rechaza("R10", psycopg.OperationalError):  # the third failure in a row
            await beat(recorder, t + timedelta(seconds=6))

    run(scenario())


def _feed_down(sink: MemorySink) -> None:
    import psycopg

    def down(lote: object) -> bool:
        raise psycopg.OperationalError("the base is down")

    sink.write_feed = down  # type: ignore[method-assign]


def test_r10_what_the_feed_holds_unwritten_is_bounded_in_time_and_rows(
    setup: tuple[Recorder, MemorySink, FakeKucoin], monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    from kbot.ingest.alimento import Alta
    from kbot.ingest.service import TaskEnded

    recorder, sink, _ = setup
    mono = [1000.0]
    recorder._monotonic = lambda: mono[0]

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        sink.feed_altas.append(Alta(1, "SPOT", "BTC-USDT", t + timedelta(seconds=0.5)))
        for n in range(1, 6):  # ten minutes with every batch written: no bound is passed
            mono[0] += 120
            try:
                await beat(recorder, t + timedelta(seconds=n / 10))
            except TaskEnded as exc:
                raise AssertionError(f"R10 | stopped with the base up: {exc}") from exc
        _feed_down(sink)
        for n in range(1, 4):  # a few minutes of failures: it goes on
            mono[0] += 120
            try:
                await beat(recorder, t + timedelta(seconds=n))
            except psycopg.Error as exc:
                raise AssertionError(f"R10 | stopped at a batch not written: {exc}") from exc
        mono[0] += 3 * 60 + 1  # past 9 minutes since it last held nothing
        with rechaza("R10", TaskEnded, "unwritten"):
            await beat(recorder, t + timedelta(seconds=5))

    run(scenario())


def test_r10_a_step_that_waits_minutes_is_stopped_by_the_feed_bound(
    setup: tuple[Recorder, MemorySink, FakeKucoin], monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from kbot.core.clock import ManualClock
    from kbot.ingest import service
    from kbot.ingest.service import TaskEnded

    recorder, sink, _ = setup
    monkeypatch.setattr(service, "SUPERVISION_SECONDS", 0.01)
    release = threading.Event()
    write = sink.write_feed

    mono = [1000.0]

    def slow(lote: object) -> bool:
        mono[0] += 9 * 60 + 1  # the minutes pass while the write waits
        release.wait(2)
        return write(lote)  # type: ignore[arg-type]

    sink.write_feed = slow  # type: ignore[method-assign]
    recorder._monotonic = lambda: mono[0]

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        watchdog = asyncio.create_task(asyncio.sleep(3600))
        stop = asyncio.Event()
        try:
            with rechaza("R10", TaskEnded, "unwritten"):
                await recorder._supervised_step(
                    ManualClock(t + timedelta(seconds=2)), stop, [], watchdog
                )
        finally:
            release.set()
            watchdog.cancel()

    run(scenario())


def test_r10_the_next_run_writes_the_interval_lost(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, _ = setup
    write = sink.write_feed
    down = [False]

    def flaky(lote: object) -> bool:
        import psycopg

        if down[0]:
            raise psycopg.OperationalError("the base is down")
        return write(lote)  # type: ignore[arg-type]

    sink.write_feed = flaky  # type: ignore[method-assign]

    async def first() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        await beat(recorder, t + timedelta(seconds=1))
        await beat(recorder, t + timedelta(seconds=2))
        down[0] = True
        import contextlib

        import psycopg

        with contextlib.suppress(psycopg.Error):  # how this run ends is not this test's
            await beat(recorder, t + timedelta(seconds=3))  # not written: the run stops here

    run(first())
    written = sink.feed_batches[-1]
    later = Recorder(sink, rest=recorder._rest)
    down[0] = False
    restart = START + timedelta(seconds=20, microseconds=300)

    async def second() -> None:
        await later.startup(restart)
        for market in ("SPOT", "FUTURES"):
            later._on_state(market, "connected", restart, "wss://...")
        await beat(later, restart + timedelta(seconds=2))

    run(second())
    first_again = sink.feed_batches[sink.feed_batches.index(written) + 1]
    assert first_again.previous == written.batch_id, f"R10 | {first_again.previous}"
    lost = (written.hasta, START + timedelta(seconds=21))
    assert first_again.lost == lost, f"R10 | the interval lost {first_again.lost}"


def _subscribed(recorder: Recorder, symbol: str) -> bool:
    core = recorder.core
    assert core is not None
    return any(s.symbol == symbol for m in ("SPOT", "FUTURES") for s in core.subscriptions(m))


def test_r10_a_covered_instrument_out_of_the_universe_is_kept_to_the_midnight_after_its_baja(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    from kbot.ingest.alimento import Alta

    recorder, sink, _ = setup

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", t), t + timedelta(seconds=0.1))
        sink.feed_altas.append(Alta(1, "SPOT", "BTC-USDT", t + timedelta(seconds=0.5)))
        sink.feed_altas.append(Alta(2, "SPOT", "ETH-USDT", t + timedelta(seconds=0.5)))
        await beat(recorder, t + timedelta(seconds=1))
        answers = {(r.interest_id, r.kind) for b in sink.feed_batches for r in b.cobertura}
        assert answers == {(1, "abierta"), (2, "imposible")}, f"R10 | {answers}"
        assert not _subscribed(recorder, "ETH-USDT"), "R10 | an alta out of the universe"
        core = recorder.core
        assert core is not None
        # BTC leaves the universe (at a midnight) with its alta open: still recorded
        recorder._tomorrow = (
            t + timedelta(seconds=1.5),
            [s for s in core.specs if s.symbol != "BTC-USDT"],
        )
        recorder._switch_day(t + timedelta(seconds=1.5))
        assert _subscribed(recorder, "BTC-USDT"), "R10 | a covered instrument lost its streams"
        recorder.restart_streams = False
        await beat(recorder, t + timedelta(seconds=2))
        assert _subscribed(recorder, "BTC-USDT"), "R10 | released with its alta open"
        sink.feed_bajas.append(1)  # its last baja
        await beat(recorder, t + timedelta(seconds=3))
        closed = {(r.interest_id, r.kind) for b in sink.feed_batches for r in b.cobertura}
        assert (1, "cerrada") in closed, f"R10 | {closed}"
        # its day is whole (F5E3C2-09): recorded until the midnight after its last baja
        assert _subscribed(recorder, "BTC-USDT"), "R10 | let go before midnight"
        recorder.restart_streams = False
        midnight = t + timedelta(seconds=4)
        recorder._tomorrow = (midnight, [s for s in core.specs if s.symbol != "BTC-USDT"])
        recorder._switch_day(midnight)
        assert not _subscribed(recorder, "BTC-USDT"), "R10 | recorded after that midnight"
        assert recorder.restart_streams, "R10 | the subscriptions were not renewed"

    run(scenario())


def _out_of_universe(sink: MemorySink, symbol: str) -> None:
    from dataclasses import replace

    sink.universe = [
        replace(e, in_universe=False) if e.symbol == symbol else e for e in sink.universe
    ]


def _traded(sink: MemorySink, symbol: str, minute: datetime) -> None:
    """A trade row of ``data_quality_minute`` of the Spot ``symbol``, as a run wrote it."""
    from kbot.ingest.core import TickOutput
    from kbot.market.last_candles import FlowMinute

    flow = FlowMinute("SPOT", symbol, "trade", minute, FlowState.S3, 0, 0, 0)
    sink.ticks.append(TickOutput(flows=[flow]))


def test_r10_a_run_goes_on_until_midnight_with_what_was_recorded_today_out_of_the_universe(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, _ = setup
    run(recorder.startup(START))
    _out_of_universe(sink, "BTC-USDT")
    _traded(sink, "BTC-USDT", DAY - timedelta(minutes=1))  # the day before only
    before = Recorder(sink, rest=recorder._rest)
    run(before.startup(START))
    assert not _subscribed(before, "BTC-USDT"), "R10 | recorded for a day before today"
    _traded(sink, "BTC-USDT", START - timedelta(minutes=5))  # today, with no alta open
    later = Recorder(sink, rest=recorder._rest)
    run(later.startup(START))
    assert _subscribed(later, "BTC-USDT"), "R10 | a run let go of what was recorded today"
    assert ("SPOT", "BTC-USDT") not in later._universe_keys, "R10 | it is not of the universe"


def test_r10_a_day_closes_also_what_was_recorded_out_of_the_universe(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, _ = setup
    run(recorder.startup(START))
    _out_of_universe(sink, "BTC-USDT")
    _traded(sink, "BTC-USDT", MIDNIGHT - timedelta(minutes=8))
    later = Recorder(sink, rest=recorder._rest)  # once its candle can no longer be recovered
    run(later.startup(MIDNIGHT + timedelta(days=2, hours=1)))
    run(beat(later, MIDNIGHT + timedelta(days=2, hours=1, seconds=1)))
    assert ("SPOT", "BTC-USDT", DAY) in sink.closed_days, f"R10 | closed {sink.closed_days}"


def _evaluation(sink: MemorySink, at: datetime, member: bool, l50: bool) -> None:
    """A new evaluation of the universe at ``at``, with BTC-USDT as said and the rest as
    the latest one."""
    from dataclasses import replace

    latest = max(e.evaluated_at for e in sink.universe)
    sink.universe += [
        replace(e, evaluated_at=at, in_universe=member, l50_candidate=l50)
        if e.symbol == "BTC-USDT"
        else replace(e, evaluated_at=at)
        for e in sink.universe
        if e.evaluated_at == latest
    ]


def _l50(recorder: Recorder, symbol: str) -> bool:
    core = recorder.core
    assert core is not None
    return next(s.l50 for s in core.specs if s.symbol == symbol)


def _covered_btc(sink: MemorySink, recorder: Recorder, l50: bool) -> Recorder:
    """A run where BTC-USDT is a member with depth 50 as said, and an alta of it answered
    abierta and written."""
    from kbot.ingest.alimento import Alta

    run(recorder.startup(START))
    _evaluation(sink, START + timedelta(milliseconds=1), member=True, l50=l50)  # the latest
    covered = Recorder(sink, rest=recorder._rest)

    async def scenario() -> None:
        await covered.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            covered._on_state(market, "connected", t, "wss://...")
        covered._on_message("SPOT", trade("SPOT", "BTC-USDT", t), t + timedelta(seconds=0.1))
        sink.feed_altas.append(Alta(1, "SPOT", "BTC-USDT", t + timedelta(seconds=0.5)))
        await beat(covered, t + timedelta(seconds=1))

    run(scenario())
    answers = [(r.kind, r.l50) for b in sink.feed_batches for r in b.cobertura]
    assert answers == [("abierta", l50)], f"R10 | {answers}"
    return covered


def test_r10_a_coverage_keeps_after_any_stop_the_depth_50_it_promised(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, _ = setup
    covered = _covered_btc(sink, recorder, l50=True)
    core = covered.core
    assert core is not None
    btc = "BTC-USDT"
    covered._tomorrow = (
        MIDNIGHT,
        [replace_l50(s, False) if s.symbol == btc else s for s in core.specs],
    )
    covered._switch_day(MIDNIGHT)
    assert _l50(covered, btc), "R10 | a midnight lost the depth 50 its coverage promised"
    # three days stopped; the evaluation of the day has it out, without depth 50
    day = MIDNIGHT + timedelta(days=2)
    _evaluation(sink, day + timedelta(seconds=1), member=False, l50=False)
    later = Recorder(sink, rest=recorder._rest)
    run(later.startup(day + timedelta(hours=1)))
    assert _subscribed(later, "BTC-USDT"), "R10 | a covered instrument not recorded"
    assert _l50(later, "BTC-USDT"), "R10 | the depth 50 its coverage promised is lost"


def test_r10_depth_50_gained_as_a_member_after_the_coverage_goes_when_it_leaves(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, _ = setup
    covered = _covered_btc(sink, recorder, l50=False)
    core = covered.core
    assert core is not None
    btc = "BTC-USDT"
    covered._tomorrow = (MIDNIGHT, [replace_l50(s, s.symbol == btc or s.l50) for s in core.specs])
    covered._switch_day(MIDNIGHT)
    assert _l50(covered, btc), "R10 | a member without the depth 50 of its evaluation"
    second = MIDNIGHT + timedelta(days=1)
    covered._tomorrow = (second, [s for s in core.specs if s.symbol != btc])
    covered._switch_day(second)
    assert _subscribed(covered, btc), "R10 | a covered instrument let go"
    assert not _l50(covered, btc), "R10 | depth 50 its coverage did not promise"
    # a run of that day rebuilds the same channels from the base
    _evaluation(sink, second + timedelta(seconds=1), member=False, l50=False)
    later = Recorder(sink, rest=recorder._rest)
    run(later.startup(second + timedelta(hours=1)))
    assert _subscribed(later, btc), "R10 | a covered instrument not recorded at the start"
    assert not _l50(later, btc), "R10 | a run gives depth 50 its coverage did not promise"


def test_r10_a_run_keeps_the_depth_50_each_open_alta_promised_after_the_switch(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, _ = setup
    _covered_btc(sink, recorder, l50=True)  # its alta opens in the day, and promises
    # an evaluation out of time before that alta's batch: only the open promise gives it
    _evaluation(sink, START + timedelta(seconds=1), member=False, l50=False)
    later = Recorder(sink, rest=recorder._rest)
    run(later.startup(START + timedelta(seconds=90)))
    assert _subscribed(later, "BTC-USDT"), "R10 | a covered instrument not recorded"
    assert _l50(later, "BTC-USDT"), "R10 | a restart loses the depth 50 promised in the day"


def test_r10_a_run_after_a_switch_out_of_time_drops_a_promise_closed_before_it(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    from kbot.ingest.alimento import Lote, Respuesta

    recorder, sink, _ = setup
    _covered_btc(sink, recorder, l50=True)  # open at the midnight, promising
    last = sink.feed_batches[-1]
    closed = MIDNIGHT + timedelta(seconds=10)
    cerrada = Respuesta(1, "SPOT", "BTC-USDT", "cerrada", hasta=closed)
    sink.feed_batches.append(
        Lote(
            last.batch_id + 1, last.batch_id, closed, None, (), (), (), (), (), (cerrada,), "0" * 64
        )
    )
    # a switch out of time after the close: the run that switched gave no depth 50
    _evaluation(sink, MIDNIGHT + timedelta(seconds=30), member=True, l50=False)
    later = Recorder(sink, rest=recorder._rest)
    run(later.startup(MIDNIGHT + timedelta(seconds=90)))
    assert _subscribed(later, "BTC-USDT"), "R10 | a member not recorded"
    assert not _l50(later, "BTC-USDT"), "R10 | depth 50 of a coverage closed before the switch"


def test_r10_a_covered_instrument_out_of_the_universe_has_no_depth_50_of_its_evaluation(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    recorder, sink, _ = setup
    _covered_btc(sink, recorder, l50=False)
    _evaluation(sink, START + timedelta(seconds=30), member=False, l50=True)
    later = Recorder(sink, rest=recorder._rest)
    run(later.startup(START + timedelta(seconds=90)))
    assert _subscribed(later, "BTC-USDT"), "R10 | a covered instrument not recorded"
    assert not _l50(later, "BTC-USDT"), "R10 | depth 50 of an evaluation out of the universe"


def replace_l50(spec: object, l50: bool) -> object:
    from dataclasses import replace

    return replace(spec, l50=l50)  # type: ignore[type-var]


def test_r10_a_run_starts_recording_a_covered_instrument_out_of_the_universe(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    from dataclasses import replace

    from kbot.ingest.alimento import Alta

    recorder, sink, _ = setup

    async def first() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", t), t + timedelta(seconds=0.1))
        sink.feed_altas.append(Alta(1, "SPOT", "BTC-USDT", t + timedelta(seconds=0.5)))
        await beat(recorder, t + timedelta(seconds=1))

    run(first())
    sink.universe = [
        replace(e, in_universe=False) if e.symbol == "BTC-USDT" else e for e in sink.universe
    ]
    later = Recorder(sink, rest=recorder._rest)
    run(later.startup(START + timedelta(seconds=30)))
    assert _subscribed(later, "BTC-USDT"), "R10 | a covered instrument not recorded at the start"
    later_core = later.core
    assert later_core is not None
    assert ("SPOT", "BTC-USDT") not in later._universe_keys, "R10 | it is not of the universe"


def test_r9_the_recorder_gives_each_reading_of_its_streams_as_read(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    from kbot.ingest.alimentador import RelojAtrasado

    recorder, _, _ = setup
    reading = [START]

    class Clock:
        def now(self) -> datetime:
            return reading[0]

    async def scenario() -> None:
        await recorder.startup(START)
        feed = recorder.alimentador
        assert feed is not None
        t = START + timedelta(seconds=3)
        recorder._clock = Clock()  # type: ignore[assignment]
        reading[0] = t
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        # a step that read its now before the event loop gave what came meanwhile
        late = t + timedelta(seconds=0.6)
        recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", late), late)
        recorder._on_control("FUTURES", late)
        try:
            feed.frontera(t + timedelta(seconds=0.5))
        except RelojAtrasado as exc:
            raise AssertionError(f"R9 | a step's reading taken before: {exc}") from exc
        # a reading inside a callback, before the streams' last: the clock went back
        back = t + timedelta(seconds=0.55)
        reading[0] = back
        with rechaza("R9", RelojAtrasado):  # never hidden behind the time of its event
            recorder._on_state("FUTURES", "disconnected", late, "ConnectionClosedError: x")
        with rechaza("R9", RelojAtrasado):
            recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", back), back)
        with rechaza("R9", RelojAtrasado):
            recorder._on_control("SPOT", back)

    run(scenario())


def test_r10_writing_an_old_batch_does_not_make_the_rows_held_after_it_younger(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    import psycopg

    from kbot.ingest.service import TaskEnded

    recorder, sink, _ = setup
    mono = [0.0]
    recorder._monotonic = lambda: mono[0]
    write = sink.write_feed

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        first = t + timedelta(seconds=0.5)
        recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", first), first)
        _feed_down(sink)
        try:
            await beat(recorder, t + timedelta(seconds=1))  # its batch waits
        except psycopg.Error as exc:
            raise AssertionError(f"R10 | stopped at a batch not written: {exc}") from exc
        later = t + timedelta(seconds=1.5)
        recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", later), later)
        mono[0] = 500.0
        sink.write_feed = write  # type: ignore[method-assign]
        await beat(recorder, t + timedelta(seconds=2))  # only the old batch is written
        assert sink.feed_batches, "R10 | the old batch is written"
        _feed_down(sink)
        mono[0] = 650.0  # the row read at 1.5 s has waited 650 s, the write 150 s
        with rechaza("R10", TaskEnded, "unwritten"):
            await beat(recorder, t + timedelta(seconds=3))

    run(scenario())


def test_r10_a_frontier_repeated_does_not_make_the_rows_held_at_it_younger(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    from kbot.ingest.service import TaskEnded

    recorder, _, _ = setup
    mono = [0.0]
    recorder._monotonic = lambda: mono[0]

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", t), t)  # read at the frontier
        await beat(recorder, t)
        mono[0] = 500.0  # the wall clock stays at t while the monotonic one goes on
        await beat(recorder, t)
        mono[0] = 650.0  # the row read at t has waited 650 s
        with rechaza("R10", TaskEnded, "unwritten"):
            await beat(recorder, t)

    run(scenario())


def test_r10_the_rows_held_are_bounded_with_those_of_the_last_reading(
    setup: tuple[Recorder, MemorySink, FakeKucoin], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kbot.ingest import service
    from kbot.ingest.service import TaskEnded

    recorder, _, _ = setup
    monkeypatch.setattr(service, "FEED_MAX_ROWS", 7)  # a message: its row and its proof

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        for k in range(4):  # the last one still in the adapter, its reading not over
            moment = t + timedelta(seconds=0.1 + k / 10)
            recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", moment), moment)
            if k == 2:
                try:
                    recorder._feed_guard()  # three messages, six rows: within the bound
                except TaskEnded as exc:
                    raise AssertionError(f"R10 | stopped at the bound: {exc}") from exc
        with rechaza("R10", TaskEnded, "unwritten"):
            recorder._feed_guard()

    run(scenario())


def test_r14_a_candle_that_cannot_be_checked_is_logged_and_the_rest_go_on(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """An amount that is not a number (the base only asks it to start with a digit) leaves
    its minute without a row, read once, and never stops the recorder."""
    from decimal import InvalidOperation

    from kbot.ingest.contraste import Vela

    recorder, sink, _ = setup
    m = START.replace(second=0)
    one = Decimal("1")
    velas = [
        Vela("SPOT", s, m, m + timedelta(seconds=61), one, one, one, one, one)
        for s in ("BTC-USDT", "ETH-USDT")
    ]
    calls: list[str] = []
    written: set[str] = set()

    def candidates(
        since: datetime, skip: frozenset[tuple[str, str, datetime]], n: int
    ) -> list[Vela]:
        return [
            v
            for v in velas
            if (v.market, v.symbol, v.minute) not in skip and v.symbol not in written
        ][:n]

    def check(vela: Vela) -> str:
        calls.append(vela.symbol)
        if vela.symbol == "BTC-USDT":
            raise InvalidOperation("5.1.2")
        written.add(vela.symbol)
        return "escrita"

    sink.feed_check_candidates = candidates  # type: ignore[method-assign]
    sink.check_feed_minute = check  # type: ignore[method-assign]

    async def scenario() -> None:
        for _ in range(2):
            recorder._next_check = None
            await recorder._check_minutes(m + timedelta(minutes=2))

    try:
        run(scenario())
    except ArithmeticError as exc:
        raise AssertionError(f"R14 | an invalid amount stops the recorder: {exc!r}") from exc
    assert calls == ["BTC-USDT", "ETH-USDT"], f"R14 | {calls}"
    assert ("SPOT", "BTC-USDT", m) in recorder._unchecked, "R14 | an invalid minute read again"


def test_r14_the_recorder_checks_each_covered_minute_once_and_a_left_out_one_once(
    setup: tuple[Recorder, MemorySink, FakeKucoin],
) -> None:
    """F5E3C2-02: after its batches, the recorder checks the covered minutes against their
    REST candles; a minute left out (S29) is read once, and none twice."""
    from kbot.ingest.alimento import Alta
    from kbot.ingest.contraste import Vela

    recorder, sink, _ = setup
    m = START.replace(second=0) + timedelta(minutes=1)  # the start's own minute is a gap
    gap = m + timedelta(minutes=1)
    one = Decimal("2")  # KuCoin's candle counts both sides of its only trade
    price = Decimal("100.1")
    sink.feed_candles = [
        Vela("SPOT", "BTC-USDT", m, m + timedelta(seconds=61), price, price, price, price, one),
        Vela("SPOT", "BTC-USDT", gap, gap + timedelta(seconds=21), price, price, price, price, one),
    ]
    calls: list[datetime] = []
    check = sink.check_feed_minute

    def counted(vela: Vela) -> str:
        calls.append(vela.minute)
        return check(vela)

    sink.check_feed_minute = counted  # type: ignore[method-assign]
    during: dict[object, object] = {}

    async def scenario() -> None:
        await recorder.startup(START)
        t = START + timedelta(seconds=1)
        for market in ("SPOT", "FUTURES"):
            recorder._on_state(market, "connected", t, "wss://...")
        recorder._on_message("SPOT", trade("SPOT", "BTC-USDT", t), t + timedelta(seconds=0.1))
        sink.feed_altas.append(Alta(1, "SPOT", "BTC-USDT", t + timedelta(seconds=0.5)))
        events = [  # each at the first beat from its moment, every 5 s
            (m + timedelta(seconds=5), lambda at: recorder._on_message(
                "SPOT", trade("SPOT", "BTC-USDT", at, sequence=2), at)),
            (gap + timedelta(seconds=10), lambda at: recorder._on_state(
                "SPOT", "disconnected", at, "ConnectionClosedError: x")),
            (gap + timedelta(seconds=20), lambda at: recorder._on_state(
                "SPOT", "connected", at, "wss://...")),
        ]  # fmt: skip
        moment = t + timedelta(seconds=1)
        while moment < MIDNIGHT - timedelta(seconds=5):
            while events and events[0][0] <= moment:
                events.pop(0)[1](moment)
            await beat(recorder, moment)
            moment += timedelta(seconds=5)
        during.update(sink.feed_checks)  # what the steps checked, after their batches
        for _ in range(2):  # later runs read neither minute again
            recorder._next_check = None
            await recorder._check_minutes(moment)

    run(scenario())
    found = {
        k: (c.resultado.resultado if c.resultado else None) for k, c in sink.feed_checks.items()
    }
    assert found == {("SPOT", "BTC-USDT", m): "compatible"}, f"R14 | {found}"
    assert list(during) == [("SPOT", "BTC-USDT", m)], f"R14 | not checked by the steps: {during}"
    assert calls == [m, gap], f"R14 | each minute read once: {calls}"
