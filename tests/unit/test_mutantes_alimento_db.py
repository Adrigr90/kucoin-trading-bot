"""The mutants of the feed in PostgreSQL (tools/mutantes_alimento_db.py): each changes
the 0008 once, and nothing is measured outside the database of the tests."""

from __future__ import annotations

import re

import pytest

from tools import mutantes_alimento_db as tool

SQL = tool.MIGRATION.read_text(encoding="utf-8")


def _body(signature: str) -> str:
    name = signature.split("(", 1)[0]
    pruning = signature == tool.FEED_PRUNE_DAY
    text = tool.PRUNING.read_text(encoding="utf-8") if pruning else SQL
    start = text.index(f"CREATE FUNCTION {name}(")
    return text[start : text.index("$$;", text.index("$$", start) + 2)]


@pytest.mark.parametrize("mutant", tool.MUTANTS, ids=[m.number for m in tool.MUTANTS])
def test_each_mutant_changes_the_migration_once(mutant: tool.Mutant) -> None:
    if mutant.function is not None:
        assert mutant.function in tool.FUNCTIONS
        assert _body(mutant.function).count(mutant.old) == 1
        assert mutant.new != mutant.old
    else:
        assert mutant.drop and set(mutant.drop) <= set(tool.TRIGGERS)
        for name in mutant.drop:
            assert re.search(rf"CREATE TRIGGER {name}\b", SQL)


def test_every_function_and_trigger_of_the_0008_is_known() -> None:
    created = set(re.findall(r"CREATE FUNCTION (market\.\w+)\(", SQL))
    created = created - {"market.feed_drop_day"} | {"market.feed_prune_day"}  # the 0010
    assert created == {f.split("(", 1)[0] for f in tool.FUNCTIONS}
    assert set(re.findall(r"CREATE TRIGGER (\w+)", SQL)) == set(tool.TRIGGERS)


def test_without_the_test_context_nothing_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KBOT_TEST_DB", raising=False)
    assert tool.main(["--destino", "/var/run/postgresql"]) == 2
    monkeypatch.setenv("KBOT_TEST_DB", "1")
    assert tool.main([]) == 2


def test_the_parts_are_the_whole_campaign() -> None:
    parts = [tool.part(i, 3) for i in (1, 2, 3)]
    assert sorted(m.number for p in parts for m in p) == sorted(m.number for m in tool.MUTANTS)
    assert tool.part(1, 1) == tool.MUTANTS
    for text in ("0/3", "4/3"):
        with pytest.raises(ValueError):
            tool._part(text)


def test_the_ci_measures_every_part() -> None:
    [path] = (tool.REPO / ".github" / "workflows").glob("*.yml")
    given = re.findall(r"mutantes_alimento_db .*--parte (\d)/(\d)", path.read_text("utf-8"))
    parts = {n for _, n in given}
    assert len(parts) == 1 and sorted(i for i, _ in given) == [
        str(i) for i in range(1, int(parts.pop()) + 1)
    ]
