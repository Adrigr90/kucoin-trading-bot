"""The restore in PostgreSQL (02 §13.1, point 4, E4c-4a): the isolated cluster, and a day
loaded back from its Parquet with the fingerprints of its generation."""

from __future__ import annotations

import getpass
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from kbot.archive import archiver
from kbot.restore import days
from kbot.restore.cluster import BINDIR, Cluster

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
Partitions = Callable[[date, date], None]
SYMBOL = "RESTORE-USDT"


def _sealed_day(connect: Connect, partitions: Partitions, day: date) -> None:
    """A closed day with rows in four of its tables (depth, metrics with the real decimals of
    format 3, a snapshot with jsonb and flow minutes), sealed."""
    partitions(day, day)
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    with connect("kbot_ingest") as ingest:
        for i in range(3):
            ingest.execute(
                "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
                " sequence, snapshot_age_ms) VALUES ('SPOT', %s, 5, %s, 'valida', %s, 0)",
                (SYMBOL, start + timedelta(seconds=10 * i), i + 1),
            )
        ingest.execute(
            "INSERT INTO market.depth_metrics (market, symbol, depth, slot_start, best_bid,"
            " best_ask, mid, spread, bid_levels, ask_levels, bid_quantity, ask_quantity,"
            " bid_notional, ask_notional, bid_notional_10bps, ask_notional_10bps,"
            " bid_notional_50bps, ask_notional_50bps, bid_deepest_price, ask_deepest_price)"
            " VALUES ('SPOT', %s, 5, %s, 100, 101, 100.50, 1, 1, 1, 2, 3, %s, %s,"
            " 0, 0, 0, 0, 100, 101)",
            (
                SYMBOL,
                start,
                Decimal("71399.54766000000000000000000000000"),
                Decimal("123456789012345678901234567890.5"),
            ),
        )
        ingest.execute(
            "INSERT INTO market.depth_snapshots (market, symbol, depth, minute_start, slot_start,"
            " sequence, published_at, received_at, bids, asks)"
            " VALUES ('SPOT', %s, 5, %s, %s, 1, %s, %s, %s, %s)",
            (
                SYMBOL,
                start,
                start,
                start + timedelta(seconds=1),
                start + timedelta(seconds=2),
                '[["100.50", "2"]]',
                '[["101", "3"]]',
            ),
        )
        for minute in range(2):
            ingest.execute(
                "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                " VALUES ('SPOT', %s, 'obu5', %s, 'S1', 6, 0, 0, 0)",
                (SYMBOL, start + timedelta(minutes=minute)),
            )
    with connect("kbot_archive") as archive:
        assert archive.execute("SELECT market.seal_day(%s)", (day,)).fetchone() == (12,)


def _empty_day(connect: Connect, day: date) -> None:
    """The day as a restore finds it: its partitions exist, sealed and empty. A partition that
    a foreign key points at cannot be truncated, so the rows go with DELETE, the tables that
    reference before the referenced ones (a seal does not stop a DELETE)."""
    with connect("postgres") as admin:
        for table in reversed(days.LOAD_ORDER):
            admin.execute(
                sql.SQL("DELETE FROM market.{}").format(sql.Identifier(days.partition(table, day)))
            )


def test_the_load_order_puts_every_referenced_table_first(connect: Connect) -> None:
    with connect("postgres") as admin:
        edges = admin.execute(
            "SELECT DISTINCT c.relname, r.relname FROM pg_catalog.pg_constraint k"
            " JOIN pg_catalog.pg_class c ON c.oid = k.conrelid"
            " JOIN pg_catalog.pg_class r ON r.oid = k.confrelid"
            " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE k.contype = 'f' AND n.nspname = 'market' AND NOT c.relispartition"
        ).fetchall()
    position = {table: i for i, table in enumerate(days.LOAD_ORDER)}
    assert set(days.LOAD_ORDER) == set(archiver.TABLES)
    checked = 0
    for referencing, referenced in edges:
        if referencing in position and referenced in position:
            assert position[referenced] < position[referencing], (referencing, referenced)
            checked += 1
    assert checked >= 5, "the twelve tables reference each other"


def test_a_day_comes_back_from_its_parquet_with_its_fingerprints(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    day = date(2017, 6, 12)
    _sealed_day(connect, partitions, day)
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    with connect("kbot_archive") as archive:
        expected = {
            name: (rows, fingerprint, tmp_path / path)
            for name, rows, fingerprint, path in archive.execute(
                "SELECT f.table_name, f.row_count, f.fingerprint, f.path"
                " FROM market.archive_files f JOIN market.archive_generations g"
                " ON g.generation_id = f.generation_id WHERE g.day = %s",
                (day,),
            ).fetchall()
        }
    assert sorted(expected) == sorted(archiver.TABLES)
    _empty_day(connect, day)
    with connect("postgres", autocommit=False) as admin:
        loaded = days.load_from_parquet(admin, day, {t: v[2] for t, v in expected.items()})
        admin.commit()
        for table, (rows, fingerprint, _) in expected.items():
            assert (loaded[table].rows, loaded[table].fingerprint) == (rows, fingerprint), table
        sealed = admin.execute(
            "SELECT count(*) FROM pg_catalog.pg_constraint WHERE conname LIKE %s"
            " AND NOT convalidated AND pg_get_constraintdef(oid) = 'CHECK (false) NOT VALID'",
            (f"%_p{day:%Y%m%d}_sellada",),
        ).fetchone()
        assert sealed == (12,), "the same twelve seals, still not validated"
        exact = admin.execute(
            "SELECT bid_notional::text, ask_notional::text, mid::text"
            " FROM market.depth_metrics WHERE symbol = %s",
            (SYMBOL,),
        ).fetchone()
        assert exact == (
            "71399.54766000000000000000000000000",
            "123456789012345678901234567890.5",
            "100.50",
        ), "format 3 keeps every digit and the scale"


def test_a_loading_that_fails_leaves_the_day_as_it_was(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    day = date(2017, 6, 13)
    _sealed_day(connect, partitions, day)
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    with connect("postgres") as admin:
        paths = dict(
            admin.execute(
                "SELECT f.table_name, f.path FROM market.archive_files f"
                " JOIN market.archive_generations g ON g.generation_id = f.generation_id"
                " WHERE g.day = %s",
                (day,),
            ).fetchall()
        )
    files = {t: tmp_path / p for t, p in paths.items()}
    files["candles"] = files["depth_metrics"]  # the wrong columns: the loading fails
    _empty_day(connect, day)
    with connect("postgres", autocommit=False) as admin:
        with pytest.raises(ValueError, match="columns"):
            days.load_from_parquet(admin, day, files)
        admin.rollback()
        rows = [
            days.fingerprint(admin, days.partition(table, day)).rows for table in days.LOAD_ORDER
        ]
        sealed = admin.execute(
            "SELECT count(*) FROM pg_catalog.pg_constraint WHERE conname LIKE %s",
            (f"%_p{day:%Y%m%d}_sellada",),
        ).fetchone()
    assert rows == [0] * 12, "the tables loaded before the failure went with the rollback"
    assert sealed == (12,), "and the twelve seals are still there"
    files["candles"] = tmp_path / paths["candles"]
    with connect("postgres", autocommit=False) as admin:
        loaded = days.load_from_parquet(admin, day, files)
        admin.commit()
    assert loaded["depth_metrics"].rows == 1, "a later loading with the right files works"


@pytest.mark.skipif(not (BINDIR / "initdb").exists(), reason="needs the binaries of PostgreSQL 18")
def test_the_isolated_cluster_has_no_tcp_one_rule_and_the_locale_of_production(
    tmp_path: Path,
) -> None:
    user = getpass.getuser()  # peer: in the CI, the runner's own user plays kbot_restore
    cluster = Cluster(root=tmp_path / "restore", superuser=user, port=5499)
    (tmp_path / "restore").mkdir()
    cluster.create()
    try:
        with psycopg.connect(cluster.dsn("postgres"), autocommit=True) as conn:
            assert conn.execute("SHOW listen_addresses").fetchone() == ("",)
            assert conn.execute("SHOW port").fetchone() == ("5499",)
            assert conn.execute("SHOW max_locks_per_transaction").fetchone() == ("256",)
            rules = conn.execute(
                "SELECT type, database, user_name, auth_method FROM pg_hba_file_rules"
            ).fetchall()
            assert rules == [("local", ["all"], [user], "peer")]
            locale = conn.execute(
                "SELECT datlocprovider, datcollate, datctype, pg_encoding_to_char(encoding)"
                " FROM pg_database WHERE datname = 'template1'"
            ).fetchone()
            assert locale == ("c", "C.UTF-8", "C.UTF-8", "UTF8")
    finally:
        cluster.destroy()
    assert not cluster.data.exists() and not cluster.socket.exists()
