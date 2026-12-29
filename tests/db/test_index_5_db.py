"""The funding of a T_k without its mark, in PostgreSQL (02 §7.6.5 and §7.6.6; F5-E5c, part 1): what
the base asks of the value supposed from the index before it settles it, and a whole life that is
settled so, with what its evidence says. The rule, as "R18 | what failed", is of 02 §7.6.7."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.db.conftest import create_partitions
from tests.db.objeciones import contradicha
from tests.db.test_alimento import after
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import (
    C,
    Desk,
    Settled,
    changed,
    future_metadata,
    future_symbol,
    moment,
    untouched,
)
from tests.db.test_broker_db import MINUTE, MODELO, SECOND, Mesa, Operativa
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_intenciones_db import Connect
from tests.db.test_resultados import accepted, call, check, refused
from tests.db.test_riesgo_db import locked, one

pytestmark = pytest.mark.db

__all__ = ["conectados", "feed_partitions"]

FUNDING = "SELECT trading.book_funding(%s, %s)"
FIRST, LAST = ("99", "101"), ("98", "100.5")  # of the two minutes that touch T_k: 93.1 and 106.05


def index(conn: psycopg.Connection, symbol: str, minute: datetime, ends: tuple[str, str]) -> Any:
    """A candle of the index, recovered: when it was recorded."""
    create_partitions(conn, minute.date(), minute.date())
    return call(
        conn,
        "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low, close,"
        " state, evidence, samples) VALUES ('index', 'FUTURES', %s, %s, 100, %s, %s, 100,"
        " 'cerrada_propia', 'reconstruida_classic', 60) RETURNING recorded_at",
        *(symbol, minute, ends[1], ends[0]),
    )


def next_minute(desk: Desk, ahead: int) -> datetime:
    """The next whole minute, at least so many seconds ahead: the candles of the index are of whole
    minutes, and a T_k is one."""
    return (desk.now() + ahead * SECOND).replace(second=0, microsecond=0) + MINUTE


class SinSuMark:
    """A T_k of a position whose mark never came, and what is known around it."""

    def __init__(self, conn: psycopg.Connection, direction: int = 1, rate: str = "0.0001") -> None:
        self.desk = desk = Desk(conn)
        self.symbol = future_symbol()
        future_metadata(desk, self.symbol)
        self.position = desk.position(self.symbol, direction)
        paga = direction * D(rate) > 0
        self.value, self.other = ("106.05", "93.1") if paga else ("93.1", "106.05")
        self.rate = rate
        self.paid = str(direction * D(rate) * 3 * D(self.value)) if D(rate) else None

    def comes(self, at: datetime) -> None:
        self.due = Settled(self.desk, self.symbol, self.rate, self.value, at, announced=False)

    def candles(self) -> datetime:
        first = index(self.desk.conn, self.symbol, self.due.at - MINUTE, FIRST)
        return max(first, index(self.desk.conn, self.symbol, self.due.at, LAST))

    def passes(self, late: timedelta = SECOND) -> datetime:
        """A mark of another instant: when it was received."""
        return self.desk.observed(self.symbol, marks=(self.due.at + late,))

    def request(self, batch: int | None, rate_at: datetime, *known: datetime) -> dict[str, Any]:
        """With the cut of the step; ``known``: when the channel passed, and when the last candle
        was recorded."""
        data = self.due.request(self.position, self.paid, rate_at, max(known))[0]
        data["mark"] |= {"supposed": "index_5", "passed_at": moment(known[0])}
        data["evidence"] = self.desk.evidence(self.position, lote=batch)
        return data


KINDS = ((1, "0.0001"), (-1, "0.0001"), (1, "-0.0001"), (1, "0"))
OTHERS = ("cut", "supuesto", "verdad")


@pytest.fixture(scope="module")
def cases(connect: Connect, feed_partitions: None) -> Iterator[dict[Any, SinSuMark]]:
    """All of them wait for the same T_k, each with its account."""
    with connect("postgres") as conn:
        made: dict[Any, SinSuMark] = {kind: SinSuMark(conn, *kind) for kind in KINDS}
        made |= {name: SinSuMark(conn) for name in OTHERS}
        at = next_minute(made["cut"].desk, 3)
        for case in made.values():
            case.desk.announce(case.symbol, at, at - MINUTE)
        for case in made.values():
            case.comes(at)
        yield made


@pytest.mark.parametrize("kind", KINDS)
def test_a_mark_that_never_came_is_supposed_from_the_index(
    cases: dict[Any, SinSuMark], kind: tuple[int, str]
) -> None:
    case, rate = cases[kind], kind[1]
    desk, now = case.desk, cases[kind].desk.now()
    before, passed = case.passes(-SECOND), case.passes()

    def deny(data: dict[str, Any], what: str, why: str) -> None:
        untouched(desk, "R18", what, lambda: desk.send(FUNDING, data), why)

    cut = desk.batch()[0]
    deny(case.request(cut, now, passed), "without its rate", "the rate")
    rate_at = case.due.write_rate()
    deny(case.request(cut, rate_at, passed), "without the index", "the index around")
    first = index(desk.conn, case.symbol, case.due.at - MINUTE, FIRST)
    deny(case.request(desk.batch()[0], rate_at, passed, first), "one candle", "the index around")
    last = index(desk.conn, case.symbol, case.due.at, LAST)
    deny(case.request(cut, rate_at, passed, last), "candles after the cut", "the index around")
    cut = desk.batch()[0]
    later = case.passes(2 * SECOND)

    good = case.request(cut, rate_at, passed, last)
    for at, what in ((rate_at, "no mark received then"), (before, "a mark of before T_k"),
                     (later, "a mark after the cut")):  # fmt: skip
        deny(case.request(cut, rate_at, at, last), what, "no mark of")
    deny(changed(good, "mark.passed_at", None), "without what passed", "no mark of")
    deny(case.request(None, rate_at, passed, last), "without its cut", "there is no batch")
    deny(changed(good, "mark.value", case.other), "the best end", "supuesto")
    deny(changed(good, "mark.value", "100"), "a value within", "supuesto")
    deny(changed(good, "mark.available_at", moment(passed)), "before the index", "supuesto")
    deny(changed(good, "known_at", moment(rate_at + C)), "known too soon", "cronologia")
    deny(changed(good, "mark.supposed", "index_25"), "another supposition", "supposed")
    deny(changed(good, "mark.supposed", None), "as if it had come", "the mark of")

    view = accepted("R18", "a funding with the index", lambda: desk.send(FUNDING, good))
    check("R18", D(view["amount"]) == D(case.paid or 0), f"its amount: {view}")
    got = one(
        desk.conn,
        "SELECT supposed, mark, mark_available_at, rate FROM trading.funding_bookings"
        " WHERE position_id = %s",
        case.position,
    )
    check("R18", got == ("index_5", D(case.value), last, D(rate)), f"what is booked: {got}")


def test_the_true_mark_is_the_one_used_if_the_cut_has_it(cases: dict[Any, SinSuMark]) -> None:
    """The step reads up to a batch: the mark that a later one brings does not exist for it."""
    case = cases["cut"]
    desk = case.desk
    rate_at, last, passed = case.due.write_rate(), case.candles(), case.passes()
    cut = desk.batch()[0]
    case.due.write_mark()
    data = case.request(desk.batch()[0], rate_at, passed, last)
    untouched(desk, "R18", "with the true mark", lambda: desk.send(FUNDING, data), "mark_conocido")
    given = case.request(cut, rate_at, passed, last)
    accepted("R18", "a cut without it", lambda: desk.send(FUNDING, given))


@pytest.mark.parametrize("first", ["supuesto", "verdad"])
def test_only_one_of_the_two_is_booked(
    cases: dict[Any, SinSuMark], connect: Connect, first: str
) -> None:
    """Two brokers at once, one with the true mark and the other with the supposed one: the second
    waits for the account, and finds the T_k booked with another request."""
    case = cases[first]
    desk = case.desk
    rate_at, passed, last = case.due.write_rate(), case.passes(), case.candles()
    cut = desk.batch()[0]
    supposed = case.request(cut, rate_at, passed, last)
    true = case.due.request(case.position, case.paid, rate_at, case.due.write_mark())[0]
    one_, other = (supposed, true) if first == "supuesto" else (true, supposed)
    ended: list[Any] = []
    with connect("postgres") as mine, connect("postgres") as theirs:

        def run() -> None:
            try:
                ended.append(desk.send(FUNDING, other, theirs))
            except psycopg.Error as error:
                ended.append(error)

        with locked(mine, desk.paper, "broker"):
            accepted("R18", first, lambda: call(mine, FUNDING, desk.paper, Jsonb(one_)))
            thread = threading.Thread(target=run)
            thread.start()
            thread.join(0.5)
            check("R18", thread.is_alive(), f"the other one did not wait: {ended}")
        thread.join(10)
    said = [getattr(getattr(e, "diag", None), "message_primary", e) for e in ended]
    check("R18", said == ["conflicto_idempotencia"], f"the other one: {said}")
    booked = desk.conn.execute(
        "SELECT supposed FROM trading.funding_bookings WHERE position_id = %s", (case.position,)
    ).fetchall()
    want = [("index_5" if first == "supuesto" else None,)]
    check("R18", booked == want, f"what is booked: {booked}")
    refused("R18", "it again", lambda: desk.send(FUNDING, other), conflict=True)


# a whole life ------------------------------------------------------------------------------


class SinMark(Operativa):
    """A life with a T_k in its next minute, whose mark does not come."""

    def __init__(self, desk: Mesa, early: bool = False, c: timedelta = MODELO.c) -> None:
        super().__init__(desk, early=early)
        self.service = replace(self.service, modelo=replace(MODELO, c=c))
        self.enter()

    def comes(self, at: datetime) -> None:
        self.due = at
        self.settled = Settled(self.desk, self.symbol, at=at, announced=False)

    def candles(self) -> None:
        index(self.desk.conn, self.symbol, self.due - MINUTE, FIRST)
        index(self.desk.conn, self.symbol, self.due, LAST)

    def booked(self) -> list[tuple[Any, ...]]:
        return self.desk.conn.execute(
            "SELECT supposed, mark, amount FROM trading.funding_bookings WHERE position_id = %s",
            (self.position,),
        ).fetchall()

    def evidence(self, path: str) -> Any:
        return call(
            self.desk.conn,
            "SELECT e.evidence::jsonb #> %s FROM trading.sim_evidence e"
            " JOIN trading.sim_results r USING (result_id) WHERE r.position_id = %s"
            " ORDER BY e.revision DESC LIMIT 1",
            *(path, self.position),
        )


# Since when a supposed mark is known: the last of the two candles, or the first mark after T_k.
KNOWN = """
SELECT f.mark_available_at, greatest(
    (SELECT max(c.recorded_at) FROM market.candles c
     WHERE c.series = 'index' AND c.symbol = %(symbol)s),
    (SELECT min(m.recibido) FROM market.feed_marks m
     WHERE m.symbol = %(symbol)s
       AND m.kucoin_time::numeric > extract(epoch FROM f.funding_time) * 1000))
FROM trading.funding_bookings f
WHERE f.position_id = %(position)s AND f.supposed IS NOT NULL
"""
SUPPOSED = [("index_5", D("106.05"), D("0.031815"))]


def quiet(until: datetime, life: SinMark) -> None:
    """Nothing happens, and the channels never fall silent."""
    while life.desk.now() < until:
        life.feed(**life.quiet)
        after(life.desk.now() + 2 * SECOND)


@pytest.fixture(scope="module")
def lives(connect: Connect, conectados: None) -> Iterator[dict[str, SinMark]]:
    """Lives of an account each, that all have their T_k at once: the next minute comes for all."""
    with connect("postgres") as admin, connect("kbot_broker") as broker:
        first = SinMark(Mesa(admin, broker), early=True)
        names = ("tasa", "index", "canal", "dos", "pronto", "100", "120", "vela")
        made = {"fin": first} | {name: SinMark(Mesa(admin, broker)) for name in names}
        made["margen"] = SinMark(Mesa(admin, broker), c=2 * SECOND)
        at = next_minute(first.desk, 2)
        for life in made.values():
            life.desk.announce(life.symbol, at, at - MINUTE)
        quiet(at - 4 * SECOND, first)
        for life in made.values():
            life.comes(at)
        yield made


def test_a_life_waits_for_all_that_supposes_its_mark(lives: dict[str, SinMark]) -> None:
    for last in ("tasa", "index", "canal"):
        life = lives[last]
        given = {"tasa": life.settled.write_rate, "index": life.candles}
        for name, write in given.items():
            if name != last:
                write()
        # without a mark, the channel does not say that it went past T_k
        more = {"price": "100", "book": ("99.9", "100")} if last == "canal" else life.quiet
        for _ in range(2):
            life.feed(**more)
            check("R18", life.step().grupos == 0, f"booked without {last}")
        if last in given:
            given[last]()
        life.until("the funding", **life.quiet)
        check("R18", life.booked() == SUPPOSED, f"{last}: {life.booked()}")
        since_the_first(life, last)


def since_the_first(life: SinMark, what: str) -> None:
    who = {"symbol": life.symbol, "position": life.position}
    ((known, first),) = life.desk.conn.execute(KNOWN, who).fetchall()
    check("R18", known == first, f"{what}: known since {known}, and not since {first}")


def test_the_first_mark_after_it_says_that_the_channel_went_past(lives: dict[str, SinMark]) -> None:
    """The step reads more than one: the next T_k is seconds later, with its mark. The rate of the
    first one comes when both are known."""
    life = lives["dos"]
    then = life.due + 4 * SECOND
    life.desk.announce(life.symbol, then, life.due + SECOND)
    other = Settled(life.desk, life.symbol, rate="0", at=then, announced=False)
    other.write_rate()
    life.candles()
    for tau in (life.due + SECOND, then):
        life.feed(mark="100", tau=tau)
        check("R18", life.step().grupos == 0, "booked without its rate")
    life.settled.write_rate()
    life.until("the two fundings", groups=2, **life.quiet)
    check("R18", SUPPOSED[0] in life.booked(), f"{life.booked()}")
    since_the_first(life, "with two")


def test_a_true_mark_that_the_engine_does_not_see_yet(lives: dict[str, SinMark]) -> None:
    """The cut has it, and the engine sees it ``c`` later: until then nothing is booked, because
    the base would refuse the one supposed from the index."""
    life = lives["margen"]
    life.settled.write_rate()
    life.candles()
    quiet(life.desk.now() + 8 * SECOND, life)  # what supposes it is seen before the true one
    life.feed(mark="100", tau=life.due)
    try:
        done = life.step()
    except AssertionError as error:
        raise AssertionError(f"R18 | with the true mark in the cut: {error}") from error
    check("R18", done.grupos == 0 and life.booked() == [], f"{done}, {life.booked()}")
    life.until("the funding", **life.quiet)
    check("R18", life.booked() == [(None, D("100"), D("0.03"))], f"{life.booked()}")


def test_a_supposed_funding_that_competes_with_the_target(lives: dict[str, SinMark]) -> None:
    life = lives["pronto"]
    life.feed("111", "110")  # known before what the funding costs
    life.settled.write_rate()
    life.candles()
    end = life.until("the component", price="111", mark="110")
    check("R18", end.paso is not None and end.paso.linea.posicion.cerrada, f"{end}")
    check("R18", life.booked() == SUPPOSED, f"{life.booked()}")


def test_the_true_mark_comes_after_the_funding(lives: dict[str, SinMark]) -> None:
    """What is booked stays, and only a worse result is corrected; with the position open, the
    account waits blocked, because the two lines do not have the same margin."""
    for value, corrected in (("100", False), ("120", True)):
        life = lives[value]
        life.settled.write_rate()
        life.candles()
        life.until("the funding", **life.quiet)
        life.feed(mark=value, tau=life.due)
        open_ = life.step()
        check("R18", open_.grupos == 0 and life.booked() == SUPPOSED, f"{open_}, {life.booked()}")
        check("R18", life.evidence("{bloqueada}") is True, "it is not blocked with another margin")
        # what came goes with what was used, and only one out of the interval is told (§7.6.6)
        said = {"supuesto": "index_5", "instante": life.due.isoformat(), "usado": "106.05"}
        said |= {"valor": value, "confirma": not corrected}
        check("R20", life.evidence("{llegados}") == [said], f"{life.evidence('{llegados}')}")
        told = [x.dicho() for x in open_.desmentidos]
        check("R20", len(told) == corrected and open_.par == ("FUTURES", life.symbol), f"{told}")
        life.until("the target", price="111", mark="110")
        check("R18", life.evidence("{bloqueada}") is False, "blocked after its closing")
        check("R18", life.booked() == SUPPOSED, f"{life.booked()}")
        fixes = call(
            life.desk.conn,
            "SELECT count(*) FROM ledger.events e JOIN trading.sim_result_events s USING"
            " (event_id) JOIN trading.sim_results r USING (result_id) WHERE r.position_id = %s"
            " AND e.kind = 'correccion'",
            life.position,
        )
        check("R18", fixes == corrected, f"with {value}: {fixes} corrections")


def test_a_mark_out_of_the_index_of_its_minute(lives: dict[str, SinMark]) -> None:
    """The minute has no candle of the mark, and one of the mark comes 25 % away from its index
    (``index_25``): the step that sees it says so."""
    life = lives["vela"]
    life.candles()
    life.desk.conn.execute(
        "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
        " flow_state, messages, anomalies, sequence_breaks, reconnections)"
        " VALUES ('FUTURES', %s, 'mark-price', %s, 'S2', 0, 0, 0, 0)",
        (life.symbol, life.due),
    )
    out = ("index_25", life.due, D("125.626"))
    cases: list[tuple[str, list[Any]]] = [("125.625", []), ("125.626", [out])]
    for value, told in cases:
        life.feed(mark=value, tau=life.due + SECOND)
        life.feed(**life.quiet)
        said = [(x.supuesto, x.instante, x.valor) for x in life.step().desmentidos]
        check("R20", said == told, f"with {value}, it is told {said}")


def test_a_life_is_settled_with_the_index_until_its_end(
    lives: dict[str, SinMark], connect: Connect
) -> None:
    life = lives["fin"]
    life.settled.write_rate()
    life.candles()
    life.until("the funding", **life.quiet)
    name = f"funding:{life.due:%Y%m%dT%H%M%S}000000Z"
    said = life.evidence("{grupo,supuestos}")
    check("R18", said == [[name, "106.05"]], f"what it says of the funding: {said}")
    quiet(life.due + MINUTE + MODELO.delta, life)  # its target does not compete with it (§7.2.6)
    life.until("the target", price="111", mark="110")
    life.minutes()
    life.slots()
    life.feed("112", "110")
    life.step()
    judged = [row[1:] for row in life.judged()]
    want = [("cumple", "parcial", "no_aplica", "cumple", "acotada")]
    check("R18", judged == want, f"how it is judged: {judged}")
    rests = life.evidence("{final,supuestos}")
    check("R18", len(rests) == 1, f"it rests on {rests}")
    recorded = [
        row[0].isoformat()
        for row in life.desk.conn.execute(
            "SELECT recorded_at FROM market.candles WHERE series = 'index' AND symbol = %s"
            " ORDER BY open_time",
            (life.symbol,),
        )
    ]
    velas = [[*ends, at] for ends, at in zip((FIRST, LAST), recorded, strict=True)]
    want_ = {
        **{"supuesto": "index_5", "minuto": life.due.isoformat(), "registrada": recorded[1]},
        **{"vela": ["98", "101"], "intervalo": ["93.1", "106.05"], "velas": velas},
        "valor": "106.05",
    }
    check("R18", rests == [want_], f"its evidence says {rests}, and it is {want_}")
    check("R18", life.released(), "it goes on after its end")
    for near in ("93.1", "106.05"):  # one where it was supposed confirms it
        life.feed(mark=near, tau=life.due)
    what = ("index_5", life.due, "feed_marks")
    contradicha(
        connect, life.desk.conn, life.position, what, lambda: life.feed(mark="93", tau=life.due)
    )
