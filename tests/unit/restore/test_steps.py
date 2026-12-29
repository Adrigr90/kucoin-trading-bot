"""The parts of the ten steps that need no database (02 §13.1, point 4, E4c-4a, point 3)."""

from __future__ import annotations

import time
from contextlib import nullcontext
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from kbot.core.instancia import INSTANCES, Instance
from kbot.db.roles import database_of
from kbot.ops import pgcheck
from kbot.restore import steps
from kbot.restore.cluster import Cluster
from kbot.restore.steps import StepFailed

ROLES = Path(__file__).resolve().parents[3] / "sql" / "roles.sql"


def _attribute_rows() -> list[tuple]:
    """The rows of ATTRIBUTES_QUERY of a cluster made exactly by roles.sql."""
    return [
        (name, login, limit, True, False, config)
        for name, (login, limit, config) in pgcheck.EXPECTED_ATTRIBUTES.items()
    ]


def test_the_database_part_of_roles_sql_creates_kbot_with_its_rights() -> None:
    part = steps.database_sql(ROLES.read_text(encoding="utf-8"))
    assert part.startswith("CREATE DATABASE kbot OWNER kbot_owner;")
    assert "REVOKE ALL ON DATABASE kbot FROM PUBLIC;" in part
    assert "CREATE ROLE" not in part, "the roles come from the copy of the global objects"


def test_the_global_objects_lose_only_the_grantor_postgres() -> None:
    """The lines of pg_dumpall 18 (7 Dec 2026): the memberships granted by postgres are
    granted by the isolated cluster's bootstrap superuser; nothing else changes."""
    text = (
        "CREATE ROLE kbot_backup;\n"
        "ALTER ROLE kbot_backup WITH NOSUPERUSER INHERIT NOCREATEROLE NOCREATEDB LOGIN;\n"
        "GRANT pg_read_all_data TO kbot_backup WITH INHERIT TRUE GRANTED BY postgres;\n"
        "GRANT kbot_a TO kbot_b WITH ADMIN OPTION GRANTED BY kbot_admin;\n"
        "-- GRANTED BY postgres;\n"
    )
    out = steps.globals_for_cluster(text)
    assert out.splitlines() == [
        "CREATE ROLE kbot_backup;",
        "ALTER ROLE kbot_backup WITH NOSUPERUSER INHERIT NOCREATEROLE NOCREATEDB LOGIN;",
        "GRANT pg_read_all_data TO kbot_backup WITH INHERIT TRUE;",
        "GRANT kbot_a TO kbot_b WITH ADMIN OPTION GRANTED BY kbot_admin;",
        "-- GRANTED BY postgres;",
    ]


def test_a_roles_sql_without_the_database_is_refused() -> None:
    with pytest.raises(ValueError, match="does not create the database"):
        steps.database_sql("CREATE ROLE x;")


class _Roles:
    """A connection to a cluster made by roles.sql."""

    def execute(self, sql: str) -> Any:
        rows: list[tuple] = [("kbot_restore", True, True)]  # its bootstrap superuser
        if sql == pgcheck.ATTRIBUTES_QUERY:
            rows = _attribute_rows()
        elif sql == "SELECT rolname FROM pg_roles":
            rows = [(name,) for name in pgcheck.EXPECTED_ATTRIBUTES]
        return _Filas(rows)


class _Filas(list):
    def fetchall(self) -> list[tuple]:
        return list(self)


@pytest.mark.parametrize("instance", INSTANCES.values(), ids=lambda i: i.name)
@pytest.mark.parametrize("integral", [False, True], ids=["ensayo", "integral"])
def test_each_installation_restores_into_its_own_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, instance: Instance, integral: bool
) -> None:
    """The one that the later steps connect to. The rehearsal of Kraken made KuCoin's, and did not
    find its own (27 Dec 2026)."""
    sent: list[bytes] = []
    monkeypatch.setattr(steps, "DATABASE", instance.database)
    monkeypatch.setattr(steps, "database_of", partial(database_of, instance=instance))
    monkeypatch.setattr(steps, "_psql", lambda *_, stdin=None: sent.append(stdin))
    everyone = tmp_path / "globals.sql"
    everyone.write_text("CREATE ROLE kbot_owner;\n", encoding="utf-8")
    inputs = steps.Inputs(
        kind="integral" if integral else "ensayo",
        hot=tmp_path / "hot",
        manifest={},
        roles_sql=ROLES,
        catalog_json=tmp_path / "catalog",
        allowed_grants=[],
        globals_sql=everyone if integral else None,
    )
    steps._roles(Cluster(tmp_path), lambda _: nullcontext(_Roles()), inputs)
    made = [
        line for text in sent for line in text.decode().splitlines() if "CREATE DATABASE" in line
    ]
    assert made == [f"CREATE DATABASE {instance.database} OWNER kbot_owner;"]


def test_the_isolated_policy_admits_its_bootstrap_superuser_and_nothing_more() -> None:
    rows = [*_attribute_rows(), ("kbot_restore", True, -1, True, True, [])]
    assert steps.isolated_role_problems(rows, "kbot_restore", []) == []
    # the check of production, with the same rows, keeps rejecting it (E4C4-05)
    production = pgcheck.attribute_problems(rows)
    assert "kbot_restore has a superuser-like attribute" in production
    assert "unexpected role: kbot_restore" in production


def test_the_isolated_policy_admits_postgres_only_as_production_has_it() -> None:
    rows = [*_attribute_rows(), ("kbot_restore", True, -1, True, True, [])]
    assert steps.isolated_role_problems(rows, "kbot_restore", [("postgres", True, True)]) == []
    assert steps.isolated_role_problems(rows, "kbot_restore", [("postgres", False, True)]) == [
        "postgres has not the attributes of production"
    ]


def test_the_isolated_policy_still_finds_any_other_power() -> None:
    rows = _attribute_rows()
    rows[0] = (rows[0][0], rows[0][1], rows[0][2], True, True, rows[0][5])  # a powerful owner
    rows.append(("kbot_restore", True, -1, True, True, []))
    problems = steps.isolated_role_problems(rows, "kbot_restore", [("intruso", True, True)])
    assert f"{rows[0][0]} has a superuser-like attribute" in problems
    assert "unexpected role in the isolated cluster: intruso" in problems


def test_the_isolated_policy_needs_its_bootstrap_superuser() -> None:
    problems = steps.isolated_role_problems(_attribute_rows(), "kbot_restore", [])
    assert problems == ["the bootstrap superuser kbot_restore is missing"]


def _excluded(days: list[str], generations: dict[str, str | None]) -> list[dict]:
    return [{"dia": d, "generacion": generations.get(d), "copia_de_dia": None} for d in days]


def test_the_sample_takes_the_newest_the_oldest_with_data_each_format_and_the_copies() -> None:
    names = ["2026-10-19", "2026-10-20", "2026-11-17", "2026-11-18", "2026-11-28", "2026-11-29"]
    generations = {d: f"g{i}" for i, d in enumerate(names)}
    formats = {"g0": "1", "g1": "1", "g2": "2", "g3": "2", "g4": "3", "g5": "3"}
    chosen = steps.choose_sample(
        _excluded(names, generations),
        with_rows={date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 28), date(2026, 11, 29)},
        formats=formats,
        delivered={date(2026, 10, 20)},
    )
    assert chosen == {
        date(2026, 11, 29),  # the two newest
        date(2026, 11, 28),
        date(2026, 11, 17),  # the oldest with data
        date(2026, 11, 18),  # the newest of format 2
        date(2026, 10, 20),  # the newest of format 1, and a delivered day copy
    }


def test_a_day_without_generation_is_in_the_sample_only_by_position_or_its_copy() -> None:
    names = ["2026-11-20", "2026-11-21", "2026-11-22"]
    chosen = steps.choose_sample(
        _excluded(names, {}), with_rows=set(), formats={}, delivered={date(2026, 11, 20)}
    )
    assert chosen == {date(2026, 11, 20), date(2026, 11, 21), date(2026, 11, 22)}


def test_the_seals_are_dropped_and_added_with_their_names_and_not_valid() -> None:
    drop = steps._seal_sql(date(2026, 11, 29), add=False)
    add = steps._seal_sql(date(2026, 11, 29), add=True)
    assert drop.count("DROP CONSTRAINT") == 12 and add.count("CHECK (false) NOT VALID") == 12
    assert (
        'ALTER TABLE market."candles_p20261129" ADD CONSTRAINT "candles_p20261129_sellada"'
        " CHECK (false) NOT VALID;" in add
    )


def test_a_step_that_fails_is_recorded_with_its_number() -> None:
    result: dict = {"pasos": []}
    with pytest.raises(StepFailed) as raised, steps._step(result, 4, "catalogo"):
        raise KeyError("x")
    assert raised.value.step == 4
    assert result["pasos"][0]["estado"] == "fallido"
    with steps._step(result, 5, "huellas"):
        pass
    assert result["pasos"][1]["estado"] == "bien"


class _Cluster:
    """A cluster that only records what is asked of it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.data = root / "cluster"
        self.superuser = "kbot_restore"
        self.created = self.halted = False

    def create(self) -> None:
        self.created = True

    def halt(self) -> None:
        self.halted = True

    def stop_quietly(self) -> None:
        pass

    def dsn(self, dbname: str = "kbot") -> str:
        return f"dbname={dbname}"


class _Connection:
    def __enter__(self) -> _Connection:
        return self

    def __exit__(self, *exc: object) -> None:
        pass


def _steps_without_a_database(
    monkeypatch: pytest.MonkeyPatch, on_permissions: object = None
) -> steps.Inputs:
    """The ten steps with every step that needs PostgreSQL standing in, each one well."""
    manifest = {"formato_catalogo": steps.local.CATALOG_FORMAT, "catalogo": "c", "tablas": {}}
    monkeypatch.setattr(steps.psycopg, "connect", lambda *a, **k: _Connection())
    monkeypatch.setattr(steps.local, "catalog_fingerprint", lambda conn: "c")
    for name in ("_roles", "_dump", "_included", "_reconcile"):
        monkeypatch.setattr(steps, name, lambda *a, **k: None)
    monkeypatch.setattr(steps, "_days", lambda *a, **k: {})

    def permissions(*arguments: object) -> None:
        if callable(on_permissions):
            on_permissions()

    monkeypatch.setattr(steps, "_permissions", permissions)
    return steps.Inputs(
        kind="ensayo",
        hot=Path("caliente.volcado"),
        manifest=manifest,
        roles_sql=ROLES,
        catalog_json=ROLES,
        allowed_grants=[],
    )


def test_without_the_floor_free_at_the_start_nothing_is_created(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """E4C4-09: the first check stops everything, the cluster included."""
    inputs = _steps_without_a_database(monkeypatch)
    cluster = _Cluster(tmp_path)
    result = steps.run(cluster, inputs, tmp_path, floor=100, free=lambda path: 99)  # type: ignore[arg-type]
    assert not cluster.created
    assert result["estado"] == "fallida"
    assert result["error"] == {
        "paso": "espacio",
        "mensaje": "the free space fell under 100 bytes",
        "espacio": True,
    }


def test_the_floor_reached_after_the_last_check_is_never_a_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """E4C4-09: the free space falls while the last steps run; the run that went well in
    every step is still fallida, and the cluster is stopped at once."""
    free = {"bytes": 1000}
    inputs = _steps_without_a_database(monkeypatch, lambda: free.update(bytes=10))
    cluster = _Cluster(tmp_path)
    result = steps.run(cluster, inputs, tmp_path, floor=100, free=lambda path: free["bytes"])  # type: ignore[arg-type]
    assert cluster.created and cluster.halted
    assert result["estado"] == "fallida" and result["error"]["espacio"] is True
    assert [s["estado"] for s in result["pasos"]] == ["bien"] * 9 + ["no_aplica"]


def test_a_breach_seen_only_by_the_watcher_counts(tmp_path: Path) -> None:
    """The watcher marks it and stops the cluster; the next check raises."""
    cluster = _Cluster(tmp_path)
    free = {"bytes": 1000}
    guard = steps.SpaceGuard(cluster, floor=100, interval=0.01, free=lambda path: free["bytes"])  # type: ignore[arg-type]
    with guard:
        free["bytes"] = 10
        deadline = time.monotonic() + 5
        while not guard.breached and time.monotonic() < deadline:
            time.sleep(0.01)
    assert guard.breached and cluster.halted
    free["bytes"] = 1000  # the space comes back: the breach is not forgotten
    with pytest.raises(StepFailed):
        guard.check()


def test_with_the_floor_free_all_along_the_run_ends_by_its_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inputs = _steps_without_a_database(monkeypatch)
    result = steps.run(_Cluster(tmp_path), inputs, tmp_path, floor=100, free=lambda path: 1000)  # type: ignore[arg-type]
    assert result["estado"] == "completa" and "error" not in result
