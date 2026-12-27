"""Alembic environment.

The administrator connects as ``postgres`` over the Unix socket with peer authentication
and every migration runs after ``SET ROLE kbot_owner``, so all objects belong to
``kbot_owner``, which itself cannot log in (spec 02 §9, role attributes).
"""

import os

from alembic import context
from sqlalchemy import create_engine, pool

from kbot.core.instancia import INSTANCE
from kbot.db.conexion import check_cluster


def run_migrations_online() -> None:
    given = os.environ.get("KBOT_DB_ADMIN_URL")
    url = given or INSTANCE.admin_url
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.begin() as connection:
        if given is None:  # the tests give theirs, and it is no installation
            check_cluster(connection.connection.driver_connection)
        connection.exec_driver_sql("SET ROLE kbot_owner")
        context.configure(connection=connection, target_metadata=None)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise SystemExit("offline mode is not supported; migrations run against the database")

run_migrations_online()
