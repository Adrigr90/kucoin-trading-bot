"""A disposable base with the simulated clock, for the tests of the reproduction (02 §7.8.6)."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg import sql

from kbot.db.roles import DATABASE
from tools.reproduccion.reloj import RelojBase, crear, preparar

REPO = Path(__file__).resolve().parents[2]


@contextmanager
def carpeta() -> Iterator[Path]:
    """One that the server, which is of another user, can read."""
    made = Path(tempfile.mkdtemp(prefix="reloj_"))
    made.chmod(0o755)
    try:
        yield made
    finally:
        shutil.rmtree(made, ignore_errors=True)


def direccion(host: str, base: str) -> str:
    """The base ``base`` for alembic."""
    return f"postgresql+psycopg://postgres@/{base}?host={host}"


@contextmanager
def base(
    connect: Callable[..., psycopg.Connection],
    host: str,
    nombre: str,
    simulada: datetime,
    deriva: bool = False,
) -> Iterator[RelojBase]:
    """A new one, whose name no other process of tests has, with the schema of the product."""
    name = f"{nombre}_{os.getpid()}"
    drop = sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
    with connect("postgres", dbname=DATABASE) as admin, carpeta() as folder:
        admin.execute(drop)
        crear(admin, name)
        try:
            with connect("postgres", dbname=name) as conn:
                url = direccion(host, name)
                clock = preparar(conn, folder / "horas", url, REPO, simulada, deriva)
                try:
                    yield clock
                finally:
                    clock.cierra()
        finally:
            admin.execute(drop)
