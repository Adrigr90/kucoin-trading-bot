"""The guard of every connection (02 §7.11.2, KI1), without PostgreSQL. With it, against the
bases that there may be, in ``tests/db/test_instancia_db.py``."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from kbot.core.instancia import INSTANCES
from kbot.db import conexion
from tests.unit.sim.reglas import rechaza

KUCOIN, KRAKEN = INSTANCES["kucoin"], INSTANCES["kraken"]


class Falsa:
    def __init__(self, row: object = None, error: Exception | None = None) -> None:
        self.row, self.error = row, error
        self.closed = self.rolled_back = False
        self.asked: list[str] = []

    def execute(self, query: str) -> Falsa:
        self.asked.append(query)
        if self.error is not None:
            raise self.error
        return self

    def fetchone(self) -> object:
        return self.row

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("row", "error", "message"),
    [
        (("kucoin",), None, "is of 'kucoin', not of 'kraken'"),
        (("Kraken",), None, "is of 'Kraken', not of 'kraken'"),
        (None, None, "is of None, not of 'kraken'"),
        (None, psycopg.errors.UndefinedTable("market.exchange"), "does not say of which exchange"),
    ],
)
def test_only_the_base_that_says_its_name_is_opened(
    monkeypatch: pytest.MonkeyPatch, row: Any, error: Exception | None, message: str
) -> None:
    fake = Falsa(row, error)
    monkeypatch.setattr(psycopg, "connect", lambda dsn, autocommit: fake)
    with rechaza("KI1", conexion.ForeignDatabase, message):
        conexion.connect("dsn", instance=KRAKEN)
    assert fake.closed and len(fake.asked) == 1


def test_another_error_closes_it_too_and_is_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Falsa(error=psycopg.errors.InsufficientPrivilege("market.exchange"))
    monkeypatch.setattr(psycopg, "connect", lambda dsn, autocommit: fake)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conexion.connect("dsn", instance=KRAKEN)
    assert fake.closed


@pytest.mark.parametrize("autocommit", [False, True])
def test_the_connection_is_given_without_a_transaction_open(
    monkeypatch: pytest.MonkeyPatch, autocommit: bool
) -> None:
    fake, asked = Falsa(("kraken",)), []

    def opens(dsn: str, autocommit: bool) -> Falsa:
        asked.append((dsn, autocommit))
        return fake

    monkeypatch.setattr(psycopg, "connect", opens)
    assert conexion.connect("dsn", autocommit, KRAKEN) is fake  # type: ignore[comparison-overlap]
    assert asked == [("dsn", autocommit)] and fake.rolled_back and not fake.closed


@pytest.mark.parametrize(
    ("row", "whose"),
    [
        ((5432, "/srv/kbot/postgresql/18/main"), KUCOIN),
        ((5434, "/srv/kbot/kraken/postgresql/18/kraken"), KRAKEN),
        ((5432, "/srv/kbot/kraken/postgresql/18/kraken"), None),
        ((5434, "/srv/kbot/postgresql/18/main"), None),
        ((5433, "/srv/kbot/restore/aislado/x/cluster"), None),
        (None, None),
    ],
)
def test_before_there_is_a_table_the_cluster_says_it(row: Any, whose: object) -> None:
    """The port and the directory, both: a cluster of another with this port is not ours."""
    for instance in (KUCOIN, KRAKEN):
        if instance is whose:
            conexion.check_cluster(Falsa(row), instance)  # type: ignore[arg-type]
        else:
            with rechaza("KI1", conexion.ForeignDatabase, f"not that of {instance.name}"):
                conexion.check_cluster(Falsa(row), instance)  # type: ignore[arg-type]
