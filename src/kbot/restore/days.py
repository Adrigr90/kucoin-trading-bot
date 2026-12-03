"""Step 3 of the restore: an excluded sealed day loaded back into its twelve partitions
(02 §13.1, point 4, E4c-4a, point 3).

The copy that is restored rebuilds the partitions of an excluded day empty and sealed with
``CHECK (false) NOT VALID``, so no row can enter them as they are (``23514``). In one
transaction, per day: the seal of its twelve partitions is dropped, the rows are loaded in the
order of their foreign keys (the referenced tables first), and the same seal is added again,
with its name and ``NOT VALID``. That DDL exists only here and only acts on the isolated
cluster; ``sql_guard`` still refuses it in the migrations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import psycopg
from psycopg import sql

from kbot.archive import archiver
from kbot.restore import parquet_load

# The referenced tables before the ones that reference them: the reverse of the order of
# market.retire_day. ``test_restore`` checks it against every foreign key of the catalog.
LOAD_ORDER = (
    "depth_slot_status",
    "data_quality_minute",
    "depth_late_books",
    "depth_snapshots",
    "depth_metrics",
    "late_ws_repeats",
    "late_ws_candles",
    "trading_seen_late",
    "exhausted_index_rebuilds",
    "ws_candles",
    "candles",
    "minute_status",
)


@dataclass(frozen=True)
class Loaded:
    """Rows and canonical fingerprint of one partition after loading it."""

    partition: str
    rows: int
    fingerprint: str


def partition(table: str, day: date) -> str:
    return f"{table}_p{day:%Y%m%d}"


def seal_name(table: str, day: date) -> str:
    """The name ``market.seal_day`` gives the seal of a partition (migration 0003)."""
    return f"{partition(table, day)}_sellada"


def unseal(conn: psycopg.Connection, day: date) -> None:
    for table in LOAD_ORDER:
        conn.execute(
            sql.SQL("ALTER TABLE market.{} DROP CONSTRAINT {}").format(
                sql.Identifier(partition(table, day)), sql.Identifier(seal_name(table, day))
            )
        )


def reseal(conn: psycopg.Connection, day: date) -> None:
    for table in LOAD_ORDER:
        conn.execute(
            sql.SQL("ALTER TABLE market.{} ADD CONSTRAINT {} CHECK (false) NOT VALID").format(
                sql.Identifier(partition(table, day)), sql.Identifier(seal_name(table, day))
            )
        )


def fingerprint(conn: psycopg.Connection, table: str, day: date) -> Loaded:
    """Rows and canonical fingerprint of one day of a table, with the function that the copy
    uses for the manifest of a daily partition and the archive for ``archive_files``
    (``archiver.day_fingerprint``), so the three are compared with the same reading."""
    # It reads with a server cursor, which needs a transaction block: one of its own on a
    # connection in autocommit, or a savepoint inside the caller's transaction.
    with conn.transaction():
        found = archiver.day_fingerprint(conn, archiver.describe(conn, table), day)
    return Loaded(partition(table, day), found.rows, found.hexdigest())


def load_from_parquet(
    conn: psycopg.Connection, day: date, files: Mapping[str, Path]
) -> dict[str, Loaded]:
    """The day loaded from the Parquet files of its generation, one per table, already
    authenticated (point 2). Runs in the caller's transaction: if anything fails, nothing of
    the day stays, seal included."""
    if set(files) != set(LOAD_ORDER):
        raise ValueError(f"{day}: the files of the twelve tables, got {sorted(files)}")
    unseal(conn, day)
    for table in LOAD_ORDER:
        described = archiver.describe(conn, table)
        parquet_load.load(conn, partition(table, day), described, files[table])
    reseal(conn, day)
    return {table: fingerprint(conn, table, day) for table in LOAD_ORDER}
