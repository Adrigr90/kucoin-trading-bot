"""The connections of the tools: each looks at whose base it is before it does anything
(02 §7.11.2, KI1)."""

from __future__ import annotations

import psycopg

from kbot.core.instancia import INSTANCE, Instance


class ForeignDatabase(RuntimeError):
    """The database is not that of the exchange of whoever opened it, or does not say so."""


def check_exchange(conn: psycopg.Connection, exchange: str) -> None:
    """The base says of which exchange it is (02 §7.10.3). One without the table or without its
    row says nothing, and saying nothing gives no permission."""
    try:
        row = conn.execute("SELECT name FROM market.exchange").fetchone()
    except psycopg.errors.UndefinedTable as error:
        raise ForeignDatabase(
            f"the database does not say of which exchange it is, and {exchange!r} is needed"
        ) from error
    found = None if row is None else row[0]
    if found != exchange:
        raise ForeignDatabase(f"the database is of {found!r}, not of {exchange!r}")


def check_cluster(conn: psycopg.Connection, instance: Instance = INSTANCE) -> None:
    """Before there is a table that says it: the cluster is that of this installation, by the
    port and the directory of the data that PostgreSQL itself gives."""
    row = conn.execute(
        "SELECT current_setting('port')::int, current_setting('data_directory')"
    ).fetchone()
    expected = (instance.port, instance.cluster_data.as_posix())
    if row != expected:
        raise ForeignDatabase(f"the cluster is {row}, not that of {instance.name}, {expected}")


def connect(
    dsn: str, autocommit: bool = False, instance: Instance = INSTANCE
) -> psycopg.Connection:
    """A connection to the base of this installation, with no transaction open; to no other."""
    conn = psycopg.connect(dsn, autocommit=autocommit)
    try:
        check_exchange(conn, instance.name)
        conn.rollback()
    except BaseException:
        conn.close()
        raise
    return conn
