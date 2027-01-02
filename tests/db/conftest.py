"""Connections to the ephemeral PostgreSQL 18 of the CI.

The CI runs PostgreSQL on the runner itself, reachable only through the Unix socket with
peer authentication. A CI-only pg_ident.conf map lets the runner user connect as each
project role and as the administrator ``postgres`` (ci/postgres/pg_ident.conf).
"""

from __future__ import annotations

import os
import time
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from kbot.db.roles import DATABASE, SOCKET_DIR
from tests.db.huerfanas import borra_huerfanas
from tools.grant_policy import PARTITIONED_TABLES

# That of KuCoin, or that of Kraken with ``KBOT_TEST_BASE=kbot_kraken KBOT_INSTANCIA=kraken``: the
# rules of the simulator are the same in both (02 §7.12.8).
BASE = os.environ.get("KBOT_TEST_BASE", DATABASE)

# Below every date a fixed test writes (2026-11-07 and later), and below them goes on.
FIRST_FREE_DAY = datetime(2026, 1, 1, tzinfo=UTC)

# No test of the base starts this close to the cut of the day: most of them take less.
BEFORE_THE_CUT = timedelta(seconds=30)

# The twelve market tables partitioned by UTC day (02 §3.9). In production their
# partitions come from market.prepare_partitions(), which only keeps [today - 30, today +
# 14]; the tests write on days of their own, so they create those days' partitions as
# kbot_owner, with the same names and bounds as the function.
PARTITIONED = tuple(name.split(".", 1)[1] for name in PARTITIONED_TABLES)


def until_the_cut(now: datetime) -> float:
    """The seconds to wait for the new UTC day, if it is about to begin; if not, none."""
    cut = datetime(now.year, now.month, now.day, tzinfo=UTC) + timedelta(days=1)
    return (cut - now).total_seconds() + 0.1 if cut - now <= BEFORE_THE_CUT else 0.0


def past_the_cut() -> None:
    """The cut of the day takes E_0 away until the next whole valuation (02 §6.10, D08), so an
    account that crosses it in the middle of a test is given a block, ``e0_pendiente``, that the
    test did not cause. The base and the tests share the clock."""
    time.sleep(until_the_cut(datetime.now(UTC)))


@pytest.fixture(autouse=True)
def not_across_the_cut() -> None:
    past_the_cut()


def create_partitions(admin: psycopg.Connection, first: date, last: date) -> None:
    admin.execute("SET ROLE kbot_owner")
    try:
        day = first
        while day <= last:
            start = datetime(day.year, day.month, day.day, tzinfo=UTC)
            for table in PARTITIONED:
                admin.execute(
                    sql.SQL(
                        "CREATE TABLE IF NOT EXISTS market.{} PARTITION OF market.{}"
                        " FOR VALUES FROM ({}) TO ({})"
                    ).format(
                        sql.Identifier(f"{table}_p{day:%Y%m%d}"),
                        sql.Identifier(table),
                        sql.Literal(start),
                        sql.Literal(start + timedelta(days=1)),
                    )
                )
            day += timedelta(days=1)
    finally:
        admin.execute("RESET ROLE")


@pytest.fixture(scope="session")
def pghost() -> str:
    return os.environ.get("KBOT_PGHOST", SOCKET_DIR)


@pytest.fixture(scope="session")
def connect(pghost: str) -> Callable[..., psycopg.Connection]:
    def open_connection(
        role: str, dbname: str = BASE, autocommit: bool = True
    ) -> psycopg.Connection:
        return psycopg.connect(
            host=pghost, dbname=dbname, user=role, autocommit=autocommit, connect_timeout=10
        )

    return open_connection


@pytest.fixture
def admin(connect: Callable[..., psycopg.Connection]) -> Iterator[psycopg.Connection]:
    with connect("postgres") as conn:
        yield conn


Partitions = Callable[[date, date], None]


# The order of market.retire_day: the partitions that reference before the referenced ones.
RETIRE_ORDER = (
    "minute_status",
    "candles",
    "ws_candles",
    "exhausted_index_rebuilds",
    "trading_seen_late",
    "late_ws_candles",
    "late_ws_repeats",
    "depth_metrics",
    "depth_snapshots",
    "depth_late_books",
    "data_quality_minute",
    "depth_slot_status",
)


def drop_partitions(admin: psycopg.Connection, days: list[date]) -> None:
    """Detaches and drops the partitions of these days that exist, as market.retire_day
    does: a partition that a foreign key points at cannot be dropped while attached."""
    for table in RETIRE_ORDER:
        for day in days:
            name = f"{table}_p{day:%Y%m%d}"
            row = admin.execute("SELECT to_regclass(%s) IS NOT NULL", (f"market.{name}",))
            found = row.fetchone()
            if found is None or not found[0]:
                continue
            admin.execute(
                sql.SQL("ALTER TABLE market.{} DETACH PARTITION market.{}").format(
                    sql.Identifier(table), sql.Identifier(name)
                )
            )
            admin.execute(sql.SQL("DROP TABLE market.{}").format(sql.Identifier(name)))


@pytest.fixture
def partitions(connect: Callable[..., psycopg.Connection]) -> Iterator[Partitions]:
    """Creates the partitions of the days from ``first`` to ``last``, both included, and
    drops them when the test ends: a query over a partitioned table locks every partition
    it cannot prune, so tests never pile up thousands of them."""
    created: list[date] = []

    def create(first: date, last: date) -> None:
        with connect("postgres") as conn:
            create_partitions(conn, first, last)
        created.extend(first + timedelta(days=n) for n in range((last - first).days + 1))

    yield create
    with connect("postgres") as conn:
        drop_partitions(conn, sorted(set(created) - FIXED_DAYS))


# The days of the tests with fixed dates: T0 (7 November 2026) and the days around it.
FIXED_DAYS = {date(2026, 11, 6) + timedelta(days=n) for n in range(4)}


@pytest.fixture(scope="session", autouse=True)
def fixed_test_days(connect: Callable[..., psycopg.Connection]) -> None:
    with connect("postgres") as conn:
        create_partitions(conn, min(FIXED_DAYS), max(FIXED_DAYS))


@pytest.fixture(autouse=True, scope="module")
def no_orphans(connect: Callable[..., psycopg.Connection]) -> Iterator[None]:
    """What a module makes up with the foreign keys off does not stay in the base: the tests
    of the copies restore all of it, and a restore refuses a row that points at nothing."""
    yield
    with connect("postgres") as conn:
        borra_huerfanas(conn)


@pytest.fixture
def feed_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorder without its feed (02 §7.3.13), for the tests that run it on days of their
    own. The chain of ``market.feed_batches`` is one, insert-only and on the real clock (the
    tests of ``test_alimento_grabador.py`` write it now): a run on an earlier day would find
    the last mark written ahead of its start and stop there, as on a server whose clock went
    back. The feed in the base has its own tests."""
    from kbot.ingest.alimento_db import Inicio
    from kbot.ingest.sinks import DatabaseSink

    monkeypatch.setattr(DatabaseSink, "feed_start", lambda self: Inicio(0, None, (), ()))
    monkeypatch.setattr(DatabaseSink, "feed_interest", lambda self: ([], []))
    monkeypatch.setattr(DatabaseSink, "write_feed", lambda self, lote: True)


@pytest.fixture(autouse=True)
def no_current_external_copy(connect: Callable[..., psycopg.Connection]) -> Iterator[None]:
    """Each test ends with no external copy current (02 §13.1, point 4, «E4c-4b», point 2).
    The base is shared and a test drops the partitions of its days without retiring them:
    a generation of its own left eligible and current would be left out of the hot copies
    of later tests by class 2, with no partitions and no Parquet to restore it from."""
    yield
    with connect("kbot_archive") as archive:
        exists = archive.execute(
            "SELECT to_regclass('market.archive_external_status') IS NOT NULL"
        ).fetchone()
        if exists is None or not exists[0]:
            return
        archive.execute(
            "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
            " SELECT g.generation_id, false, 0 FROM market.archive_generations g"
            " WHERE (SELECT e.vigente FROM market.archive_external_status e"
            " WHERE e.generation_id = g.generation_id ORDER BY e.id DESC LIMIT 1) IS TRUE"
        )


@pytest.fixture(scope="session")
def handed_out() -> list[datetime]:
    return []


@pytest.fixture
def free_day(
    connect: Callable[..., psycopg.Connection],
    partitions: Partitions,
    handed_out: list[datetime],
) -> Callable[[], datetime]:
    """A UTC midnight of its own for each run of the recorder (review of E2, sixth round,
    R6-E2-04).

    The universe is read per day for every symbol (``store.load_universe``), and the one in
    force when a day starts is the latest evaluation before it (``universe_members``), so
    runs that shared days, or ran after an earlier one, would see each other's universe.
    Each day handed out lies ten days below every evaluation stored and every day handed
    out before, so no other universe is on it or before it, on a new database or on one
    used before; no randomness, so neither a coincidence nor the order of the tests
    matters. Its partitions exist during the test only."""

    def allocate() -> datetime:
        with connect("kbot_ingest") as conn:
            row = conn.execute("SELECT min(evaluated_at) FROM market.universe_snapshots").fetchone()
        stored = [row[0].astimezone(UTC)] if row is not None and row[0] is not None else []
        lowest = min([*stored, *handed_out, FIRST_FREE_DAY])
        day = datetime(lowest.year, lowest.month, lowest.day, tzinfo=UTC) - timedelta(days=10)
        handed_out.append(day)
        # The recorder may also write the day before (its resume point) and a few after.
        partitions(day.date() - timedelta(days=1), day.date() + timedelta(days=4))
        return day

    return allocate


@pytest.fixture
def recovery_range(connect: Callable[..., psycopg.Connection]) -> Iterator[None]:
    """For a test that calls market.prepare_partitions(): when it ends, drops the
    partitions of [today - 30, today + 14] except the fixed days."""
    yield
    with connect("postgres") as conn:
        row = conn.execute("SELECT (now() AT TIME ZONE 'UTC')::date").fetchone()
        assert row is not None
        days = [row[0] + timedelta(days=n) for n in range(-30, 15)]
        drop_partitions(conn, [day for day in days if day not in FIXED_DAYS])


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """How long each file took, as an annotation of the CI: it is what its jobs are balanced with
    (``tools.partes_db``)."""
    if os.environ.get("KBOT_CI") != "1":
        return
    took: Counter[str] = Counter()
    for reports in terminalreporter.stats.values():
        for report in reports:
            if isinstance(report, pytest.TestReport):
                took[Path(report.nodeid.split("::")[0]).name] += round(report.duration * 1000)
    said = ", ".join(f"{name} {ms // 1000}" for name, ms in took.most_common())
    terminalreporter.write_line(f"::notice title=segundos por fichero::{said}")
