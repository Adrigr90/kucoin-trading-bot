"""The mutants of the migration 0013 (``tools/mutantes_simulado.py``) are well said, without a base:
the measure itself runs in the CI."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import mutantes_simulado as tool

REPO = Path(__file__).resolve().parents[2]
ALL = [(group, m) for group, mutants in tool.GROUPS.items() for m in mutants]
MIGRATION = tool.MIGRATION.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_each_group_has_its_tests_and_each_mutant_its_number() -> None:
    assert tool.GROUPS.keys() == tool.TESTS.keys()
    assert all((REPO / name).is_file() for name in tool.TESTS.values())
    numbers = [m.number for _, m in ALL]
    assert len(numbers) == len(set(numbers))


@pytest.mark.parametrize(("group", "mutant"), ALL, ids=[m.number for _, m in ALL])
def test_a_mutant_changes_the_code_and_its_tests_name_its_rule(group: str, mutant: tool.M) -> None:
    tests = (REPO / tool.TESTS[group]).read_text(encoding="utf-8")
    assert f'"{mutant.rule}"' in tests
    assert mutant.old != mutant.new
    text = tool.view() if mutant.what == tool.VIEW else MIGRATION
    assert mutant.old in text
    names = [line for line in tests.splitlines() if line.startswith("def test_")]
    for word in mutant.only.split(" or ") if mutant.only else ():
        assert any(word in name for name in names), word


def test_the_rules_are_read_and_no_other() -> None:
    assert tool.RULES.match("SI1 | x") and tool.RULES.match("T2, J1 | x")
    assert not tool.RULES.match("S1 | x") and not tool.RULES.match("x")
