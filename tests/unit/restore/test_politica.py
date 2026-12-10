"""The expectations of a restore by the head of its hot copy (E4C4-31): the current head is
checked against the installed code, 0004 against its snapshot, which is what Git had at the
base commit, and any other head is refused. The later roles are tolerated only with their
own attributes. The restores themselves, with PostgreSQL, are in tests/db/test_restore_heads.py.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from kbot.db.roles import LOGIN_ROLES, RETIRE, UPLOAD
from kbot.ops import pgcheck
from kbot.restore import executor, pedidos, politica

REPO = Path(__file__).resolve().parents[3]
SNAPSHOT = REPO / "sql" / "historico" / "0004"
BASE = "16ba003"


def _git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True).stdout


def test_the_current_head_is_the_last_migration() -> None:
    """A new migration must say how the copies of its head are checked."""
    revisions = [
        re.search(r'^revision = "(\w+)"', path.read_text(encoding="utf-8"), re.MULTILINE)
        for path in sorted((REPO / "migrations" / "versions").glob("0*.py"))
    ]
    assert [m.group(1) for m in revisions if m][-1] == politica.CURRENT
    assert politica.CURRENT not in politica.HISTORICAL


@pytest.mark.parametrize("name", ["roles.sql", "security_definer_catalog.json"])
def test_the_snapshot_files_are_those_of_git_at_the_base(name: str) -> None:
    assert (SNAPSHOT / name).read_bytes() == _git("show", f"{BASE}:sql/{name}")


def test_the_snapshot_policy_is_that_of_the_code_at_the_base(tmp_path: Path) -> None:
    """Attributes, login roles and the role matrix, read from the code of the base itself."""
    with tarfile.open(
        fileobj=io.BytesIO(_git("archive", "--format=tar", BASE, "src", "tools"))
    ) as tar:
        tar.extractall(tmp_path, filter="data")
    probe = (
        "import json\n"
        "from kbot.db import roles\n"
        "from kbot.ops import pgcheck\n"
        "from tools.grant_policy import ALLOWED_GRANTS\n"
        "print(json.dumps({'atributos': {k: list(v) for k, v in"
        " pgcheck.EXPECTED_ATTRIBUTES.items()}, 'roles_con_login': list(roles.LOGIN_ROLES),"
        " 'permisos': sorted([g.role, g.privilege, g.kind, g.target] for g in ALLOWED_GRANTS)}))"
    )
    separator = ";" if sys.platform == "win32" else ":"
    done = subprocess.run(
        [sys.executable, "-c", probe],
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PYTHONPATH": f"{tmp_path / 'src'}{separator}{tmp_path}",
            "PATH": "",
            "SYSTEMROOT": "C:\\Windows",
        },
    )
    snapshot = json.loads((SNAPSHOT / "politica.json").read_text(encoding="utf-8"))
    assert snapshot["cabeza"] == "0004" and snapshot["base"] == BASE
    assert {k: snapshot[k] for k in ("atributos", "roles_con_login", "permisos")} == json.loads(
        done.stdout
    )


def test_a_copy_of_the_current_head_has_the_installed_expectations() -> None:
    policy = politica.for_manifest({"versiones": {"alembic": [politica.CURRENT]}}, REPO)
    assert policy.roles_sql == REPO / "sql" / "roles.sql"
    assert policy.catalog_json == REPO / "sql" / "security_definer_catalog.json"
    assert policy.grants == pgcheck.policy_grants(REPO)
    assert policy.attributes == pgcheck.EXPECTED_ATTRIBUTES
    assert policy.login_roles == LOGIN_ROLES and policy.tolerated == {}


def test_a_copy_of_0004_has_its_own_and_tolerates_only_the_later_roles() -> None:
    policy = politica.for_manifest({"versiones": {"alembic": ["0004"]}}, REPO)
    assert policy.roles_sql == SNAPSHOT / "roles.sql"
    assert policy.catalog_json == SNAPSHOT / "security_definer_catalog.json"
    assert RETIRE not in policy.attributes and UPLOAD not in policy.attributes
    assert set(policy.login_roles) == set(LOGIN_ROLES) - {RETIRE, UPLOAD}
    assert policy.tolerated == {
        RETIRE: pgcheck.EXPECTED_ATTRIBUTES[RETIRE],
        UPLOAD: pgcheck.EXPECTED_ATTRIBUTES[UPLOAD],
    }
    assert not any(role in (RETIRE, UPLOAD) for role, _, _, _ in policy.grants)
    signatures = {f["signature"] for f in json.loads(policy.catalog_json.read_text("utf-8"))}
    assert "market.retire_day(date)" in signatures
    assert not any("deletion" in s or "make_eligible" in s for s in signatures)


@pytest.mark.parametrize(
    "manifest",
    [
        {},
        {"versiones": {}},
        {"versiones": {"alembic": []}},
        {"versiones": {"alembic": ["0004", "0005"]}},
        {"versiones": {"alembic": ["0003"]}},
        {"versiones": {"alembic": ["0006"]}},
        {"versiones": {"alembic": "0005"}},
    ],
)
def test_a_copy_of_any_other_head_is_refused(manifest: dict[str, object]) -> None:
    with pytest.raises(politica.UnknownHead):
        politica.for_manifest(manifest, REPO)


def test_a_snapshot_that_says_another_head_is_refused(tmp_path: Path) -> None:
    copy = tmp_path / "sql" / "historico" / "0004"
    copy.mkdir(parents=True)
    data = json.loads((SNAPSHOT / "politica.json").read_text(encoding="utf-8"))
    (copy / "politica.json").write_text(json.dumps({**data, "cabeza": "0005"}), "utf-8")
    with pytest.raises(politica.UnknownHead, match="says it is of"):
        politica.for_head("0004", tmp_path)


ROW = {
    name: (name, *attrs[:2], True, False, attrs[2])
    for name, attrs in pgcheck.EXPECTED_ATTRIBUTES.items()
}


def _rows(*names: str, **changed: tuple[object, ...]) -> list[tuple[object, ...]]:
    return [changed.get(name, ROW[name]) for name in names]


def test_a_later_role_is_tolerated_only_with_its_own_attributes() -> None:
    policy = politica.for_head("0004", REPO)
    old = sorted(policy.attributes)

    def check(rows: list[tuple[object, ...]]) -> list[str]:
        return pgcheck.attribute_problems(rows, policy.attributes, policy.tolerated)

    assert check(_rows(*old)) == []
    assert check(_rows(*old, RETIRE, UPLOAD)) == []
    altered = (UPLOAD, True, 9, True, False, ["statement_timeout=30s"])
    assert check(_rows(*old, UPLOAD, kbot_upload=altered)) == [
        f"{UPLOAD}: attributes (True, 9, ['statement_timeout=30s']),"
        f" expected {pgcheck.EXPECTED_ATTRIBUTES[UPLOAD]}"
    ]
    powerful = (UPLOAD, True, 2, True, True, ["statement_timeout=30s"])
    assert check(_rows(*old, UPLOAD, kbot_upload=powerful)) == [
        f"{UPLOAD} has a superuser-like attribute"
    ]
    assert check([*_rows(*old), ("kbot_other", True, 2, True, False, [])]) == [
        "unexpected role: kbot_other"
    ]
    assert check(_rows(*[n for n in old if n != "kbot_backup"])) == ["role missing: kbot_backup"]
    # The current head tolerates nothing: both later roles are required.
    assert pgcheck.attribute_problems(_rows(*old)) == [
        f"role missing: {RETIRE}",
        f"role missing: {UPLOAD}",
    ]


def test_a_plan_whose_hot_copy_has_an_unknown_head_leaves_a_failed_result(
    tmp_path: Path,
) -> None:
    paths = pedidos.Paths(image=tmp_path / "imagen", restore=tmp_path / "restore")
    paths.isolated.mkdir(parents=True)
    (paths.inputs / "sonda").mkdir(parents=True)
    manifest = tmp_path / "caliente.manifiesto.json"
    manifest.write_text(json.dumps({"versiones": {"alembic": ["0003"]}}), encoding="utf-8")
    plan = {
        "formato": executor.PLAN_FORMAT,
        "id": "sonda",
        "tipo": "integral",
        "muestra": False,
        "caliente": {"volcado": str(tmp_path / "caliente.volcado"), "manifiesto": str(manifest)},
        "copias_de_dia": {},
        "parquet": {},
    }
    (paths.inputs / "sonda" / executor.PLAN).write_text(json.dumps(plan), encoding="utf-8")
    result = executor.execute("sonda", paths)
    assert result["estado"] == "fallida" and result["error"]["paso"] == "plan"
    assert "UnknownHead" in result["error"]["mensaje"]
