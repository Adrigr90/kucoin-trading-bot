"""The planner statistics of the partitioned tables (E4d, 02 §13.1, point 5).

Autovacuum analyzes each partition, never the partitioned table itself: its statistics, the
ones of all its partitions together, only exist if somebody runs ``ANALYZE`` on it
(PostgreSQL, «Routine Vacuuming»). On 22 Dec 2026, without them, the first query of the
recorder sorted the whole ``market.candles`` and passed its ``statement_timeout`` of 30 s: the
recorder did not start again after a reboot.

``actualizar`` runs ``ANALYZE ONLY`` on every partitioned table of the database, each one in
its own transaction: it samples the partitions and writes only the statistics of the parent.
``comprobar`` is the check of ``04_verificar.sh``: every partitioned table analyzed in the last
two days. Both run as ``postgres`` over the Unix socket and change no data."""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta

import psycopg
from psycopg import sql

from kbot.db.roles import DATABASE, SOCKET_DIR

MAX_AGE = timedelta(hours=48)  # one daily run may be lost
LOCK_TIMEOUT = "10s"  # it never waits behind the archive or a migration
STATEMENT_TIMEOUT = "10min"

TABLES = """
SELECT n.nspname, c.relname, s.last_analyze, statement_timestamp()
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid
WHERE c.relkind = 'p'
ORDER BY 1, 2
"""


def tables(conn: psycopg.Connection) -> list[tuple[str, str, datetime | None, datetime]]:
    """Every partitioned table, with its last ANALYZE and the time of the server."""
    return conn.execute(TABLES).fetchall()  # type: ignore[return-value]


def refresh(conn: psycopg.Connection) -> list[str]:
    """Analyze each partitioned table alone; the failures, and the rest goes on."""
    if not conn.autocommit:
        raise ValueError("one transaction per table: the connection must be in autocommit")
    conn.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
    conn.execute(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'")
    found = tables(conn)
    failures = [] if found else ["no partitioned table in the database"]
    for schema, table, _, _ in found:
        started = time.monotonic()
        try:
            conn.execute(sql.SQL("ANALYZE ONLY {}").format(sql.Identifier(schema, table)))
        except psycopg.Error as error:  # of this table, also one dropped since the list (E4D-06)
            if conn.closed:
                raise
            failures.append(f"{schema}.{table}: {str(error).strip()}")
            continue
        print(f"{schema}.{table}: {time.monotonic() - started:.1f} s")
    return failures


def check(conn: psycopg.Connection) -> list[str]:
    """The partitioned tables without statistics, or with old ones."""
    found = tables(conn)
    if not found:
        return ["no partitioned table in the database"]
    failures = []
    for schema, table, last, now in found:
        if last is None:
            failures.append(f"{schema}.{table}: never analyzed")
        elif now - last > MAX_AGE:
            failures.append(f"{schema}.{table}: analyzed at {last.isoformat()}, over 48 h ago")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="the statistics of the partitioned tables (E4d)")
    parser.add_argument("command", choices=("actualizar", "comprobar"))
    command = parser.parse_args(argv).command
    dsn = os.environ.get("KBOT_ADMIN_DSN", f"host={SOCKET_DIR} dbname={DATABASE} user=postgres")
    with psycopg.connect(dsn, autocommit=True) as conn:
        failures = refresh(conn) if command == "actualizar" else check(conn)
    for failure in failures:
        print(f"FAIL {failure}")
    if not failures and command == "comprobar":
        print("OK every partitioned table was analyzed in the last 48 h")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
