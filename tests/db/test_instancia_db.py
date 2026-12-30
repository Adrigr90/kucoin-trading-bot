"""KI1 with PostgreSQL (02 §7.11.9): every tool, with its role, against its own base, that of the
other installation, one as the server has today (``0005``), one of Kraken half migrated and one
with nobody in ``market.exchange``. It only acts in the first."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
ROOT = Path(__file__).resolve().parents[2]
TOOLS = Path(__file__).with_name("herramientas.py")
KEYS = ROOT / "deploy" / "etc" / "kbot" / "age-recipients.txt"
KRAKEN, OLD, HALF, NOBODY = "kbot_kraken", "ki_antigua", "ki_a_medias", "ki_sin_nombre"
# KuCoin's, and not that of the rest of the tests: here the archiver seals the day that it chooses
KUCOIN = "ki_kucoin"
SILENT = "does not say of which exchange it is"


def _alembic(pghost: str, database: str, revision: str) -> None:
    url = f"postgresql+psycopg://postgres@/{database}?host={pghost}"
    done = subprocess.run(
        [sys.executable, "tests/db/migra.py", "upgrade", revision],
        cwd=ROOT,
        env=os.environ | {"KBOT_DB_ADMIN_URL": url},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]


@pytest.fixture(scope="module")
def bases(connect: Connect, pghost: str) -> Iterator[None]:
    """Each one goes on from the one before. The name decides whose it is, in its migration."""
    made = (OLD, HALF, KUCOIN, KRAKEN, NOBODY)
    with connect("postgres") as admin:
        for name in made:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")  # type: ignore[arg-type]
        for name, template, revision in (
            (OLD, "template0", "0005"),
            (HALF, OLD, "0010"),
            (KUCOIN, HALF, "head"),
            (KRAKEN, HALF, "head"),
            (NOBODY, KRAKEN, "head"),
        ):
            admin.execute(
                f"CREATE DATABASE {name} OWNER kbot_owner TEMPLATE {template}"  # type: ignore[arg-type]
            )
            _alembic(pghost, name, revision)
        with connect("postgres", dbname=NOBODY) as conn:
            conn.execute("SET session_replication_role = replica")  # it cannot be deleted
            conn.execute("DELETE FROM market.exchange")
        yield
        for name in made:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")  # type: ignore[arg-type]


def _run(pghost: str, port: int, instance: str | None, database: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "KBOT_INSTANCIA"}
    if instance is not None:
        env["KBOT_INSTANCIA"] = instance
    done = subprocess.run(
        [sys.executable, str(TOOLS), pghost, str(port), database, str(KEYS)],
        cwd=ROOT,
        env=env | {"PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT)])},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    found = json.loads(done.stdout.splitlines()[-1])
    assert len(found) >= 20
    return dict(found)


def _rows(connect: Connect, database: str) -> tuple[object, ...]:
    """What a tool could have left: a partition, a copy begun, a seal."""
    with connect("postgres", dbname=database) as conn:
        row = conn.execute(
            "SELECT (SELECT count(*) FROM pg_class), (SELECT count(*) FROM market.archive_seals),"
            " (SELECT count(*) FROM market.day_copy_deletions),"
            " (SELECT count(*) FROM market.archive_generations)"
        ).fetchone()
    assert row is not None
    return row


@pytest.mark.parametrize(
    ("instance", "database", "said"),
    [
        ("kraken", KUCOIN, "is of 'kucoin', not of 'kraken'"),
        ("kraken", OLD, SILENT),
        ("kraken", HALF, SILENT),
        ("kraken", NOBODY, "is of None, not of 'kraken'"),
        (None, KRAKEN, "is of 'kraken', not of 'kucoin'"),
        (None, OLD, SILENT),
        (None, HALF, SILENT),
        (None, NOBODY, "is of None, not of 'kucoin'"),
    ],
)
def test_no_tool_does_anything_in_a_base_that_is_not_its_own(
    bases: None, connect: Connect, pghost: str, instance: str | None, database: str, said: str
) -> None:
    with connect("postgres") as conn:
        port = conn.info.port
    before = _rows(connect, database)
    found = _run(pghost, port, instance, database)
    wrong = {k: v for k, v in found.items() if not v.startswith("ForeignDatabase") or said not in v}
    assert wrong == {}, "KI1"
    assert _rows(connect, database) == before


@pytest.mark.parametrize(("instance", "database"), [("kraken", KRAKEN), (None, KUCOIN)])
def test_in_its_own_base_each_tool_goes_on(
    bases: None, connect: Connect, pghost: str, instance: str | None, database: str
) -> None:
    """What each one does there is in its own tests: here, only that nobody is refused."""
    with connect("postgres") as conn:
        port = conn.info.port
    found = _run(pghost, port, instance, database)
    assert [k for k, v in found.items() if "ForeignDatabase" in v] == []
    for name in ("archive prepare", "archive seal", "backup eligible", "upload pending"):
        assert found[name] == "", (name, found[name])


def test_the_cluster_of_the_tests_is_of_no_installation(connect: Connect, pghost: str) -> None:
    """KI1 (F5K1C-09): with the destination given by hand, neither the roles nor the migrations
    do anything in a cluster that is not that of their installation."""
    base = "ki_ajena"
    port = os.environ.get("PGPORT", "5432")
    given = {
        "KBOT_ADMIN_DSN": f"host={pghost} port={port} dbname=postgres user=postgres",
        "KBOT_DB_ADMIN_URL": f"postgresql+psycopg://postgres@/{base}?host={pghost}&port={port}",
    }
    roles = "SELECT string_agg(r::text, ',' ORDER BY rolname) FROM pg_authid AS r"
    with connect("postgres") as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {base} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {base} OWNER kbot_owner")
        try:
            before = admin.execute(roles).fetchone()
            for tool in (("kbot.ops.bootstrap", "sql/roles.sql"), ("alembic", "upgrade", "head")):
                done = subprocess.run(
                    [sys.executable, "-m", *tool],
                    cwd=ROOT,
                    env=os.environ | given,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
                assert done.returncode != 0 and "not that of kucoin" in done.stderr, tool
            assert admin.execute(roles).fetchone() == before
            with connect("postgres", dbname=base) as conn:
                made = conn.execute(
                    "SELECT count(*) FROM pg_class WHERE relnamespace IN"
                    " (SELECT oid FROM pg_namespace WHERE nspname !~ '^(pg_|information_schema)')"
                ).fetchone()
            assert made == (0,)
        finally:
            admin.execute(f"DROP DATABASE IF EXISTS {base} WITH (FORCE)")
