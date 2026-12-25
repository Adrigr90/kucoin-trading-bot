"""The consumer of the events and what the broker consumes (02 §7.5.10 and §7.5.18), in the
PostgreSQL of the CI: rule R16."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import psycopg
import pytest

from kbot.capa import consumo, eventos
from kbot.capa.eventos import Definitivo, Evento
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import BRIDGE, Desk, evaluation, future_symbol
from tests.db.test_asiento_db import desk as desk
from tests.db.test_resultados import call, check
from tests.db.test_riesgo_db import broker, consumer, emit, results

pytestmark = pytest.mark.db


@pytest.fixture
def seen(admin: psycopg.Connection) -> Iterator[str]:
    """A table where the effects of the test are written, gone with it: it is of the administrator,
    and nothing of ``ops`` may be."""
    name = consumer().replace("-", "_")
    admin.execute(f"CREATE TABLE ops.{name} (event_id uuid PRIMARY KEY)")
    yield name
    admin.execute(f"DROP TABLE ops.{name}")


def effect(seen: str) -> Callable[[psycopg.Connection, Evento], None]:
    def do(conn: psycopg.Connection, evento: Evento) -> None:
        conn.execute(f"INSERT INTO ops.{seen} VALUES (%s)", (evento.event_id,))

    return do


def done(conn: psycopg.Connection, seen: str) -> int:
    return int(call(conn, f"SELECT count(*) FROM ops.{seen}"))


def test_an_effect_and_the_end_of_its_event_are_one(admin: psycopg.Connection, seen: str) -> None:
    to = consumer()
    first, second = emit(admin, to, payload='{"n":1}'), emit(admin, to)
    found = eventos.atender(admin, to, "run", effect(seen))
    check("R16", [e.event_id for e in found] == [str(first), str(second)], f"{found}")
    check("R16", found[0].payload == {"n": 1} and found[0].attempt == 1, f"{found[0]}")
    check("R16", results(admin, first) == [(1, "completado")] and done(admin, seen) == 2, "once")
    check("R16", eventos.atender(admin, to, "run", effect(seen)) == (), "done again")


def test_one_that_fails_leaves_nothing_and_does_not_stop_the_others(
    admin: psycopg.Connection, seen: str
) -> None:
    to = consumer()
    bad, never, good = emit(admin, to), emit(admin, to), emit(admin, to)

    def do(conn: psycopg.Connection, evento: Evento) -> None:
        effect(seen)(conn, evento)
        if evento.event_id == str(bad):
            conn.execute("SELECT 1 / 0")
        if evento.event_id == str(never):
            raise Definitivo("nobody can")

    found = eventos.atender(admin, to, "run", do)
    check("R16", [e.event_id for e in found] == [str(good)], f"{found}")
    check("R16", done(admin, seen) == 1, "the effect of a failed attempt stays")
    ends = [results(admin, e) for e in (bad, never)]
    check("R16", ends == [[(1, "reintentable")], [(1, "fallido")]], f"their ends: {ends}")
    check("R16", eventos.atender(admin, to, "run", effect(seen)) == (), "it does not wait")


def test_an_attempt_without_its_lease_does_nothing(admin: psycopg.Connection, seen: str) -> None:
    to = consumer()
    event = emit(admin, to)

    def late(conn: psycopg.Connection, evento: Evento) -> None:
        effect(seen)(conn, evento)
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute(
            "UPDATE ops.event_claims SET claimed_at = now() - interval '31 seconds',"
            " lease_until = now() - interval '1 second' WHERE event_id = %s",
            (event,),
        )

    check("R16", eventos.atender(admin, to, "run", late) == (), "it says that it did it")
    check("R16", done(admin, seen) == 0, "its effect stays")
    check("R16", results(admin, event) == [], "it writes the end of an attempt that is not its own")


def test_the_broker_consumes_each_life_in_order_and_its_ways_out_first(desk: Desk) -> None:
    position = desk.position()
    entry = desk.entry(future_symbol())
    first, then = desk.tighten(position, "96"), desk.tighten(position, "97")
    desk.send(BRIDGE, evaluation(desk, entry, first, then), kind="riesgo")
    ids: Callable[..., tuple[Any, ...]] = lambda *i: tuple(x["intent_id"] for x in i)  # noqa: E731

    def pending() -> tuple[str, ...]:
        return consumo.pendientes(desk.conn, desk.paper)

    check("R16", pending() == (), "nothing is decided yet")
    desk.allowed(then)
    check("R16", pending() == (), "one that waits for the previous one")
    desk.allowed(first)
    desk.cover(entry)
    desk.allowed(entry)
    check("R16", pending() == ids(first, then, entry), f"{pending()}")
    latency = timedelta(microseconds=desk.latency)
    broker(desk.conn, desk.paper)
    for intent_id in pending():
        view = consumo.consumir(desk.conn, desk.paper, intent_id, latency)
        again = consumo.consumir(desk.conn, desk.paper, intent_id, latency)
        check("R16", view["consumption"]["outcome"] == "consumida", f"{view}")
        check("R16", again == view, "a second consumption is another one")
    check("R16", pending() == (), "something is consumed twice")
