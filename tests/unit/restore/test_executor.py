"""The side of ``kbot_restore`` (E4c-4a, point 3): which identifiers reach the name of a unit,
the inputs it builds from root's plan, and the result it leaves when the plan cannot be
read. The ten steps themselves are in tests/db/test_restore.py."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from kbot.restore import executor, pedidos, politica
from kbot.restore.__main__ import main


@pytest.mark.parametrize(
    ("identifier", "valid"),
    [
        ("20261204T101500Z-1a2b3c4d", True),
        ("ensayo-20261205T040500Z", True),
        ("sonda", True),
        ("../pedidos", False),
        ("20261204T101500Z-1a2b3c4d.parcial", False),
        ("ensayo-x", False),
        ("", False),
    ],
)
def test_only_known_identifiers_name_a_run(identifier: str, valid: bool) -> None:
    assert executor.valid_id(identifier) is valid


def test_the_command_refuses_any_other_identifier() -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["ejecutar", "../pedidos"])
    assert stopped.value.code == 2


@pytest.mark.parametrize(
    ("head", "roles"),
    [
        (politica.CURRENT, executor.REPO / "sql" / "roles.sql"),
        ("0004", executor.REPO / "sql" / "historico" / "0004" / "roles.sql"),
    ],
)
def test_the_inputs_are_the_files_of_the_plan_and_the_policy_of_the_head_of_the_copy(
    tmp_path: Path, head: str, roles: Path
) -> None:
    """E4C4-31: the expectations are those of the head of the hot copy."""
    wanted = {"nombre": "caliente-x", "versiones": {"alembic": [head]}}
    manifest = tmp_path / "caliente.manifiesto.json"
    manifest.write_text(json.dumps(wanted), encoding="utf-8")
    day = tmp_path / "dia.manifiesto.json"
    day.write_text(json.dumps({"dia": "2026-11-22"}), encoding="utf-8")
    plan = {
        "tipo": "integral",
        "muestra": False,
        "caliente": {"volcado": str(tmp_path / "caliente.volcado"), "manifiesto": str(manifest)},
        "globales": str(tmp_path / "globales.volcado"),
        "copias_de_dia": {
            "2026-11-22": {"volcado": str(tmp_path / "dia.volcado"), "manifiesto": str(day)}
        },
        "parquet": {"g": str(tmp_path / "g")},
    }
    found = executor.inputs_from_plan(plan)
    policy = politica.for_head(head, executor.REPO)
    assert found.manifest == wanted
    assert found.day_copies[date(2026, 11, 22)].manifest == {"dia": "2026-11-22"}
    assert found.roles_sql == roles and found.roles_sql.is_file()
    assert found.catalog_json == policy.catalog_json and found.catalog_json.is_file()
    assert found.allowed_grants == policy.grants and found.allowed_grants
    assert (found.attributes, found.tolerated) == (policy.attributes, policy.tolerated)
    assert found.login_roles == policy.login_roles
    assert found.globals_sql == tmp_path / "globales.volcado" and found.sample is False


def test_a_plan_that_cannot_be_read_leaves_a_failed_result(tmp_path: Path) -> None:
    paths = pedidos.Paths(image=tmp_path / "imagen", restore=tmp_path / "restore")
    paths.isolated.mkdir(parents=True)
    (paths.inputs / "sonda").mkdir(parents=True)
    (paths.inputs / "sonda" / executor.PLAN).write_text(
        json.dumps({"formato": executor.PLAN_FORMAT, "id": "otro"}), encoding="utf-8"
    )
    result = executor.execute("sonda", paths)
    assert result["estado"] == "fallida" and result["error"]["paso"] == "plan"
    kept = json.loads((paths.isolated / "sonda.json").read_text(encoding="utf-8"))
    assert kept == result
