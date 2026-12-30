"""The two programs that act before there is a table that says whose the base is, the roles and the
migrations, with a destination given by hand (02 §7.11.2, KI1; F5K1C-09): the variable chooses
where they go, never whether they look whose it is."""

from __future__ import annotations

import runpy
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy
from alembic import context

from kbot.core.instancia import INSTANCE, INSTANCES
from kbot.db import conexion
from kbot.ops import bootstrap

ROOT = Path(__file__).resolve().parents[3]
LOOK = "current_setting"
FOREIGN = INSTANCES["kraken"]  # the tests are KuCoin's


class Cluster:
    """A connection that says whose cluster it is and keeps what it is asked for."""

    def __init__(self, port: int, data: str) -> None:
        self.identity = (port, data)
        self.asked: list[str] = []

    def __enter__(self) -> Cluster:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def execute(self, query: object, *_: object) -> Cluster:
        self.asked.append(str(query))
        return self

    exec_driver_sql = execute

    def fetchone(self) -> tuple[int, str] | None:
        return self.identity if LOOK in self.asked[-1] else None


def _roles(cluster: Cluster, given: str | None, patch: pytest.MonkeyPatch) -> list[str]:
    went: list[str] = []
    if given is not None:
        patch.setenv("KBOT_ADMIN_DSN", given)
    patch.setattr(bootstrap.psycopg, "connect", lambda dsn, **_: went.append(dsn) or cluster)
    bootstrap.main([str(ROOT / "sql" / "roles.sql")])
    return went


def _migrations(cluster: Cluster, given: str | None, patch: pytest.MonkeyPatch) -> list[str]:
    went: list[str] = []
    cluster.connection = SimpleNamespace(driver_connection=cluster)  # type: ignore[attr-defined]
    if given is not None:
        patch.setenv("KBOT_DB_ADMIN_URL", given)
    engine = SimpleNamespace(begin=lambda: cluster)
    patch.setattr(sqlalchemy, "create_engine", lambda url, **_: went.append(url) or engine)
    for name, value in {
        "is_offline_mode": lambda: False,
        "configure": lambda **_: cluster.asked.append("the version table"),
        "begin_transaction": lambda: cluster,
        "run_migrations": lambda: cluster.asked.append("the migrations"),
    }.items():
        patch.setattr(context, name, value, raising=False)
    runpy.run_path(str(ROOT / "migrations" / "env.py"))
    return went


PROGRAMS = pytest.mark.parametrize("program", [_roles, _migrations])
Program = Callable[[Cluster, "str | None", pytest.MonkeyPatch], list[str]]


@pytest.fixture(autouse=True)
def _nothing_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KBOT_ADMIN_DSN", raising=False)
    monkeypatch.delenv("KBOT_DB_ADMIN_URL", raising=False)


@PROGRAMS
@pytest.mark.parametrize("given", [None, "given by hand"])
@pytest.mark.parametrize(
    "identity",
    [
        (FOREIGN.port, FOREIGN.cluster_data.as_posix()),
        (INSTANCE.port, FOREIGN.cluster_data.as_posix()),
        (FOREIGN.port, INSTANCE.cluster_data.as_posix()),
    ],
)
def test_the_cluster_of_another_is_refused_before_anything(
    program: Program,
    given: str | None,
    identity: tuple[int, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cluster = Cluster(*identity)
    with pytest.raises(conexion.ForeignDatabase):
        program(cluster, given, monkeypatch)
    assert len(cluster.asked) == 1 and LOOK in cluster.asked[0]


@PROGRAMS
@pytest.mark.parametrize("given", [None, "given by hand"])
def test_its_own_cluster_is_looked_at_and_it_goes_on(
    program: Program, given: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = Cluster(INSTANCE.port, INSTANCE.cluster_data.as_posix())
    went = program(cluster, given, monkeypatch)
    assert LOOK in cluster.asked[0] and len(cluster.asked) > 2
    assert len(went) == 1 and (given is None or went == [given])


def test_only_the_tests_can_take_the_check_away() -> None:
    """Nothing that an installation runs names the program of the tests that takes it away, nor
    that of the replay, which looks at the mark of a disposable base in its place."""
    allowed = {  # the recorder of before, in a cluster of tests; and the replay
        "migra.py": {"tools/grabador_de_antes.py"},
        "reproduccion.migra": {"tools/reproduccion/migra.py", "tools/reproduccion/reloj.py"},
    }
    for folder in ("src", "deploy", "migrations", "tools"):
        for path in (ROOT / folder).rglob("*"):
            if path.is_file() and path.suffix in {".py", ".sh", ".service", ".ini"}:
                text, name = path.read_text(encoding="utf-8"), path.relative_to(ROOT).as_posix()
                for program, by in allowed.items():
                    assert program not in text or name in by, f"{name} names {program}"


def test_the_migrations_of_a_replay_refuse_a_base_without_its_mark() -> None:
    code = (
        "import sys; sys.argv = ['x']\n"
        "from kbot.db import conexion\n"
        "from tools.reproduccion import migra, reloj\n"
        "class Base:\n"
        "    def execute(self, *_): return self\n"
        "    def fetchall(self): return [(mark, False)]\n"
        "    def fetchone(self): return None\n"
        "mark = reloj.MARCA; conexion.check_cluster(Base())\n"
        "mark = 'otra'\n"
        "try: conexion.check_cluster(Base())\n"
        "except reloj.RelojError: print('refused')\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert done.stdout.strip() == "refused", done.stderr
