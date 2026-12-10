"""``strategy_version`` (02 §12.3.3): the hashes of the parameters of the three approved
fichas, the text of a version, and no version with uncommitted changes."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from kbot.core.jcs import canonicalize
from kbot.strategies.breakout import Breakout, BreakoutParams
from kbot.strategies.mean_reversion import MeanReversion
from kbot.strategies.trend import Trend, TrendParams
from kbot.strategies.version import (
    NoVersion,
    code_identity,
    params_hash,
    repository_commit,
    risk_version,
    risk_version_of,
    strategy_version,
)

APPROVED = {  # 02 §12.3.4 to §12.3.6, approved by the owner on 20 November 2026
    "tendencia": "8866b51449f119568d5012acb47487d37d411b66fda8d615661564b144fa36d3",
    "breakout": "eac620fee86fed9ae4e3f5eeee8ded14986311445ccd71843bf5597d6ae94917",
    "reversion_media": "adee5c8a2a900e797bf62abbc22aef3f441de36ffd79e4425f72a7087bad63d1",
}
REGIME = (
    '"regimen":{"adx":14,"adx_rango":"20","adx_tendencia":"25","atr":14,"bollinger":20,'
    '"bollinger_k":"2","compresion_menor_que":"80","expansion_mayor_que":"80","ventana":100}'
)


def test_the_hashes_of_the_three_fichas_are_the_approved_ones() -> None:
    for ficha in (Trend(), Breakout(), MeanReversion()):
        assert ficha.params_hash() == APPROVED[ficha.family]


def test_the_canonical_parameters_of_the_trend() -> None:
    text = canonicalize(TrendParams().as_json()).decode("utf-8")
    assert text == (
        '{"arrastre":{"multiplo_atr":"3"},"contexto":{"ema_lenta":50,"ema_rapida":20},'
        '"ejecucion":{"velas":4},"familia":"tendencia",'
        + REGIME
        + ',"senal":{"atr":14,"ema_lenta":50,"ema_rapida":20,"macd":[12,26,9],"retroceso":5},'
        '"stop":{"multiplo_atr":"2"},'
        '"temporalidades":{"contexto":"4h","ejecucion":"15m","senal":"1h"}}'
    )


def test_any_parameter_changes_the_hash() -> None:
    approved = BreakoutParams()
    changed = replace(approved, relative_volume_min=Decimal("1.6"))
    assert params_hash(changed.as_json()) != params_hash(approved.as_json())


def test_the_text_of_a_version() -> None:
    commit = "0123456789abcdef0123456789abcdef01234567"
    params = TrendParams().as_json()
    assert strategy_version(commit, params) == f"{commit}+{APPROVED['tendencia']}"
    for wrong in (commit[:39], commit.upper(), commit[:39] + "g"):
        with pytest.raises(ValueError, match="40 lowercase"):
            strategy_version(wrong, params)


def git(repository: Path, *arguments: str) -> str:
    executable = shutil.which("git")
    assert executable is not None, "the tests of the version need git"
    done = subprocess.run(
        [executable, "-C", str(repository), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def test_the_commit_of_a_repository_and_no_version_with_uncommitted_changes(
    tmp_path: Path,
) -> None:
    git(tmp_path, "init", "--quiet")
    (tmp_path / "ficha.py").write_text("A = 1\n", encoding="utf-8")
    git(tmp_path, "add", "ficha.py")
    git(
        tmp_path,
        "-c",
        "user.name=kbot",
        "-c",
        "user.email=kbot@example.invalid",
        "commit",
        "-q",
        "-m",
        "x",
    )
    head = git(tmp_path, "rev-parse", "HEAD")
    assert repository_commit(tmp_path) == head
    (tmp_path / "notas.txt").write_text("not followed by git\n", encoding="utf-8")
    assert repository_commit(tmp_path) == head  # an untracked file is no change
    (tmp_path / "ficha.py").write_text("A = 2\n", encoding="utf-8")
    with pytest.raises(NoVersion, match="uncommitted"):
        repository_commit(tmp_path)


def commit_all(repository: Path, message: str) -> str:
    git(repository, "add", "-A")
    git(
        repository,
        "-c",
        "user.name=kbot",
        "-c",
        "user.email=kbot@example.invalid",
        "commit",
        "-q",
        "-m",
        message,
    )
    return git(repository, "rev-parse", "HEAD")


def put(repository: Path, name: str, text: str) -> None:
    path = repository / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def code_repository(root: Path) -> str:
    git(root, "init", "--quiet")
    put(root, "src/kbot/estrategia.py", "A = 1\n")
    put(root, "pyproject.toml", "[project]\nname = 'kbot'\n")
    put(root, "uv.lock", "version = 1\n")
    return commit_all(root, "C")


def test_the_code_identity_ignores_a_publication_and_sees_the_code(tmp_path: Path) -> None:
    """F4E4-17: a set, its record, its approval, a report, a migration, a tool or a test
    leave the identity as it was; a change of ``src/``, ``pyproject.toml`` or ``uv.lock``
    changes it."""
    code = code_identity(tmp_path, code_repository(tmp_path))
    for name in (
        "config/riesgo/parametros_v1.json",
        "config/riesgo/aprobados.json",
        "docs/informes/calibracion/registro_v1.json",
        "migrations/versions/0009_aprobacion.sql",
        "tools/calibrar_riesgo.py",
        "tests/unit/test_x.py",
    ):
        put(tmp_path, name, "{}\n")
        assert code_identity(tmp_path, commit_all(tmp_path, f"P {name}")) == code, name
    for name, text in (
        ("src/kbot/estrategia.py", "A = 2\n"),
        ("src/kbot/nuevo.py", "B = 1\n"),
        ("pyproject.toml", "[project]\nname = 'otro'\n"),
        ("uv.lock", "version = 2\n"),
    ):
        put(tmp_path, name, text)
        changed = code_identity(tmp_path, commit_all(tmp_path, f"R {name}"))
        assert changed != code, name
        code = changed


IDENTITY_IN_A_CHILD = (
    "import sys\n"
    "from pathlib import Path\n"
    "from kbot.strategies.version import code_identity\n"
    "print(code_identity(Path(sys.argv[1]), sys.argv[2]))\n"
)


@pytest.mark.parametrize(
    "environment",
    [
        {"PYTHONUTF8": "1"},
        # Not UTF-8: ASCII on Linux (the C locale, not coerced), cp1252 on Windows.
        {"PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "C", "LANG": "C"},
    ],
    ids=["utf-8", "locale"],
)
def test_the_code_identity_is_of_the_raw_bytes_of_git(
    tmp_path: Path, environment: dict[str, str]
) -> None:
    """F4E4-18: with a path that is not ASCII, the identity is the SHA-256 of the bytes git
    writes, the same with UTF-8 and with the encoding of the locale."""
    commit = code_repository(tmp_path)
    put(tmp_path, "src/kbot/señales.py", "A = 1\n")
    commit = commit_all(tmp_path, "señales")
    listing = subprocess.run(
        [
            shutil.which("git") or "git",
            "-C",
            str(tmp_path),
            "ls-tree",
            "-r",
            "-z",
            "--full-tree",
            commit,
            "--",
            "src",
            "pyproject.toml",
            "uv.lock",
        ],
        capture_output=True,
        check=True,
    ).stdout
    assert "señales".encode() in listing
    expected = hashlib.sha256(listing).hexdigest()
    assert code_identity(tmp_path, commit) == expected
    done = subprocess.run(
        [sys.executable, "-c", IDENTITY_IN_A_CHILD, str(tmp_path), commit],
        capture_output=True,
        check=False,
        env={**os.environ, **environment},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.decode("ascii").strip() == expected


def test_the_version_for_the_risk_of_a_strategy_version(tmp_path: Path) -> None:
    commit = code_repository(tmp_path)
    params = Trend().params.as_json()
    expected = f"{code_identity(tmp_path, commit)}+{APPROVED['tendencia']}"
    assert risk_version(code_identity(tmp_path, commit), params) == expected
    assert risk_version_of(tmp_path, strategy_version(commit, params)) == expected
    for wrong in (
        "",
        commit,
        f"{commit}+",
        f"{commit}+{'x' * 64}",
        f"{'g' * 40}+{APPROVED['tendencia']}",
    ):
        with pytest.raises(ValueError):
            risk_version_of(tmp_path, wrong)
    with pytest.raises(ValueError):
        risk_version("A" * 64, params)
    with pytest.raises(NoVersion):
        code_identity(tmp_path, "0" * 40)  # not a commit of the repository
    empty = tmp_path / "vacio"
    empty.mkdir()
    git(empty, "init", "--quiet")
    put(empty, "docs/nota.md", "x\n")
    with pytest.raises(NoVersion, match="no executable code"):
        code_identity(empty, commit_all(empty, "docs"))


def test_no_version_without_a_commit(tmp_path: Path) -> None:
    git(tmp_path, "init", "--quiet")
    with pytest.raises(NoVersion):
        repository_commit(tmp_path)
