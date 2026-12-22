"""The statistics of the partitioned tables against the real cluster (E4d, 02 §13.1)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import timedelta

import psycopg
import pytest

from kbot.ops import estadisticas

Connect = Callable[..., psycopg.Connection]

SCHEMA = "prueba_estadisticas"


@pytest.fixture
def partitioned(admin: psycopg.Connection) -> Iterator[str]:
    """A partitioned table with a full partition, as the days of the recorder."""
    admin.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    admin.execute(f"CREATE SCHEMA {SCHEMA}")
    admin.execute(f"CREATE TABLE {SCHEMA}.t (k int NOT NULL, v int) PARTITION BY RANGE (k)")
    admin.execute(f"CREATE TABLE {SCHEMA}.t_1 PARTITION OF {SCHEMA}.t FOR VALUES FROM (0) TO (100)")
    admin.execute(f"INSERT INTO {SCHEMA}.t SELECT g, g % 7 FROM generate_series(0, 99) g")
    yield f"{SCHEMA}.t"
    admin.execute(f"DROP SCHEMA {SCHEMA} CASCADE")


def _inherited(admin: psycopg.Connection) -> int:
    row = admin.execute(
        "SELECT count(*) FROM pg_stats WHERE schemaname = %s AND tablename = 't' AND inherited",
        (SCHEMA,),
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_the_partitions_alone_leave_the_parent_without_statistics(
    admin: psycopg.Connection, partitioned: str
) -> None:
    """What autovacuum does, and why this task exists."""
    admin.execute(f"ANALYZE {partitioned}_1")
    assert _inherited(admin) == 0
    assert f"{partitioned}: never analyzed" in estadisticas.check(admin)


def test_refresh_analyzes_every_partitioned_table_and_the_check_passes(
    admin: psycopg.Connection, partitioned: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert estadisticas.refresh(admin) == []
    assert _inherited(admin) == 2
    printed = capsys.readouterr().out
    names = [f"{schema}.{table}" for schema, table, _, _ in estadisticas.tables(admin)]
    assert partitioned in names and "market.candles" in names
    assert all(f"{name}: " in printed for name in names)
    assert estadisticas.check(admin) == []


def test_old_statistics_fail_the_check(
    admin: psycopg.Connection, partitioned: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert estadisticas.refresh(admin) == []
    monkeypatch.setattr(estadisticas, "MAX_AGE", timedelta(0))
    assert any(f.startswith(f"{partitioned}: analyzed at") for f in estadisticas.check(admin))


def test_a_locked_table_fails_alone_and_the_rest_goes_on(
    admin: psycopg.Connection,
    connect: Connect,
    partitioned: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(estadisticas, "LOCK_TIMEOUT", "200ms")
    with connect("postgres", autocommit=False) as other:
        other.execute(f"LOCK TABLE ONLY {partitioned} IN ACCESS EXCLUSIVE MODE")
        failures = estadisticas.refresh(admin)
        other.rollback()
    assert [f.split(":")[0] for f in failures] == [partitioned]
    fresh = {f"{s}.{t}" for s, t, last, _ in estadisticas.tables(admin) if last is not None}
    assert "market.candles" in fresh and partitioned not in fresh


def test_a_table_dropped_after_the_list_fails_alone_and_the_rest_goes_on(
    admin: psycopg.Connection, partitioned: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E4D-06: UndefinedTable is not an OperationalError."""
    listed = estadisticas.tables(admin)
    gone = (SCHEMA, "ya_no_esta", None, listed[0][3])
    monkeypatch.setattr(estadisticas, "tables", lambda _: [gone, *listed])
    failures = estadisticas.refresh(admin)
    monkeypatch.undo()
    assert [f.split(":")[0] for f in failures] == [f"{SCHEMA}.ya_no_esta"]
    assert all(last is not None for _, _, last, _ in estadisticas.tables(admin))


def test_a_lost_connection_stops_the_pass(
    connect: Connect, admin: psycopg.Connection, partitioned: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with connect("postgres") as conn:
        listed = estadisticas.tables(conn)

        def tables(_: psycopg.Connection) -> list[tuple[str, str, object, object]]:
            admin.execute("SELECT pg_terminate_backend(%s, 5000)", (conn.info.backend_pid,))
            return list(listed)

        monkeypatch.setattr(estadisticas, "tables", tables)
        with pytest.raises(psycopg.Error):
            estadisticas.refresh(conn)
        assert conn.closed


def test_refresh_needs_autocommit(connect: Connect) -> None:
    with (
        connect("postgres", autocommit=False) as conn,
        pytest.raises(ValueError, match="autocommit"),
    ):
        estadisticas.refresh(conn)
