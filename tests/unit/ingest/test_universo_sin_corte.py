"""A change of the universe inside an open connection (02 §7.6.2, rule ``G1``): the
instruments that stay lose nothing in the core nor in the feed of the simulator, and what
enters counts from its subscription, not before."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.ingest.alimentador import Alimentador
from kbot.ingest.alimento import Alimento, Alta
from kbot.ingest.core import FAREWELL, InstrumentSpec, RecorderCore, TickOutput
from kbot.market.depth import SlotState
from kbot.market.gaps import DataGap, GapCause
from kbot.market.mark_candles import FlowState
from tests.unit.ingest.messages import book, kline, mark, trade

MIDNIGHT = datetime(2026, 12, 25, tzinfo=UTC)
START = MIDNIGHT - timedelta(minutes=2)
SEC = timedelta(seconds=1)


def spec(symbol: str, l50: bool = False) -> InstrumentSpec:
    return InstrumentSpec(
        "FUTURES", symbol, Decimal("0.1"), Decimal("0.001"), l50, index_symbol=f".K{symbol}"
    )


XBT, ETH, SOL = spec("XBTUSDTM", l50=True), spec("ETHUSDTM"), spec("SOLUSDTM")


class Tape:
    """A recorder whose exchange gives each subscription a mark and a book every second."""

    def __init__(self, *specs: InstrumentSpec) -> None:
        self.core = RecorderCore(specs, started_at=START)
        self.core.on_state("FUTURES", "connected", START, "wss://...")
        self.gives = set(self.core.subscriptions("FUTURES"))
        self.out: list[TickOutput] = []
        self.now = START

    def run(self, until: datetime) -> None:
        """Each second: the values, and the tick of the recorder 0.9 s later."""
        while self.now < until:
            at = self.now + SEC / 10
            seq = int(at.timestamp())
            for sub in sorted(self.gives, key=str):
                self.core.on_message("FUTURES", self._message(sub, seq, at), at)
            self.core.on_alive("FUTURES", self.now + 0.8 * SEC)
            self.out.append(self.core.tick(self.now + 0.9 * SEC))
            self.core.written()
            self.now += SEC

    def _message(self, sub: Any, seq: int, at: datetime) -> dict[str, Any]:
        if sub.channel == "obu":
            return book("FUTURES", sub.symbol, seq, at, dict(sub.options)["depth"])
        if sub.channel == "trade":
            return trade("FUTURES", sub.symbol, at)
        if sub.channel == "kline":
            return kline("FUTURES", sub.symbol, at.replace(second=0, microsecond=0), at)
        return mark(sub.symbol, at.replace(microsecond=0))  # KuCoin gives whole seconds

    def change(
        self,
        *specs: InstrumentSpec,
        subscribed: float | None = 0.4,
        at: datetime = MIDNIGHT,
    ) -> None:
        assert self.core.apply_universe(specs, at)
        self.gives = set(self.core.subscriptions("FUTURES"))
        if subscribed is not None:
            self.core.on_state("FUTURES", "subscribed", at + subscribed * SEC, "")

    @property
    def gaps(self) -> list[DataGap]:
        """Those of the change: the first connection has its own, of no length."""
        return [g for out in self.out for g in out.gaps]

    def flows(self, symbol: str, channel: str) -> dict[datetime, FlowState]:
        return {
            f.minute: f.flow_state
            for out in self.out
            for f in out.flows
            if (f.symbol, f.channel) == (symbol, channel)
        }


def test_the_ones_that_stay_have_a_whole_minute_at_midnight() -> None:
    tape = Tape(XBT, ETH)
    tape.run(MIDNIGHT)
    tape.change(XBT, SOL)  # ETH leaves and SOL enters
    tape.run(MIDNIGHT + timedelta(minutes=2, seconds=20))
    for channel in ("trade", "kline", "mark-price"):
        flows = tape.flows("XBTUSDTM", channel)
        assert len(flows) == 4 and set(flows.values()) == {FlowState.S1}, f"G1 | {channel}"
    slots = [s for out in tape.out for s in out.slots if s.symbol == "XBTUSDTM"]
    assert {s.state for s in slots} == {SlotState.VALIDA}, "G1 | a book of one that stays"
    assert not [g for g in tape.gaps if g.symbol == "XBTUSDTM"], "G1 | a gap of one that stays"


def test_the_one_that_enters_waits_for_its_subscription() -> None:
    tape = Tape(XBT)
    tape.run(MIDNIGHT)
    tape.change(XBT, SOL, subscribed=None)
    tape.run(MIDNIGHT + 3 * SEC)
    assert not tape.gaps, "G1 | its gap ended before anybody confirmed it"
    tape.core.on_state("FUTURES", "subscribed", MIDNIGHT + 3 * SEC, "")
    tape.run(MIDNIGHT + timedelta(minutes=2, seconds=20))
    assert {(g.symbol, g.channel, g.start_at, g.end_at) for g in tape.gaps} == {
        ("SOLUSDTM", channel, MIDNIGHT, MIDNIGHT + 3 * SEC) for channel in SOL.channels()
    }, "G1 | the gap of what enters is not from midnight to its subscription"
    flows = tape.flows("SOLUSDTM", "trade")
    assert flows == {MIDNIGHT: FlowState.S2, MIDNIGHT + timedelta(minutes=1): FlowState.S1}, (
        "G1 | the minute in which it enters is whole, or the next one is not"
    )
    first = min(
        (s for out in tape.out for s in out.slots if s.symbol == "SOLUSDTM"),
        key=lambda s: s.slot_start,
    )
    assert first.slot_start == MIDNIGHT and first.state is not SlotState.VALIDA, (
        "G1 | a book received before the subscription was confirmed made its interval good"
    )


def test_the_book_of_50_levels_comes_and_goes_alone() -> None:
    tape = Tape(XBT, ETH)
    tape.run(MIDNIGHT)
    tape.change(replace(XBT, l50=False), replace(ETH, l50=True))
    tape.run(MIDNIGHT + timedelta(minutes=2, seconds=20))
    assert {(g.symbol, g.channel, g.start_at, g.end_at) for g in tape.gaps} == {
        ("ETHUSDTM", "obu50", MIDNIGHT, MIDNIGHT + 0.4 * SEC)
    }, "G1 | another channel was cut"
    for symbol in ("XBTUSDTM", "ETHUSDTM"):
        flows = tape.flows(symbol, "mark-price")
        assert len(flows) == 4 and set(flows.values()) == {FlowState.S1}, "G1 | the mark was cut"
    old = sorted(
        s.slot_start
        for out in tape.out
        for s in out.slots
        if (s.symbol, s.depth) == ("XBTUSDTM", 50)
    )
    assert old == [START + k * 10 * SEC for k in range(12)], "G1 | the old book is not closed"
    new = [
        s
        for out in tape.out
        for s in out.slots
        if (s.symbol, s.depth) == ("ETHUSDTM", 50) and s.slot_start > MIDNIGHT
    ]
    assert len(new) >= 12, "G1 | the new book has no intervals"
    assert {s.state for s in new} == {SlotState.VALIDA}, "G1 | the new book is not good"


def test_a_change_at_another_time_has_its_gap_from_that_time() -> None:
    """A missed evaluation is made late: what changes then was recorded until then."""
    late = MIDNIGHT + timedelta(minutes=1, seconds=13)
    finer = replace(ETH, multiplier=Decimal("0.0001"))
    for before, after, cut in (
        ((XBT,), (XBT, SOL), {("SOLUSDTM", c) for c in SOL.channels()}),
        ((XBT, ETH), (XBT, replace(ETH, l50=True)), {("ETHUSDTM", "obu50")}),
        ((XBT, ETH), (XBT, finer), {("ETHUSDTM", c) for c in ETH.channels()}),
    ):
        tape = Tape(*before)
        tape.run(late)
        tape.change(*after, at=late, subscribed=0.6)
        tape.run(MIDNIGHT + timedelta(minutes=4))
        assert {(g.symbol, g.channel, g.start_at, g.end_at) for g in tape.gaps} == {
            (*key, late, late + 0.6 * SEC) for key in cut
        }, "G1 | the gap of a change is not from its time to its subscription"
        flows = tape.flows("XBTUSDTM", "mark-price")
        assert set(flows.values()) == {FlowState.S1}, "G1 | one that stays was cut"
        for symbol, channel in cut & {("ETHUSDTM", "trade"), ("SOLUSDTM", "trade")}:
            flows = tape.flows(symbol, channel)
            minute = MIDNIGHT + timedelta(minutes=1)
            assert flows[minute] is FlowState.S2, "G1 | the minute of the change is whole"
            assert flows[minute + timedelta(minutes=1)] is FlowState.S1, "G1 | nor the next one"


def test_an_empty_list_closes_what_there_was_and_can_be_left() -> None:
    tape = Tape(XBT)
    tape.run(MIDNIGHT)
    tape.change(subscribed=None)
    assert not tape.gives, "G1 | something is still asked for"
    tape.run(MIDNIGHT + 30 * SEC)
    assert not tape.gaps and not tape.core.anomalies
    flows = tape.flows("XBTUSDTM", "mark-price")
    assert flows == {START + k * timedelta(minutes=1): FlowState.S1 for k in range(2)}, (
        "G1 | the minutes before the change are not closed, or there are others"
    )
    back = MIDNIGHT + 30 * SEC
    tape.change(XBT, at=back, subscribed=1.5)
    tape.run(MIDNIGHT + timedelta(minutes=2, seconds=20))
    assert {(g.channel, g.start_at, g.end_at) for g in tape.gaps} == {
        (channel, back, back + 1.5 * SEC) for channel in XBT.channels()
    }, "G1 | the gap of what comes back"


def test_the_last_messages_of_what_left_are_no_anomaly() -> None:
    tape = Tape(XBT, ETH)
    tape.run(MIDNIGHT)
    tape.change(replace(XBT, l50=False))
    last = MIDNIGHT + FAREWELL
    for when, anomalies in ((MIDNIGHT + SEC, 0), (last - SEC, 0), (last, 2)):
        tape.core.on_message("FUTURES", mark("ETHUSDTM", when), when)
        tape.core.on_message("FUTURES", book("FUTURES", "XBTUSDTM", 9, when, "50"), when)
        assert tape.core.anomalies == anomalies, "G1 | what had just left"
    tape.core.on_message("FUTURES", mark("SOLUSDTM", last), last)
    assert tape.core.anomalies == 3, "G1 | one that never was in the universe"


def test_a_stop_right_after_the_change_covers_the_book_that_left() -> None:
    tape = Tape(XBT)
    tape.run(MIDNIGHT)
    tape.change(replace(XBT, l50=False))
    gaps = tape.core.stop(MIDNIGHT + SEC)
    left = [g for g in gaps if g.channel == "obu50"]
    assert [(g.end_at, g.cause) for g in left] == [(MIDNIGHT, GapCause.PROCESO_DETENIDO)], (
        "G1 | the last intervals of the book that left have no explanation"
    )
    assert left[0].start_at < MIDNIGHT, "G1 | the gap of the book that left covers nothing"


def test_a_change_with_the_connection_down_waits_for_the_connection() -> None:
    tape = Tape(XBT)
    tape.run(MIDNIGHT)
    tape.core.on_state("FUTURES", "disconnected", MIDNIGHT, "ConnectionClosed: ...")
    assert tape.core.apply_universe((XBT, SOL), MIDNIGHT)
    tape.core.on_state("FUTURES", "connected", MIDNIGHT + 5 * SEC, "wss://...")
    out = tape.core.tick(MIDNIGHT + 6 * SEC)
    assert {(g.symbol, g.end_at) for g in out.gaps} == {
        ("XBTUSDTM", MIDNIGHT + 5 * SEC),
        ("SOLUSDTM", MIDNIGHT + 5 * SEC),
    }, "G1 | not both with the connection"


def test_the_book_that_leaves_with_the_connection_down_keeps_its_gap() -> None:
    tape = Tape(XBT)
    tape.run(MIDNIGHT - 20 * SEC)
    down = MIDNIGHT - 20 * SEC
    tape.core.on_state("FUTURES", "disconnected", down, "ConnectionClosed: ...")
    assert tape.core.apply_universe((replace(XBT, l50=False),), MIDNIGHT)
    gaps = tape.core.tick(MIDNIGHT + SEC).gaps
    assert [(g.channel, g.start_at, g.end_at) for g in gaps] == [("obu50", down, MIDNIGHT)], (
        "G1 | the cut of the book that left is lost"
    )


def test_a_book_that_stays_and_does_not_change_goes_on_being_good() -> None:
    """KuCoin gives a book only when it changes: the last one is good through the change."""
    tape = Tape(XBT)
    tape.run(MIDNIGHT)
    tape.change(XBT, SOL)
    tape.gives = {s for s in tape.gives if (s.symbol, s.channel) != ("XBTUSDTM", "obu")}
    tape.run(MIDNIGHT + 35 * SEC)
    after = {
        (s.depth, s.slot_start): s.state
        for out in tape.out
        for s in out.slots
        if s.symbol == "XBTUSDTM" and s.slot_start >= MIDNIGHT
    }
    assert len(after) == 6, "G1 | not three intervals of each book"
    assert set(after.values()) == {SlotState.VALIDA}, "G1 | a book of one that stays was cut"


# -- the feed of the simulator -----------------------------------------------------------------


def key(s: InstrumentSpec) -> tuple[str, str]:
    return s.market, s.symbol


def feeder(*specs: InstrumentSpec) -> Alimentador:
    a = Alimentador(Alimento(START))
    a.universo([key(s) for s in specs], l50=[key(s) for s in specs if s.l50])
    for market in ("SPOT", "FUTURES"):
        a.estado(market, "connected", START, "wss://...", START)
    return a


def ask(a: Alimentador, number: int, s: InstrumentSpec, now: datetime) -> Any:
    """The answer to an alta of ``s`` read at ``now``."""
    a.frontera(now)
    a.feed.interes([Alta(number, *key(s), now - SEC / 2)], [])
    lote = a.feed.lote()
    assert lote is not None
    a.feed.escrito(lote)
    return next(r for r in lote.cobertura if r.interest_id == number)


def test_the_feed_of_the_ones_that_stay_reaches_back_past_midnight() -> None:
    a = feeder(XBT, ETH)
    for k in range(1, 100):
        at = MIDNIGHT + (k - 90) * SEC
        if at == MIDNIGHT:
            a.universo([key(XBT), key(SOL)], l50=[key(XBT)])
            a.estado("FUTURES", "subscribed", at, "", at)
        a.mensaje("FUTURES", mark("XBTUSDTM", at), at)
        a.frontera(at)
        lote = a.feed.lote()
        if lote is not None:
            a.feed.escrito(lote)
    said = ask(a, 1, XBT, MIDNIGHT + 12 * SEC)
    assert said.kind == "abierta" and said.desde < MIDNIGHT, "G1 | the ring was cut at midnight"


def test_the_feed_of_the_one_that_enters_begins_with_its_subscription() -> None:
    a = feeder(XBT)
    a.universo([key(XBT), key(SOL)], l50=[key(XBT)])
    a.mensaje("FUTURES", mark("SOLUSDTM", MIDNIGHT + SEC), MIDNIGHT + SEC)
    said = ask(a, 1, SOL, MIDNIGHT + 3 * SEC)
    assert (said.kind, said.cause) == ("imposible", "sin_datos_validos"), (
        "G1 | its coverage was opened with channels still to come"
    )
    a.estado("FUTURES", "subscribed", MIDNIGHT + 4 * SEC, "", MIDNIGHT + 4 * SEC)
    a.mensaje("FUTURES", mark("SOLUSDTM", MIDNIGHT + 5 * SEC), MIDNIGHT + 5 * SEC)
    said = ask(a, 2, SOL, MIDNIGHT + 7 * SEC)
    assert (said.kind, said.desde) == ("abierta", MIDNIGHT + 5 * SEC), (
        "G1 | its coverage begins before its subscription"
    )


def test_a_reconnection_ends_the_wait_too() -> None:
    a = feeder(XBT)
    a.universo([key(XBT), key(SOL)], l50=[key(XBT)])
    a.estado("FUTURES", "disconnected", MIDNIGHT, "ConnectionClosed: ...", MIDNIGHT)
    a.estado("FUTURES", "connected", MIDNIGHT + 2 * SEC, "wss://...", MIDNIGHT + 2 * SEC)
    a.mensaje("FUTURES", mark("SOLUSDTM", MIDNIGHT + 3 * SEC), MIDNIGHT + 3 * SEC)
    answer = ask(a, 1, SOL, MIDNIGHT + 5 * SEC)
    assert answer.kind == "abierta", "G1 | it waits for ever"


def test_one_that_comes_back_has_new_books() -> None:
    """Its last sequence was of another subscription: the first book of this one is good."""
    a = feeder(XBT, SOL)
    a.mensaje("FUTURES", book("FUTURES", "SOLUSDTM", 900, START), START + SEC)
    a.universo([key(XBT)], l50=[key(XBT)])
    a.estado("FUTURES", "subscribed", START + 2 * SEC, "", START + 2 * SEC)
    a.universo([key(XBT), key(SOL)], l50=[key(XBT)])
    a.estado("FUTURES", "subscribed", START + 3 * SEC, "", START + 3 * SEC)
    at = START + 4 * SEC
    a.mensaje("FUTURES", book("FUTURES", "SOLUSDTM", 5, at), at)
    a.frontera(START + 6 * SEC)
    a.feed.interes([Alta(1, *key(SOL), START + 5 * SEC)], [])
    lote = a.feed.lote()
    assert lote is not None
    books = [r for r in lote.filas() if type(r).__name__ == "Libro"]
    assert [b.valido for b in books] == [True], "G1 | judged against the books of before"


@given(
    before=st.sets(st.sampled_from("ABCD"), min_size=1),
    after=st.sets(st.sampled_from("ABCD"), min_size=1),
    deep=st.tuples(st.sets(st.sampled_from("ABCD")), st.sets(st.sampled_from("ABCD"))),
    wait=st.sampled_from([0.2, 0.9, 7.0]),
)
@settings(max_examples=60, deadline=None)
def test_only_what_changes_has_a_gap(
    before: set[str], after: set[str], deep: tuple[set[str], set[str]], wait: float
) -> None:
    def specs(names: set[str], fifty: set[str]) -> list[InstrumentSpec]:
        return [spec(f"{n}USDTM", l50=n in fifty) for n in sorted(names)]

    old, new = specs(before, deep[0]), specs(after, deep[1])
    was = {(s.symbol, c) for s in old for c in s.channels()}
    now = {(s.symbol, c) for s in new for c in s.channels()}
    core = RecorderCore(old, started_at=START)
    core.on_state("FUTURES", "connected", START, "wss://...")
    core.on_alive("FUTURES", MIDNIGHT)
    core.tick(MIDNIGHT)
    assert core.apply_universe(new, MIDNIGHT) == (old != new), "G1 | whether anything changed"
    asked = {(s.symbol, f"obu{dict(s.options)['depth']}" if s.channel == "obu" else s.channel)
             for s in core.subscriptions("FUTURES")}  # fmt: skip
    assert asked == now, "G1 | what is asked for is not what is recorded"
    core.on_state("FUTURES", "subscribed", MIDNIGHT + wait * SEC, "")
    found = {(g.symbol, g.channel) for g in core.tick(MIDNIGHT + 10 * SEC).gaps}
    assert found == now - was, "G1 | the gaps are not those of what enters"
    core.written()
    assert not core.stop(MIDNIGHT + 10 * SEC) or was - now, "G1 | something is still open"
