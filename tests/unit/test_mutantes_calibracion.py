"""The mutants of the calibration (02 §6.11.13): each one changes what it says, and only what a
test compares catches it."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from tools import mutantes_calibracion as tool
from tools.mutantes_riesgo import RULE_KIND, Edit, Mutant

ALL = (*tool.MUTANTS, *tool.SQL)


def _tests_of(mutant: Mutant) -> set[str]:
    names = set()
    for path in tool._tests(mutant):
        tree = ast.parse((tool.REPO / path).read_text(encoding="utf-8"))
        names |= {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    return names


@pytest.mark.parametrize("mutant", ALL, ids=lambda m: m.label.split()[0])
def test_each_mutant_changes_its_text_and_has_its_test(mutant: Mutant) -> None:
    texts: dict[Path, str] = {}
    for edit in mutant.edits:
        text = texts.setdefault(edit.path, edit.path.read_text(encoding="utf-8"))
        assert text.count(edit.old) == 1 and edit.new != edit.old, edit.old
        texts[edit.path] = text.replace(edit.old, edit.new)
    for path, text in texts.items():
        if path.suffix == ".py":
            compile(text, path.name, "exec")
    assert mutant.rule in _tests_of(mutant)


def test_each_mutant_has_its_number() -> None:
    numbers = [m.label.split()[0] for m in ALL]
    assert len(set(numbers)) == len(numbers)
    assert all(re.fullmatch(r"[A-Z]\d\d", n) for n in numbers)


def _end(failures: int) -> dict[str, Any]:
    return {
        "fin": True, "estado": 1 if failures else 0, "fallos": failures, "recogidas": 3,
        "terminadas": 3, "interrumpida": False, "omitidas": [],
    }  # fmt: skip


def _failure(test: str, kind: str, text: str) -> dict[str, Any]:
    causes = [{"tipo": kind, "mensaje": text}]
    return {"test": f"tests/unit/test_x.py::{test}", "fase": "call", "causas": causes}


@pytest.mark.parametrize(
    ("failures", "outcome"),
    [
        ([], "ESCAPA"),
        ([("test_a", RULE_KIND, "assert 1 == 2\n more")], "CAZADO"),
        ([("test_a[case-1]", tool.NOT_RAISED, "DID NOT RAISE ValueError")], "CAZADO"),
        ([("test_b", RULE_KIND, "assert 1 == 2")], "OTRA_REGLA"),
        ([("test_b", RULE_KIND, "x"), ("test_a", RULE_KIND, "x")], "CAZADO"),
        # what is not a comparison of a test measures nothing, whatever else fails
        ([("test_a", "builtins.ValueError", "boom")], "ERROR"),
        ([("test_a", RULE_KIND, "x"), ("test_b", "builtins.KeyError", "k")], "ERROR"),
        ([("test_a", tool.NOT_RAISED, "Timeout")], "ERROR"),
    ],
)
def test_only_a_comparison_of_its_test_catches_a_mutant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failures: list[tuple[str, str, str]],
    outcome: str,
) -> None:
    source = tmp_path / "source.py"
    source.write_bytes(b"x = 1\n")
    seen = []

    def run(tests: list[str]) -> tuple[int, str, list[dict[str, Any]]]:
        seen.append((tests, source.read_bytes()))
        lines = [tool._named(_failure(*f)) for f in failures]
        return 1 if failures else 0, "", [*lines, tool._named(_end(len(failures)))]

    monkeypatch.setattr(tool, "_run", run)
    monkeypatch.setattr(tool, "_tests", lambda mutant: ["tests/unit/test_x.py"])
    monkeypatch.setattr(tool.base, "RULES", tool.BY_TEST)
    mutant = Mutant("X01 another value", "test_a", (Edit(source, "x = 1", "x = 2"),))
    assert tool.measure(mutant).outcome == outcome
    assert seen == [(["tests/unit/test_x.py"], b"x = 2\n")]
    assert source.read_bytes() == b"x = 1\n"  # and it leaves the file as it was


def test_what_is_not_there_is_not_measured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source.py"
    source.write_bytes(b"x = 1\nx = 1\n")
    twice = Mutant("X01 twice", "test_a", (Edit(source, "x = 1", "x = 2"),))
    assert tool.measure(twice).outcome == "ERROR"
    # nor without a base of the tests, nor what no text selects, nor over tests that fail
    monkeypatch.delenv("KBOT_TEST_DB", raising=False)
    assert tool.main(["--sql"]) == 2
    assert tool.main(["--only", "P01", "nothing of the kind"]) == 2
    failed = tool._named(_failure("test_a", RULE_KIND, "x"))
    monkeypatch.setattr(tool, "_run", lambda tests: (1, "", [failed, _end(1)]))
    monkeypatch.setattr(tool, "measure", lambda mutant: pytest.fail("it is measured"))
    monkeypatch.setattr(tool.base, "RULES", tool.BY_TEST)
    assert tool.main(["--only", "P01"]) == 2
    assert capsys.readouterr().out.count("NO SE MIDE") == 3
