"""``python -m tools.reproduccion.migra upgrade head``: Alembic over the base of a replay, which is
in the cluster of no installation. The migrations look whose cluster it is (02 §7.11.2, KI1); here
they look instead at the mark that only a disposable base has. ``KBOT_DB_ADMIN_URL`` says where the
base is."""

from __future__ import annotations

import os

import psycopg
from alembic.config import main

from kbot.db import conexion
from tools.reproduccion import reloj


def solo_desechable(conn: psycopg.Connection, instance: object = None) -> None:
    reloj.solo_desechable(conn)


conexion.check_cluster = solo_desechable  # type: ignore[assignment]

if __name__ == "__main__":
    if "KBOT_DB_ADMIN_URL" not in os.environ:
        raise SystemExit("KBOT_DB_ADMIN_URL has to say which base it is")
    main()
