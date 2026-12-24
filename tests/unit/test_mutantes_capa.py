"""The mutants of the layer in Python (tools/mutantes_capa.py): each changes its file as it
says, the tests that must catch it exist, and nothing is measured outside the database of the
tests."""

from __future__ import annotations

import re

import pytest

from tools import mutantes_capa as tool

ALL = tuple((group, m) for group, mutants in tool.GROUPS.items() for m in mutants)


@pytest.mark.parametrize(("group", "mutant"), ALL, ids=[m.number for _, m in ALL])
def test_each_mutant_changes_its_file(group: str, mutant: tool.Mutant) -> None:
    text = (tool.SRC / mutant.path).read_text(encoding="utf-8")
    assert text.count(mutant.old) == 1 and mutant.new != mutant.old, mutant.name
    assert re.fullmatch(r"R(?:[1-9]|1[0-5])", mutant.rule)
    if group == "unidad":
        assert not mutant.tests  # all of them: they take seconds
        return
    tests = (tool.REPO / tool.TESTS[group]).read_text(encoding="utf-8")
    names = re.findall(r"^def (test_\w+)", tests, re.MULTILINE)
    for word in set(re.findall(r"\w+", mutant.tests)) - {"or", "and", "not"}:
        assert any(word in name for name in names), f"{word}: no test of {tool.TESTS[group]}"


def test_each_number_is_of_one_mutant() -> None:
    assert len({m.number for _, m in ALL}) == len(ALL)
    assert set(tool.GROUPS) == set(tool.TESTS)


def test_without_the_test_context_nothing_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*_: object) -> None:
        raise AssertionError("something ran")

    monkeypatch.setattr(tool, "_run", never)
    monkeypatch.delenv("KBOT_TEST_DB", raising=False)
    assert tool.main(["--grupo", "foto", "--destino", "/var/run/postgresql"]) == 2
    monkeypatch.setenv("KBOT_TEST_DB", "1")
    assert tool.main(["--grupo", "foto"]) == 2
    assert tool.main(["--grupo", "unidad", "--only", "Z99"]) == 2
