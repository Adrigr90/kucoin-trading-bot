"""The minutes without trades that a list shows, in PostgreSQL (02 §7.6.4; F5-E3e): what the base
accepts of the recorder, what it finds still to credit, and what a cut says of it. The rule, as
"G5 | what failed", is of 02 §7.6.7. The list itself is in
``tests/unit/ingest/test_silencios.py``."""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.acreditados import acreditados, creditos
from kbot.capa.alimento import Corte, Lectura
from kbot.core.clock import SystemClock
from kbot.ingest.alimento_db import POR_ACREDITAR
from kbot.ingest.service import Recorder
from kbot.ingest.silencios import INTERPRETE, Dice, Minuto, Prueba, Publica, Silencios, juzgar
from kbot.ingest.sinks import DatabaseSink
from kbot.kucoin.ratelimit import RestRateLimiter
from kbot.sim.marca import Acreditado
from tests.db.conftest import create_partitions
from tests.db.test_alimento import Batch, after, interest, now_batch, write
from tests.db.test_asiento_db import future_symbol
from tests.db.test_resultados import accepted, call, check, refused

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
MIN = timedelta(minutes=1)
SEC = timedelta(seconds=1)
RECORD = "SELECT market.record_quiet(%s)"
KEPT = "SELECT count(*) FROM market.{} WHERE symbol = %s"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def ns(moment: datetime) -> int:
    return (moment - EPOCH) // timedelta(microseconds=1) * 1000


def body(trades: list[Publica], market: str = "FUTURES", **more: Any) -> str:
    listed = [
        {"sequence": t.secuencia, "tradeId": str(t.secuencia), "ts": t.ts, "size": "4"}
        for t in trades
    ]
    return json.dumps({"code": "200000", "data": {"tradeType": market, "list": listed}} | more)


@dataclass
class Mundo:
    """A contract that is covered from its ``start``, twelve minutes ago, and its batches."""

    admin: psycopg.Connection
    ingest: psycopg.Connection
    symbol: str
    start: datetime
    interest: int

    def minute(self, k: int) -> datetime:
        return self.start + k * MIN

    def trades(self, *seconds: float) -> list[Publica]:
        """Trades at those seconds from the start."""
        return [
            Publica(ns(self.start + timedelta(seconds=s)), 1000 + k)
            for k, s in enumerate(sorted(seconds))
        ]

    def batch(self, **rows: Any) -> Corte:
        b: Batch = now_batch(self.admin, **rows)
        batch_id = write(self.admin, b)
        after(b.hasta)  # what comes now is recorded after its mark
        return Corte(batch_id, b.hasta)

    def proof(self, trades: list[Publica], *minutes: int, **more: Any) -> Prueba:
        """What the recorder would have of a list that credited those minutes: the trades around
        each, also with others in it."""
        shown = []
        for k in minutes:
            first = ns(self.minute(k))
            before = max((t for t in trades if t.ts < first), default=Publica(0, 0))
            last = min((t for t in trades if t.ts >= first + 60 * 10**9), default=Publica(0, 0))
            shown.append((self.minute(k), before, last))
        now = call(self.admin, "SELECT clock_timestamp()")
        given = {
            "market": "FUTURES",
            "symbol": self.symbol,
            "pedida": now - 2 * SEC,
            "recibida": now - SEC,
            "texto": body(trades),
            "minutos": tuple(shown),
        }
        return Prueba(**(given | more))

    def record(self, proof: Prueba) -> dict[str, str]:
        said: dict[str, str] = accepted(
            "G5", "a good list", lambda: DatabaseSink(self.ingest).record_quiet(proof)
        )
        return said

    def kept(self) -> tuple[int, int]:
        """How many lists and how many minutes of the contract."""
        return tuple(  # type: ignore[return-value]
            call(self.admin, KEPT.format(table), self.symbol)
            for table in ("quiet_lists", "quiet_minutes")
        )

    def flow(self, minute: datetime, messages: int = 0, state: str = "S1") -> None:
        self.admin.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES ('FUTURES', %s, 'trade', %s, %s, %s, 0, 0, 0)",
            (self.symbol, minute, state, messages),
        )

    def candle(self, minute: datetime, volume: int) -> None:
        self.admin.execute(
            "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low, close,"
            " volume, turnover, state, evidence, flow_channel, flow_state) VALUES ('last',"
            " 'FUTURES', %s, %s, 100, 100, 100, 100, %s, %s, 'cerrada_rest',"
            " 'vela_rest_suficiente', 'trade', 'S2')",
            (self.symbol, minute, volume, volume),
        )

    def sign(self, kind: str, minute: datetime, real: bool = True) -> None:
        """A sign of a trade in that minute, or one that looks like it and is not: of the minute
        next to it, or without any volume."""
        moment = minute if real else minute + MIN
        stamp = moment + (59 * SEC if real else timedelta(0))
        if kind in ("atrasada", *PREVIAS):
            at = now_batch(self.admin).hasta - timedelta(milliseconds=300)
            if kind in PREVIAS:  # "atrasada" is one of more than five minutes after its time
                at = min(at, minute + PREVIAS[kind] * MIN)
            row = (at, "FUTURES", self.symbol, str(ns(stamp)), "77", "100", "1", "buy")
            self.batch(trades=[row])
            return
        if kind == "mensajes":
            self.flow(minute, messages=int(real))
        elif kind == "vela":
            self.flow(minute, state="S2")
            self.candle(minute, volume=int(real))
        elif kind == "ws":
            self.flow(minute)
            self.admin.execute(
                "INSERT INTO market.ws_candles (market, symbol, open_time, open, high, low, close,"
                " volume, turnover, published_at, traded) VALUES ('FUTURES', %s, %s, 100, 100, 100,"
                " 100, 0, 0, %s, %s)",
                (self.symbol, minute, minute + MIN, real),
            )
        elif kind == "ws_tarde":
            self.flow(minute)
            self.admin.execute(
                "INSERT INTO market.late_ws_candles (market, symbol, open_time, published_at, open,"
                " high, low, close, volume, turnover, received_at, latest) VALUES ('FUTURES', %s,"
                " %s, %s, 100, 100, 100, 100, %s, 0, now(), true)",
                (self.symbol, minute, minute + MIN, int(real)),
            )
        elif kind == "tarde":
            self.flow(minute)
            if not real:
                self.flow(moment)
            self.admin.execute(
                "INSERT INTO market.trading_seen_late (market, symbol, minute_start, received_at)"
                " VALUES ('FUTURES', %s, %s, now())",
                (self.symbol, moment),
            )
        else:
            raise AssertionError(kind)


# The trades received before the first cut and written after it, by the minutes from their time to
# their reception by the clock of KuCoin: only their batch says that the cut did not know them.
PREVIAS = {"alimento": 3, "atrasada_previa": 7, "adelantada": -9}
SIGNS = (*PREVIAS, "atrasada", "vela", "ws", "ws_tarde", "tarde", "mensajes")


@pytest.fixture
def mundo(admin: psycopg.Connection, connect: Connect) -> Iterator[Mundo]:
    with connect("kbot_archive") as conn:
        conn.execute("SELECT market.feed_prepare_partitions()")
    now = call(admin, "SELECT clock_timestamp()")
    create_partitions(admin, (now - timedelta(days=3)).date(), now.date())
    symbol = future_symbol()
    start = now.replace(second=0, microsecond=0) - 12 * MIN
    row = interest(admin, "silencios", True, symbol)
    with connect("kbot_ingest") as ingest:
        world = Mundo(admin, ingest, symbol, start, row)
        world.batch(coverage=[("FUTURES", symbol, "abierta", row, start, None, None)])
        yield world
    interest(admin, "silencios", False, symbol)


# What it writes ---------------------------------------------------------------------------------


def test_a_list_credits_the_minutes_that_it_shows(mundo: Mundo) -> None:
    trades = mundo.trades(30, 200, 250)  # the minutes 1, 2 and, before the last ones, none
    proof = mundo.proof(trades, 1, 2)
    said = mundo.record(proof)
    expected = {mundo.minute(k).isoformat(): "acreditado" for k in (1, 2)}
    check("G5", said == expected, f"it says {said}")
    check("G5", mundo.kept() == (1, 2), f"lists and minutes: {mundo.kept()}")
    row = mundo.admin.execute(
        "SELECT l.requested_at, l.received_at, l.body, l.body_sha256 FROM market.quiet_lists l"
        " WHERE l.symbol = %s",
        (mundo.symbol,),
    ).fetchone()
    sha = hashlib.sha256(proof.texto.encode()).hexdigest()
    check("G5", row == (proof.pedida, proof.recibida, proof.texto, sha), f"the list: {row}")
    found = mundo.admin.execute(
        "SELECT q.minute, q.received_at, q.before_sequence, q.before_time, q.after_sequence,"
        " q.after_time, q.interpreter, q.batch_id FROM market.quiet_minutes q"
        " WHERE q.symbol = %s ORDER BY q.minute",
        (mundo.symbol,),
    ).fetchall()
    last = call(mundo.admin, "SELECT max(batch_id) FROM market.feed_batches")
    around = ("1000", trades[0].ts, "1001", trades[1].ts, INTERPRETE, last)
    expected_rows = [(mundo.minute(k), proof.recibida, *around) for k in (1, 2)]
    check("G5", found == expected_rows, f"the minutes: {found}")

    again = mundo.record(proof)  # its answer was lost
    check("G5", set(again.values()) == {"ya"}, f"again: {again}")
    check("G5", mundo.kept() == (1, 2), f"twice: {mundo.kept()}")


def test_the_base_and_the_recorder_read_a_list_alike(mundo: Mundo) -> None:
    """Of random lists, with trades at the very borders of the minutes: the base takes a minute if
    and only if the recorder credits it, with the same trades around it."""
    chance = random.Random(20261226)
    seen = {True: 0, False: 0}
    for _ in range(80):
        borders = [60 * chance.randint(0, 6) + chance.choice((-1e-6, 0, 1e-6)) for _ in range(3)]
        anywhere = [chance.uniform(0, 360) for _ in range(chance.randint(0, 3))]
        picked = sorted({max(0.0, s) for s in borders + anywhere})
        trades = mundo.trades(*picked)
        chance.shuffle(trades)
        for k in range(1, 6):
            good = juzgar(trades, mundo.minute(k)).dice is Dice.ACREDITA
            proof = mundo.proof(trades, k)
            seen[good] += 1
            with mundo.ingest.transaction(force_rollback=True):
                what = f"minute {k} of {picked}"
                if good:
                    said = mundo.record(proof)
                    check("G5", set(said.values()) == {"acreditado"}, f"{what}: {said}")
                else:
                    refused("G5", what, lambda p=proof: send(mundo, p.pedido()), because="show")
    check("G5", min(seen.values()) > 40, f"it does not try both: {seen}")


def send(mundo: Mundo, request: dict[str, Any]) -> Any:
    with mundo.ingest.transaction():
        return call(mundo.ingest, RECORD, Jsonb(request))


def test_what_the_list_does_not_hold_up_is_refused(mundo: Mundo) -> None:
    """Whole: neither its other minutes nor its list are kept."""
    trades = mundo.trades(30, 45, 200, 250)
    good = mundo.proof(trades, 1, 2).pedido()
    minute = good["minutes"][0]

    def with_minute(**changed: Any) -> dict[str, Any]:
        return {"minutes": [good["minutes"][1], minute | changed]}

    def listed(*bad: Any) -> dict[str, Any]:
        content = json.loads(good["body"])
        content["data"]["list"] += bad
        return {"body": json.dumps(content)}

    half = {"body": listed({"sequence": 5, "ts": "@"})["body"].replace('"@"', f"{trades[0].ts}.5")}
    asked = datetime.fromisoformat(good["requested_at"])
    cases: tuple[tuple[str, dict[str, Any], str], ...] = (
        ("the minute of a trade", with_minute(minute=mundo.minute(3).isoformat()), "show"),
        ("one with nothing before", with_minute(minute=mundo.minute(-1).isoformat()), "show"),
        ("one with nothing after", with_minute(minute=mundo.minute(5).isoformat()), "show"),
        ("another trade before", with_minute(before="1000"), "show"),
        ("another trade after", with_minute(after="1003"), "show"),
        ("without who is around", with_minute(before=None), "show"),
        ("not a minute", with_minute(minute=(mundo.minute(1) + SEC).isoformat()), "violates"),
        ("asked for before its end", {"requested_at": mundo.minute(2).isoformat()}, "show"),
        ("received before it", {"received_at": (asked - SEC).isoformat()}, "asked for"),
        ("received later than now", {"received_at": (asked + MIN).isoformat()}, "asked for"),
        ("without its hour", {"requested_at": None}, "asked for"),
        ("an error of KuCoin", {"body": body(trades, code="400100")}, "not a list"),
        ("of the other market", {"body": body(trades, "SPOT")}, "not a list"),
        ("without a list", {"body": body(trades, data={"tradeType": "FUTURES"})}, "not a list"),
        ("a trade without time", listed({"sequence": 5}), "no time"),
        ("a trade without sequence", listed({"ts": trades[0].ts}), "no time"),
        ("a time in a text", listed({"sequence": 5, "ts": str(trades[0].ts)}), "no time"),
        ("a time of half a nanosecond", half, "no time"),
        ("a contract without coverage", {"symbol": future_symbol()}, "not covered"),
        ("without its reader", {"interpreter": None}, "null value"),
    )
    for what, changed, because in cases:
        refused("G5", what, lambda c=changed: send(mundo, good | c), because=because)
        check("G5", mundo.kept() == (0, 0), f"{what}: something is kept: {mundo.kept()}")
    said = accepted("G5", "the good one", lambda: send(mundo, good))
    check("G5", set(said.values()) == {"acreditado"}, f"the good one: {said}")


def test_only_what_is_covered(mundo: Mundo) -> None:
    """From the minute in which its coverage begins to the one in which it ends, both included."""
    interest(mundo.admin, "silencios", False, mundo.symbol)
    end = mundo.minute(3) + 20 * SEC
    mundo.batch(coverage=[("FUTURES", mundo.symbol, "cerrada", mundo.interest, None, end, None)])
    trades = mundo.trades(-90, 500)
    for k, good in ((-1, False), (0, True), (3, True), (4, False)):
        proof = mundo.proof(trades, k)
        if good:
            check("G5", set(mundo.record(proof).values()) == {"acreditado"}, f"minute {k}")
        else:
            refused("G5", f"{k}", lambda p=proof: send(mundo, p.pedido()), because="not covered")


@pytest.mark.parametrize("kind", SIGNS)
def test_what_came_by_another_way_wins_over_the_list(mundo: Mundo, kind: str) -> None:
    """A trade of the minute that the list does not have: it is the supposition that fails. What
    only looks like one changes nothing."""
    mundo.sign(kind, mundo.minute(4))
    mundo.sign(kind, mundo.minute(6), real=False)
    said = mundo.record(mundo.proof(mundo.trades(30, 600), 4, 5, 6))
    expected = {4: "con_operaciones", 5: "acreditado", 6: "acreditado"}
    whole = {mundo.minute(k).isoformat(): v for k, v in expected.items()}
    check("G5", said == whole, f"it says {said}")
    check("G5", mundo.kept() == (1, 2), f"kept: {mundo.kept()}")
    other = mundo.record(mundo.proof(mundo.trades(30, 600), 4))
    check("G5", set(other.values()) == {"con_operaciones"}, f"another list: {other}")
    check("G5", mundo.kept() == (1, 2), f"a list that credits nothing is kept: {mundo.kept()}")


# What a cut says --------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", SIGNS)
def test_a_cut_says_always_the_same(mundo: Mundo, connect: Connect, kind: str) -> None:
    """Not credited before its row, credited from it, and not from the first cut that knows of a
    trade. What each one said it goes on saying, with the role that asks for it."""
    m = mundo.minute(4)
    before = mundo.batch()
    mundo.record(mundo.proof(mundo.trades(30, 600), 4, 5))
    between = mundo.batch()
    mundo.sign(kind, m)
    mundo.sign(kind, mundo.minute(5), real=False)
    later = mundo.batch()
    pair = ("FUTURES", mundo.symbol)
    with connect("kbot_broker") as broker:

        def at(cut: Corte) -> dict[datetime, datetime]:
            return acreditados(Lectura(broker, cut, pair), mundo.minute(0), mundo.minute(11))

        for what in ("then", "again"):
            check("G5", at(before) == {}, f"{what}: credited before its row: {at(before)}")
            check("G5", set(at(between)) == {m, mundo.minute(5)}, f"{what}: {at(between)}")
            check("G5", set(at(later)) == {mundo.minute(5)}, f"{what}, undone: {at(later)}")
            # nor does it say what no reader of that cut could know yet
            for cut in (before, between):
                known = creditos(Lectura(broker, cut, pair), mundo.minute(0), mundo.minute(11))
                early = all(x.hasta is None and x.desde <= cut.hasta for x in known)
                check("G5", early or kind in PREVIAS, f"{what}: before it is known: {known}")
        known = at(between)[m]
        check("G5", before.hasta < known <= between.hasta, f"known at {known}")
        inside = acreditados(Lectura(broker, between, pair), m, m)
        check("G5", set(inside) == {m}, f"only what is asked for: {inside}")
        if kind in PREVIAS:  # received before the credit, and written after
            return
        (credit, plain) = creditos(Lectura(broker, later, pair), m, mundo.minute(5))
        check("G5", plain == Acreditado(mundo.minute(5), plain.desde), f"no trade: {plain}")
        for name, cut in (("before", before), ("between", between), ("later", later)):
            said, then = credit.vale(cut.hasta), m in at(cut)
            check("G5", said == then, f"{name}: what the last cut says of it: {credit}")


def test_it_stops_counting_with_the_first_trade(mundo: Mundo) -> None:
    """Of all that are known, by the same way or by two, and with its own instant."""
    mundo.record(mundo.proof(mundo.trades(30, 600), 4, 5, 6))
    mundo.sign("tarde", mundo.minute(4))
    row = ("FUTURES", mundo.symbol)
    now = now_batch(mundo.admin).hasta - timedelta(milliseconds=300)
    # of each minute, two: received within the minutes around it (5) and long after it (4 and 6)
    when = {4: now, 5: mundo.minute(8), 6: now}
    trades = [
        (
            at + k * SEC / 10,
            *row,
            str(ns(mundo.minute(m) + k * SEC)),
            str(10 * m + k),
            "9",
            "1",
            "buy",
        )
        for m, at in when.items()
        for k in (2, 1)
    ]
    cut = mundo.batch(trades=trades)
    found = creditos(Lectura(mundo.admin, cut, row), mundo.minute(0), mundo.minute(11))
    late = call(
        mundo.admin,
        "SELECT recorded_at FROM market.trading_seen_late WHERE symbol = %s",
        mundo.symbol,
    )
    ends = [x.hasta for x in found]
    check("G5", ends == [late, *(when[m] + SEC / 10 for m in (5, 6))], f"until {ends}")


# What it looks for ------------------------------------------------------------------------------


def test_the_minutes_still_to_credit(mundo: Mundo) -> None:
    """Those that nothing explains, and no other."""
    m = mundo.minute
    for k, kind in enumerate(("vela", "ws", "ws_tarde", "tarde", "mensajes")):
        mundo.sign(kind, m(k))
    mundo.flow(m(5), state="S2")
    mundo.candle(m(5), volume=0)  # a flat one: it has its candle
    mundo.flow(m(6))  # a flow without any message says nothing
    mundo.record(mundo.proof(mundo.trades(30, 600), 7))
    skip = frozenset({("FUTURES", mundo.symbol, m(8)), ("SPOT", mundo.symbol, m(9))})
    sink = DatabaseSink(mundo.ingest)

    def found(since: datetime, until: datetime, skip: frozenset[Minuto]) -> list[int]:
        rows = accepted("G5", "the look", lambda: sink.quiet_candidates(since, until, skip))
        return [(r[2] - mundo.start) // MIN for r in rows if r[1] == mundo.symbol]

    whole = found(m(-60), m(11), skip)
    check("G5", whole == [6, 9, 10], f"the minutes: {whole}")
    check("G5", found(m(-60), m(11), frozenset()) == [6, 8, 9, 10], "without those left out")
    check("G5", found(m(-60), m(10) + 59 * SEC, skip) == [6, 9], "one that has not ended")
    check("G5", found(m(9), m(11), skip) == [9, 10], "from another minute")


def test_the_look_goes_by_the_keys(admin: psycopg.Connection) -> None:
    """Without the statistics of the tables, as after a restore, it costs the same: PostgreSQL does
    not choose how to join them (with 40 contracts and 48 hours, a second and not a minute)."""
    since = datetime.now(UTC) - timedelta(hours=48)
    given = {
        "desde": since,
        "hasta": datetime.now(UTC),
        "markets": [],
        "symbols": [],
        "minutes": [],
    }
    rows = admin.execute("EXPLAIN " + POR_ACREDITAR, given).fetchall()
    joins = [row[0] for row in rows if "Anti Join" in row[0]]
    check("G5", len(rows) > 5 and joins == [], f"the plan joins: {joins}")


def test_the_edges_of_the_coverage(mundo: Mundo) -> None:
    """The minute in which it begins and the one in which it ends, not the one that begins as it
    ends, and once each one, with two interests at the same time."""
    other, before = (interest(mundo.admin, who, True, mundo.symbol) for who in ("otro", "antes"))
    begin, end = mundo.minute(-3) + 40 * SEC, mundo.minute(3) + 20 * SEC
    row = ("FUTURES", mundo.symbol)
    mundo.batch(
        coverage=[
            (*row, "abierta", other, begin, None, None),
            (*row, "abierta", before, begin - 5 * MIN, None, None),
        ]
    )
    for owner in ("silencios", "otro", "antes"):
        interest(mundo.admin, owner, False, mundo.symbol)
    mundo.batch(
        coverage=[
            (*row, "cerrada", mundo.interest, None, end, None),
            (*row, "cerrada", other, None, mundo.minute(1), None),
            (*row, "cerrada", before, None, mundo.minute(-6), None),
        ]
    )
    found = DatabaseSink(mundo.ingest).quiet_candidates(
        mundo.minute(-60), mundo.minute(11), frozenset()
    )
    ks = [(r[2] - mundo.start) // MIN for r in found if r[1] == mundo.symbol]
    check("G5", ks == [-8, -7, -3, -2, -1, 0, 1, 2, 3], f"the minutes: {ks}")


def test_the_recorder_credits_them_in_its_step(
    mundo: Mundo, test_client: Callable[..., Any]
) -> None:
    """From KuCoin's answer to what a cut says, in the connection of the batches."""
    trades = mundo.trades(-30, 90, 640)

    class Suyos(DatabaseSink):
        """Without the contracts that other tests left covered: each costs a request."""

        def quiet_candidates(self, *given: Any) -> list[Minuto]:
            return [k for k in super().quiet_candidates(*given) if k[1] == mundo.symbol]

    class Kucoin(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            known = request.url.params["symbol"] == mundo.symbol
            return httpx.Response(200, text=body(trades if known else []))

    async def go() -> None:
        rest = test_client(Kucoin(), RestRateLimiter())
        recorder = Recorder(Suyos(mundo.ingest), rest=rest)
        recorder._silencios = Silencios(rest, SystemClock(), 0)
        now = datetime.now(UTC)
        await recorder._quiet_minutes(now)
        task = recorder._silencios._tarea
        check("G5", task is not None, "it asks for nothing")
        assert task is not None
        await asyncio.wait_for(task, timeout=30)
        await recorder._quiet_minutes(now + SEC)

    asyncio.run(go())
    cut = mundo.batch()
    reading = Lectura(mundo.admin, cut, ("FUTURES", mundo.symbol))
    found = acreditados(reading, mundo.minute(-60), mundo.minute(60))
    ks = sorted((minute - mundo.start) // MIN for minute in found)
    check("G5", ks == [0, *range(2, 10)], f"credited: {ks}")
    check("G5", mundo.kept() == (1, 9), f"kept: {mundo.kept()}")


# Who ----------------------------------------------------------------------------------------------


def test_only_the_recorder_and_only_by_its_function(mundo: Mundo, connect: Connect) -> None:
    given = Jsonb(mundo.proof(mundo.trades(30, 200), 1).pedido())
    for role in ("kbot_broker", "kbot_risk", "kbot_watchdog", "kbot_strategy", "kbot_archive"):
        with connect(role) as conn:
            refused("G5", role, lambda c=conn: call(c, RECORD, given), because="denied")
    mundo.record(mundo.proof(mundo.trades(30, 200), 1))
    for table in ("quiet_lists", "quiet_minutes"):
        copy = f"INSERT INTO market.{table} SELECT * FROM market.{table}"
        refused("G5", copy, lambda s=copy: mundo.ingest.execute(s), because="denied")
        for what in (f"DELETE FROM market.{table}", f"UPDATE market.{table} SET symbol = 'X'"):
            refused("G5", what, lambda s=what: mundo.admin.execute(s), because="insert-only")
        what = f"TRUNCATE market.{table} CASCADE"
        refused("G5", what, lambda s=what: mundo.admin.execute(s), because="insert-only")
