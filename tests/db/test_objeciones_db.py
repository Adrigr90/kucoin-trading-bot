"""The objections to a released life (``02`` §7.6.6, R20): what contradicts a datum that its result
rests on, whatever day it comes. The whole lives, whose evidence the engine writes, are in the tests
of each supposition (``contradicha``)."""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from kbot.archive import archiver
from tests.db.objeciones import OBJECT, Connect, mira, objeciones
from tests.db.test_alimento import (
    Batch,
    after,
    batch_after,
    just_before,
    old_partitions,
    refused,
    write,
)
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_alimento import ingest as ingest
from tests.db.test_asiento_db import future_symbol
from tests.db.test_resultados import accepted, call, check
from tests.db.test_riesgo_db import opened
from tests.db.test_silencios_db import MIN, SIGNS, Mundo, ns
from tests.db.test_silencios_db import mundo as mundo

pytestmark = pytest.mark.db

SOURCES = {
    "vela": "candles",
    "ws": "ws_candles",
    "ws_tarde": "late_ws_candles",
    "tarde": "trading_seen_late",
    "mensajes": "data_quality_minute",
}
DIA = timedelta(days=1)
# What an objection must not move, of the account of the life.
CUENTA = """
SELECT (SELECT count(*) FROM ledger.events WHERE paper_account_id = %(paper)s),
    (SELECT count(*) FROM ops.halt_flags WHERE paper_account_id = %(paper)s),
    (SELECT count(*) FROM trading.sim_evidence JOIN trading.sim_results USING (result_id)
        WHERE paper_account_id = %(paper)s),
    (SELECT count(*) FROM trading.life_releases WHERE paper_account_id = %(paper)s),
    trading.is_half_settled(%(paper)s)
"""
ALERTS = """
SELECT payload::jsonb FROM ops.events
WHERE paper_account_id = %s AND kind = 'alerta' ORDER BY seq
"""


# The lives that a test made: what a look says of one of another test would be of nobody.
HECHAS: list[str] = []


@pytest.fixture(autouse=True)
def solo_las_suyas(admin: psycopg.Connection) -> Iterator[None]:
    """A look sees every released life. Those of a test go with it: a mutant that leaves one half
    written would make the next look fail, and the next mutant look caught."""
    yield
    with admin.transaction():
        admin.execute("SET LOCAL session_replication_role = replica")
        admin.execute("DELETE FROM trading.life_releases WHERE position_id = ANY(%s)", (HECHAS,))
    HECHAS.clear()


def rests(kind: str, moment: datetime, **more: Any) -> dict[str, Any]:
    """A supposition as the evidence says it (``cierre.supuesto``)."""
    return {"supuesto": kind, "minuto": moment.isoformat(), "registrada": "x"} | more


class Soltada:
    """A released life, with what each revision of the evidence of its result rests on."""

    def __init__(
        self,
        conn: psycopg.Connection,
        symbol: str,
        *revisions: list[dict[str, Any]],
        market: str = "FUTURES",
        released: bool = True,
    ) -> None:
        self.conn, self.symbol, self.paper = conn, symbol, opened(conn)
        self.position = f"p{uuid.uuid4().hex}"
        HECHAS.append(self.position)
        life, self.result = str(uuid.uuid4()), str(uuid.uuid4())
        with conn.transaction():
            conn.execute("SET LOCAL session_replication_role = replica")
            conn.execute(
                "INSERT INTO trading.risk_reservations (reservation_id, intent_id,"
                " paper_account_id, position_id, market, symbol, family, strategy_version,"
                " parameter_seq, direction, quantity, exposure, stop, planned_risk, cash_reserved,"
                " expires_at, event_id) VALUES (%s, %s, %s, %s, %s, %s, 'f', 'v', 1, 1, 1, 1, 1, 1,"
                " 1, now(), %s)",
                (life, life, self.paper, self.position, market, symbol, life),
            )
            conn.execute(
                "INSERT INTO trading.sim_results (result_id, paper_account_id, class, position_id,"
                " market, request, request_sha256) VALUES (%s, %s, 'posicion', %s, %s, '{}', %s)",
                (self.result, self.paper, self.position, market.lower(), "0" * 64),
            )
            for k, supposed in enumerate(revisions, 1):
                text = json.dumps({"final": {"supuestos": supposed}})
                conn.execute(
                    "INSERT INTO trading.sim_evidence (result_id, revision, previous, evidence,"
                    " evidence_sha256, available_until) VALUES (%s, %s, %s, %s, %s, now())",
                    (
                        self.result,
                        k,
                        k - 1 or None,
                        text,
                        hashlib.sha256(text.encode()).hexdigest(),
                    ),
                )
            if released:
                conn.execute(
                    "INSERT INTO trading.life_releases (reservation_id, paper_account_id,"
                    " position_id, interest_low, result_id, classification_seq, released_at)"
                    " VALUES (%s, %s, %s, -(SELECT 1 + count(*) FROM trading.life_releases), %s, 1,"
                    " now())",
                    (life, self.paper, self.position, self.result),
                )

    def objected(self) -> list[tuple[Any, ...]]:
        return [row[:3] for row in objeciones(self.conn, self.position)]

    def account(self) -> tuple[Any, ...] | None:
        return self.conn.execute(CUENTA, {"paper": self.paper}).fetchone()

    def alerts(self) -> list[dict[str, Any]]:
        return [said for (said,) in self.conn.execute(ALERTS, (self.paper,))]


# a minute without trades --------------------------------------------------------------------


@pytest.mark.parametrize("sign", SIGNS)
def test_a_trade_in_a_minute_that_had_none(mundo: Mundo, connect: Connect, sign: str) -> None:
    """Each thing that says so, once: also of a declared minute. Not of the minute next to it, nor
    of another market."""
    conn, at = mundo.admin, mundo.minute
    said = [
        rests("lista_sin_saltos", at(1)), rests("minuto_vacio", at(3)),
        rests("lista_sin_saltos", at(5)),
    ]  # fmt: skip
    life, spot = (Soltada(conn, mundo.symbol, said, market=m) for m in ("FUTURES", "SPOT"))
    before = life.account()
    mundo.sign(sign, at(5), real=False)
    conn.execute(  # those of another channel are not of its trades
        "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
        " flow_state, messages, anomalies, sequence_breaks, reconnections)"
        " VALUES ('FUTURES', %s, 'mark-price', %s, 'S1', 60, 0, 0, 0)",
        (mundo.symbol, at(5)),
    )
    if sign == "vela":  # nor of one that comes after it
        candle = "SELECT count(*) FROM market.candles WHERE symbol = %s AND volume > 0"
        mundo.sign(sign, at(6))
        check("R20", call(conn, candle, mundo.symbol) == 1, "without the candle of another one")
    mira(connect)
    check("R20", life.objected() == [], f"{sign}, of the minute next to it: {life.objected()}")
    for k in (1, 3):
        mundo.sign(sign, at(k))
    mira(connect)
    source = SOURCES.get(sign, "feed_trades")
    want = [("lista_sin_saltos", at(1), source), ("minuto_vacio", at(3), source)]
    check("R20", life.objected() == want, f"{sign}: {life.objected()}")
    kept = objeciones(conn, life.position)
    facts = [row[3] for row in kept]
    whole = all(f.get("symbol") == mundo.symbol for f in facts)
    check("R20", whole, f"not the fact whole: {facts}")
    alerts = life.alerts()
    check("R20", [a["hecho"] for a in alerts] == facts, f"{sign}: its alerts are {alerts}")
    check("R20", {a["motivo"] for a in alerts} == {"resultado_objetado"}, f"{alerts}")
    check("R20", {a["resultado"] for a in alerts} == {life.result}, f"{alerts}")
    mira(connect)  # the same again
    check("R20", objeciones(conn, life.position) == kept, f"{sign}, looked at again: it changed")
    check("R20", len(life.alerts()) == 2, f"{sign}, looked at again: it alerts again")
    check("R20", life.account() == before, f"{sign}: {life.account()}, and it was {before}")
    check("R20", spot.objected() == [], f"{sign}, of the other market: {spot.objected()}")


def test_only_the_first_fact_is_kept(mundo: Mundo, connect: Connect) -> None:
    """Of those that a look finds, the one that was known first."""
    life = Soltada(mundo.admin, mundo.symbol, [rests("minuto_vacio", mundo.minute(3))])
    mundo.sign("tarde", mundo.minute(3))
    b = batch_after(mundo.admin, datetime.now(UTC))
    t, stamp = just_before(b), str(ns(mundo.minute(3)))
    b.trades = [
        (t, "FUTURES", mundo.symbol, stamp, "7", price, "1", "buy") for price in ("100", "101")
    ]
    b.trades[1] = (t + timedelta(milliseconds=9), *b.trades[1][1:])
    write(mundo.admin, b)
    after(b.hasta)
    mira(connect, (b.hasta.date(),))
    want = [("minuto_vacio", mundo.minute(3), "trading_seen_late")]
    check("R20", life.objected() == want, f"it is the first one, and it is {life.objected()}")


def test_only_what_the_last_evidence_of_a_released_life_rests_on(
    mundo: Mundo, connect: Connect
) -> None:
    """The steps of a life that goes on see the fact by themselves, and what an old revision
    supposed and the last one did not is of nobody."""
    one = [rests("lista_sin_saltos", mundo.minute(3))]
    alive = Soltada(mundo.admin, mundo.symbol, one, released=False)
    known = Soltada(mundo.admin, mundo.symbol, one, [])
    last = Soltada(mundo.admin, mundo.symbol, [], one)
    mundo.sign("tarde", mundo.minute(3))
    mira(connect)
    check("R20", alive.objected() == [], f"of a life that goes on: {alive.objected()}")
    check("R20", known.objected() == [], f"of a revision of before: {known.objected()}")
    check("R20", len(last.objected()) == 1, "nothing of the last revision")


# a mark that never came ---------------------------------------------------------------------

MARKS: dict[str, list[tuple[int, str, bool]]] = {
    # milliseconds from its instant, the mark that comes, and whether it contradicts it
    "index_25": [
        (0, "125", False), (59_999, "75", False), (30_000, "100", False), (-1, "1000", False),
        (60_000, "1", False), (0, "125.01", True), (59_999, "74.99", True),
    ],
    "index_5": [
        (0, "125", False), (0, "75", False), (0, "100", False), (-1, "1000", False),
        (1, "1", False), (0, "125.01", True), (0, "74.99", True),
    ],
}  # fmt: skip


def test_a_mark_out_of_the_interval_that_was_supposed(
    admin: psycopg.Connection, connect: Connect, feed_partitions: None
) -> None:
    """One that falls where it was supposed confirms it."""
    at = datetime.now(UTC).replace(second=0, microsecond=0) - 5 * MIN
    lives: list[tuple[Soltada, str, tuple[int, str, bool]]] = []
    rows = []
    for kind, cases in MARKS.items():
        for case in cases:
            symbol = future_symbol()
            said = rests(kind, at, intervalo=["75", "125.0"])
            lives.append((Soltada(admin, symbol, [said]), kind, case))
            rows.append((symbol, str(int(at.timestamp() * 1000) + case[0]), case[1]))
    b = batch_after(admin, datetime.now(UTC))
    b.marks = [(just_before(b), *row) for row in rows]
    write(admin, b)
    after(b.hasta)
    mira(connect)
    for life, kind, case in lives:
        want = [(kind, at, "feed_marks")] if case[2] else []
        check("R20", life.objected() == want, f"{kind}, {case}: {life.objected()}")


# a rate -------------------------------------------------------------------------------------


def test_a_settled_rate_that_is_not_the_declared_one(
    admin: psycopg.Connection, connect: Connect, feed_partitions: None
) -> None:
    at = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    cases = [
        ("liquidado", timedelta(0), "0.00020", False), ("previsto", timedelta(0), "0.0009", False),
        ("liquidado", timedelta(hours=1), "0.0009", False),
        ("liquidado", timedelta(0), "0.0009", True), ("liquidado", timedelta(0), "-0.0002", True),
    ]  # fmt: skip
    lives = []
    for kind, late, rate, _ in cases:
        life = Soltada(admin, future_symbol(), [rests("tasa", at, valor="0.0002")])
        admin.execute(
            "INSERT INTO market.funding_rates (market, symbol, kind, funding_time, observed_at,"
            " rate) VALUES ('FUTURES', %s, %s, %s, %s, %s)",
            (life.symbol, kind, at + late, at + late, rate),
        )
        lives.append(life)
    mira(connect)
    for life, case in zip(lives, cases, strict=True):
        want = [("tasa", at, "funding_rates")] if case[3] else []
        check("R20", life.objected() == want, f"{case}: {life.objected()}")


# the days -----------------------------------------------------------------------------------


def old_trade(conn: psycopg.Connection, symbol: str, received: datetime, minute: datetime) -> None:
    """A trade of that minute that the feed received that day, when it was."""
    b: Batch = batch_after(conn, datetime.now(UTC))
    b.trades = [(received, "FUTURES", symbol, str(ns(minute)), "7", "100", "1", "buy")]
    write(conn, b)


def test_a_day_is_never_pruned_without_looking_at_it(
    admin: psycopg.Connection, connect: Connect, feed_partitions: None
) -> None:
    """Nobody had looked at it: what it says is kept, whole, and the day goes."""
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0) - 40 * DIA
    old_partitions(admin, noon.date())
    old_partitions(admin, noon.date() + DIA)
    lives = [Soltada(admin, future_symbol(), [rests("minuto_vacio", noon)]) for _ in range(2)]
    for life, late in zip(lives, (timedelta(hours=1), DIA), strict=True):
        old_trade(admin, life.symbol, noon + late, noon)
    first, second = lives
    want = [("minuto_vacio", noon, "feed_trades")]
    with connect("kbot_archive") as conn:
        prune = "SELECT market.feed_prune_day(%s)"
        accepted("R20", "a day after them", lambda: call(conn, OBJECT, noon.date() + 2 * DIA))
        check("R20", not first.objected() and not second.objected(), "of a day of before")
        gone = accepted("R20", "its pruning", lambda: call(conn, prune, noon.date()))
        check("R20", gone == 4, f"{gone} partitions went")
        check("R20", first.objected() == want, f"it went without a look: {first.objected()}")
        check("R20", second.objected() == [], "of a day that was not looked at")
        kept = objeciones(admin, first.position)
        accepted("R20", "a look at a day that went", lambda: call(conn, OBJECT, noon.date()))
        check("R20", objeciones(admin, first.position) == kept, "it changed without its feed")
        # the daily pass of the archiver: first every day that is there, and then what is old
        today = datetime.now(UTC).date()
        check("R20", noon.date() + DIA in archiver.feed_days(conn), "a day that is there")
        found = accepted("R20", "all the days", lambda: archiver.object_results(conn, today))
        check("R20", found >= 1 and second.objected() == want, f"{found}: {second.objected()}")
        dropped, _ = accepted("R20", "the old ones", lambda: archiver.prune_feed(conn, today))
        check("R20", noon.date() + DIA in dropped, f"it stays: {dropped}")
        check("R20", all(day < today - 14 * DIA for day in dropped), f"it went: {dropped}")
        check("R20", noon.date() not in archiver.feed_days(conn), "it is still there")
    alerts = [len(life.alerts()) for life in lives]
    check("R20", alerts == [1, 1], f"their alerts: {alerts}")


def test_two_archivers_at_once(mundo: Mundo, connect: Connect) -> None:
    """The second one waits for the first, and has nothing left to say."""
    life = Soltada(mundo.admin, mundo.symbol, [rests("lista_sin_saltos", mundo.minute(3))])
    mundo.sign("tarde", mundo.minute(3))
    today = datetime.now(UTC).date()
    said: list[Any] = []

    def second() -> None:
        with connect("kbot_archive") as conn:
            try:
                said.append(call(conn, OBJECT, today))
            except psycopg.Error as error:
                said.append(f"{type(error).__name__}: {error}")

    with connect("kbot_archive", autocommit=False) as conn:
        found = call(conn, OBJECT, today)
        check("R20", found >= 1, f"the first one finds {found}")
        other = threading.Thread(target=second)
        other.start()
        other.join(1.5)
        waits = other.is_alive()
        conn.commit()
        other.join(10)
    check("R20", waits, f"it did not wait: {said}")
    check("R20", said == [0], f"the second one: {said}")
    check("R20", len(life.objected()) == 1 and len(life.alerts()) == 1, "twice, or never")


def test_who_looks_and_how(admin: psycopg.Connection, connect: Connect) -> None:
    today = datetime.now(UTC).date()
    with connect("kbot_archive", autocommit=False) as conn:
        for level in ("REPEATABLE READ", "SERIALIZABLE"):
            conn.execute(f"SET TRANSACTION ISOLATION LEVEL {level}")
            refused("R20", level, lambda: call(conn, OBJECT, today), "READ COMMITTED")
            conn.rollback()
        refused("R20", "without a day", lambda: call(conn, OBJECT, None), "needs a day")
        conn.rollback()
    for role in ("kbot_ingest", "kbot_risk", "kbot_broker", "kbot_watchdog"):
        with connect(role) as conn:
            for name in ("object_results", "feed_prune_day"):
                call_it = f"SELECT market.{name}(%s)"
                refused("R20", f"{role}, {name}", lambda s=call_it: call(conn, s, today), "denied")
    with connect("kbot_archive") as conn:
        refused("R20", "by hand", lambda: call(conn, "TABLE trading.result_objections"), "denied")
    life = Soltada(admin, future_symbol(), [])
    admin.execute(
        "INSERT INTO trading.result_objections VALUES (%s, 'tasa', now(), 'x', '{}', now())",
        (life.result,),
    )
    for sql in ("UPDATE trading.result_objections SET fact = ''", "DELETE FROM"
                " trading.result_objections", "TRUNCATE trading.result_objections"):  # fmt: skip
        refused("R20", sql, lambda s=sql: admin.execute(s), "")
