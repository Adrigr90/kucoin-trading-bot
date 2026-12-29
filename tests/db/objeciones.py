"""What the tests of the objections share (``02`` §7.6.6, R20): the archiver that looks at the
days, and what is kept of a result."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg

from tests.db.test_resultados import accepted, call, check

Connect = Callable[..., psycopg.Connection]
OBJECT = "SELECT market.object_results(%s)"
KEPT = """
SELECT o.supposed, o.moment, o.source, o.fact::jsonb
FROM trading.result_objections o JOIN trading.sim_results r USING (result_id)
WHERE r.position_id = %s
ORDER BY o.supposed, o.moment
"""


def mira(connect: Connect, days: Iterable[date] = ()) -> int:
    """The archiver looks at those days, or at yesterday and today: how many are new."""
    today = datetime.now(UTC).date()
    with connect("kbot_archive") as conn:
        found = 0
        for day in days or (today - timedelta(days=1), today):
            found += accepted("R20", f"the look at {day}", lambda d=day: call(conn, OBJECT, d))
    return found


def objeciones(conn: psycopg.Connection, position: str) -> list[tuple[Any, ...]]:
    return conn.execute(KEPT, (position,)).fetchall()


def contradicha(
    connect: Connect,
    conn: psycopg.Connection,
    position: str,
    expected: tuple[str, datetime, str],
    contradice: Callable[[], Any],
) -> None:
    """A life that ended as the engine ends them. What it rests on is read from its evidence: as it
    is, nothing objects to it; with the fact that says otherwise, that and nothing else."""
    mira(connect)
    check("R20", objeciones(conn, position) == [], "nothing contradicts it, and it is objected")
    contradice()
    mira(connect)
    found = [row[:3] for row in objeciones(conn, position)]
    check("R20", found == [expected], f"it is {expected}, and there is {found}")
