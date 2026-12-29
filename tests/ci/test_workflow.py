"""CI workflow rules and acceptance test F1-A10.

F1-A10: the repository is public (P2) and GitHub's standard hosted runners are free in public
repositories (spec 02 §16, GitHub billing documentation). The CI checks both conditions:
the repository visibility that GitHub reports in the event of the run, and that only
standard runners are used. Every action is pinned to a full commit SHA (supply chain, 02 §9).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest

from tools.partes_db import SEGUNDOS, SIMULADO, ficheros, partes

# ubuntu-24.04-arm: the standard aarch64 runner, free for public repositories too
# (P-F3-3, verified by the reviewer on 16 Nov 2026): F3-A3 runs on it.
STANDARD_RUNNERS = {"ubuntu-24.04", "ubuntu-22.04", "ubuntu-latest", "ubuntu-24.04-arm"}
VISIBILITY_WIRING = "KBOT_REPO_VISIBILITY: ${{ github.event.repository.visibility }}"


def repository_visibility_problem(visibility: str | None) -> str | None:
    """F1-A10 holds only for a public repository: standard runners are free only there."""
    if visibility == "public":
        return None
    return f"F1-A10 needs a public repository; GitHub reports {visibility!r}"


@pytest.mark.parametrize(
    ("visibility", "passes"),
    [("public", True), ("private", False), ("internal", False), ("", False), (None, False)],
)
def test_f1_a10_visibility_rule(visibility: str | None, passes: bool) -> None:
    assert (repository_visibility_problem(visibility) is None) is passes


def test_f1_a10_the_repository_is_public(ci_environment: Callable[[str], str]) -> None:
    visibility = ci_environment("KBOT_REPO_VISIBILITY")
    assert repository_visibility_problem(visibility) is None, visibility


def test_f1_a10_the_workflow_reports_the_visibility(workflows: dict[str, str]) -> None:
    assert any(VISIBILITY_WIRING in text for text in workflows.values())


@pytest.fixture(scope="module")
def workflows(repo_root: Path) -> dict[str, str]:
    folder = repo_root / ".github" / "workflows"
    files = sorted(folder.glob("*.yml")) + sorted(folder.glob("*.yaml"))
    assert files, "no workflow files found"
    return {path.name: path.read_text(encoding="utf-8") for path in files}


def test_f1_a10_only_standard_runners(workflows: dict[str, str]) -> None:
    for name, text in workflows.items():
        runners = re.findall(r"^\s*runs-on:\s*(\S+)\s*$", text, re.MULTILINE)
        assert runners, f"{name}: no runs-on found"
        assert set(runners) <= STANDARD_RUNNERS, f"{name}: {runners}"


def test_actions_are_pinned_to_commit_shas(workflows: dict[str, str]) -> None:
    for name, text in workflows.items():
        for action in re.findall(r"^\s*(?:-\s*)?uses:\s*(\S+)", text, re.MULTILINE):
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", action), f"{name}: {action}"


def test_workflow_token_is_read_only(workflows: dict[str, str]) -> None:
    for name, text in workflows.items():
        assert re.search(r"^permissions:\s*\n\s+contents:\s*read\s*$", text, re.MULTILINE), name


def test_every_test_of_postgresql_runs_in_one_job(
    workflows: dict[str, str], repo_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The jobs that share them name every part, once, and each file is in one of them."""
    text = "".join(workflows.values())
    named = re.findall(r"tools\.partes_db (\d+/\d+)\)", text)
    if "tools.partes_db ${{ matrix.parte }})" in text:
        named += re.findall(r"\d+/\d+", "".join(re.findall(r"^ +parte: \[(.*)\]$", text, re.M)))
    asked = sorted(tuple(part.split("/")) for part in named)
    n = len(asked)
    assert n and asked == [(str(k), str(n)) for k in range(1, n + 1)], asked
    monkeypatch.chdir(repo_root)
    files = {p.relative_to(repo_root).as_posix() for p in (repo_root / "tests/db").glob("test_*")}
    found = [name for part in partes(ficheros(), n) for name in part]
    assert sorted(found) == sorted(files)


def test_every_test_of_the_simulator_runs_in_the_base_of_kraken(
    workflows: dict[str, str], repo_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "".join(workflows.values())
    assert text.count('tools.partes_db "$MITAD" --kraken)') == 1
    (named,) = re.findall(r"^ +mitad: \[(.*)\]$", text, re.M)
    asked = re.findall(r"(\d+)/(\d+)", named)
    n = len(asked)
    assert n and asked == [(str(k), str(n)) for k in range(1, n + 1)], asked
    monkeypatch.chdir(repo_root)
    found = [name for part in partes(ficheros(kraken=True), n) for name in part]
    assert sorted(found) == sorted(f"tests/db/{name}" for name in SIMULADO)


def test_each_of_those_jobs_has_the_whole_history(workflows: dict[str, str]) -> None:
    """The tests of the restore take old commits, and any part may have them."""
    jobs = [
        job
        for text in workflows.values()
        for job in re.split(r"^  (?=[\w-]+:$)", text, flags=re.MULTILINE)
        if "tools.partes_db" in job
    ]
    assert len(jobs) > 1
    for job in jobs:
        assert re.search(r"^ +fetch-depth: 0\b", job, re.MULTILINE), job.splitlines()[0]


def test_the_slowest_file_is_not_beside_the_other_tests(
    repo_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It takes most of its job, and the job of the first part also runs those without a base."""
    monkeypatch.chdir(repo_root)
    found = ficheros()
    slowest = max(found, key=lambda name: found[name])
    assert slowest in partes(found, 4)[-1]
    assert {f"tests/db/{name}" for name, s in SEGUNDOS.items() if s >= 600} <= set(found)


def test_the_parts_weigh_about_the_same() -> None:
    weights = {f"test_{k}.py": k * k % 97 + 1 for k in range(60)}
    parts = partes(weights, 3)
    assert sorted(name for part in parts for name in part) == sorted(weights)
    totals = [sum(weights[name] for name in part) for part in parts]
    assert max(totals) - min(totals) <= max(weights.values()), totals
