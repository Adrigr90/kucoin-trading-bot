"""The two installations (02 §7.11.2): their values, and that every tool takes them from here."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

import pytest

from kbot.core import instancia
from kbot.core.instancia import INSTANCES, UnknownInstance, current, named
from kbot.db import roles

SRC = Path(instancia.__file__).parents[1]


def test_without_a_name_it_is_kucoins_with_the_values_that_are_installed() -> None:
    """KI2: those of v0.2.19, written here one by one."""
    kucoin = current({})
    assert kucoin is INSTANCES["kucoin"] is current({"KBOT_INSTANCIA": "kucoin"})
    assert (kucoin.name, kucoin.cluster, kucoin.port, kucoin.database) == (
        "kucoin",
        "main",
        5432,
        "kbot",
    )
    assert kucoin.code.as_posix() == "/opt/kbot" and kucoin.data.as_posix() == "/srv/kbot"
    assert (kucoin.prefix, kucoin.suffix) == ("", "")
    assert (kucoin.requests, kucoin.saving) == (45_000, 40_000)
    assert kucoin.dsn("kbot_ingest") == "host=/var/run/postgresql dbname=kbot user=kbot_ingest"
    assert kucoin.admin_url == "postgresql+psycopg://postgres@/kbot?host=/var/run/postgresql"
    assert kucoin.cluster_data.as_posix() == "/srv/kbot/postgresql/18/main"


def test_krakens() -> None:
    kraken = current({"KBOT_INSTANCIA": "kraken"})
    assert (kraken.name, kraken.cluster, kraken.port, kraken.database) == (
        "kraken",
        "kraken",
        5434,
        "kbot_kraken",
    )
    assert kraken.code.as_posix() == "/opt/kbot-kraken"
    assert kraken.data.as_posix() == "/srv/kbot/kraken"
    assert (kraken.prefix, kraken.suffix) == ("kraken/", "-kraken")
    assert (kraken.requests, kraken.saving) == (4_000, 3_500)
    assert (
        kraken.dsn("kbot_ingest")
        == "host=/var/run/postgresql port=5434 dbname=kbot_kraken user=kbot_ingest"
    )
    assert (
        kraken.admin_url
        == "postgresql+psycopg://postgres@/kbot_kraken?host=/var/run/postgresql&port=5434"
    )
    assert kraken.cluster_data.as_posix() == "/srv/kbot/kraken/postgresql/18/kraken"


@pytest.mark.parametrize("name", ["", "Kraken", "kraken ", "kucoin-2", "main"])
def test_an_unknown_name_stops_the_tool(name: str) -> None:
    """An empty value too: somebody wrote the variable and left it without one."""
    with pytest.raises(UnknownInstance):
        current({"KBOT_INSTANCIA": name})
    with pytest.raises(UnknownInstance):
        named(name)


def test_they_share_nothing_that_has_to_be_apart() -> None:
    kucoin, kraken = INSTANCES["kucoin"], INSTANCES["kraken"]
    for what in ("name", "cluster", "port", "database", "code", "data", "run", "prefix", "suffix"):
        assert getattr(kucoin, what) != getattr(kraken, what), what
    assert 5433 not in (kucoin.port, kraken.port), "it is the restores'"
    assert kucoin.requests + kraken.requests <= 49_000  # KI4, of the 50,000 of Oracle


def test_kbot_kraken_lets_in_the_roles_that_need_it() -> None:
    """KI5, and KuCoin's the ones of always."""
    text = (SRC.parents[1] / "sql" / "roles.sql").read_text(encoding="utf-8")
    kraken = roles.database_of(text, INSTANCES["kraken"])
    assert roles.database_of(text, INSTANCES["kucoin"]) == text
    granted = re.search(r"GRANT CONNECT ON DATABASE kbot_kraken TO([^;]*);", kraken)
    assert granted is not None
    assert {r.strip() for r in granted[1].split(",")} == {
        "kbot_ingest",
        "kbot_archive",
        "kbot_retire",
        "kbot_backup",
        "kbot_upload",
        "kbot_strategy",
        "kbot_risk",
        "kbot_broker",
        "kbot_watchdog",
    }
    assert "CREATE DATABASE kbot_kraken OWNER kbot_owner;" in kraken
    assert "REVOKE ALL ON DATABASE kbot_kraken FROM PUBLIC;" in kraken
    assert not re.search(r"DATABASE kbot\b(?!_)", kraken)
    assert set(roles.connect_roles(instance=INSTANCES["kucoin"])) == set(roles.LOGIN_ROLES)


# --- nothing written anywhere else ------------------------------------------------------------

WRITTEN = re.compile(
    r"/srv/kbot|/opt/kbot|/run/kbot|/run/postgresql|\bdbname=|\bport=\d|^kbot$|kbot_kraken|-kraken\b"
)
# What a file may say, and why. A line that is not needed any more has to go.
ALLOWED = {
    # the isolated cluster of a restore, and what its unit must not see
    ("restore/cluster.py", " dbname="): 1,
    ("restore/executor.py", "/run/postgresql"): 1,
    ("restore/orchestrator.py", "/run/kbot-ensayo"): 1,  # with the suffix of the instance
    # pg_dump and its family take the DSN of the instance
    ("backup/local.py", "--dbname="): 3,
    ("restore/steps.py", "--dbname="): 1,
    ("backup/local.py", "kbot"): 1,  # the version of the code, in the manifest
    ("ingest/comisiones.py", "kbot"): 1,  # the User-Agent
    ("kraken/rest.py", "kbot-kraken-rest.lock"): 1,  # without the variable of its unit
    ("ops/consumo.py", "/srv/kbot"): 1,  # the volume, of the whole server
    # the processes of the simulated, that only KuCoin's installation has
    ("procesos/__main__.py", " dbname="): 1,
    ("strategies/__main__.py", " dbname="): 1,
    ("watchdog/__main__.py", " dbname="): 1,
}
CONNECT = {
    "db/conexion.py": 1,
    "ops/bootstrap.py": 1,  # before there is a table: it looks at the cluster
    "ops/netcheck.py": 1,  # it proves that a role gets in, and reads nothing
    "restore/executor.py": 1,  # it proves that it cannot get into production
    "restore/steps.py": 1,  # the isolated cluster
    "procesos/__main__.py": 1,
    "strategies/__main__.py": 1,
    "watchdog/__main__.py": 1,
}


def _files() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC.rglob("*.py")):
        name = PurePosixPath(path.relative_to(SRC)).as_posix()
        if name != "core/instancia.py":
            yield name, ast.parse(path.read_text(encoding="utf-8"))


def _strings(tree: ast.Module) -> Iterator[str]:
    """Every string of the code but its documentation."""
    said = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in said:
            yield node.value


def test_no_path_and_no_database_is_written_outside_of_here() -> None:
    found: dict[tuple[str, str], int] = {}
    for name, tree in _files():
        for text in _strings(tree):
            if WRITTEN.search(text):
                found[(name, text)] = found.get((name, text), 0) + 1
    assert found == ALLOWED


def test_every_connection_looks_first_at_whose_base_it_is() -> None:
    """KI1: ``psycopg.connect`` is only in the guard and in what has no such base."""
    found: dict[str, int] = {}
    for name, tree in _files():
        for node in ast.walk(tree):
            opens = isinstance(node, ast.Attribute) and node.attr == "connect"
            if opens and isinstance(node.value, ast.Name) and node.value.id == "psycopg":
                found[name] = found.get(name, 0) + 1
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "psycopg":
                assert "connect" not in {a.name for a in node.names}, name
    assert found == CONNECT
