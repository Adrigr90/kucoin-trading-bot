"""The mutants of the layer of the risk in PostgreSQL (tools/mutantes_riesgo_db.py): each
changes the 0009, the 0010 or the 0012 as it says, and nothing is measured outside the database
of the tests."""

from __future__ import annotations

import re

import pytest

from tools import mutantes_alimento_db, mutantes_simulado
from tools import mutantes_riesgo_db as tool

SQL = "".join(path.read_text(encoding="utf-8") for path in tool.MIGRATIONS)

# What the 0013 brings has its mutants in another tool; its three triggers, those of the turns.
ELSEWHERE = {m.what.split("(", 1)[0] for group in mutantes_simulado.GROUPS.values() for m in group}
ELSEWHERE |= {mutantes_alimento_db.FEED_PREPARE.split("(", 1)[0]}
OF_THE_TURNS = {"feed_turns_solo_insercion", "feed_turns_sin_vaciado", "life_steps_turno"}


def _function(signature: str) -> str:
    """The last body that it was given: the 0012 changes two of the 0009."""
    name = signature.split("(", 1)[0]
    created = f"CREATE FUNCTION {name}(", f"CREATE OR REPLACE FUNCTION {name}("
    start = max(SQL.rfind(text) for text in created)
    assert start >= 0, name
    return SQL[start : SQL.index("$$;", SQL.index("$$", start) + 2)]


ALL = tuple(m for group in tool.GROUPS.values() for m in group)


@pytest.mark.parametrize("mutant", ALL, ids=[m.number for m in ALL])
def test_each_mutant_changes_the_migration(mutant: tool.Mutant) -> None:
    if mutant.function is not None:
        assert mutant.function in tool.FUNCTIONS and mutant.changes
        text = _function(mutant.function)
        for old, new in mutant.changes:
            assert text.count(old) == 1 and new != old, old
            text = text.replace(old, new)
    else:
        assert mutant.drop or mutant.keys
        assert set(mutant.drop) <= set(tool.TRIGGERS) and set(mutant.keys) <= set(tool.KEYS)


def test_every_function_and_trigger_is_known() -> None:
    created = set(re.findall(r"CREATE FUNCTION ((?:trading|ops|market|ledger)\.\w+)\(", SQL))
    known = {f.split("(", 1)[0] for f in tool.FUNCTIONS}
    assert created - known == (ELSEWHERE & created) - known and known <= created
    triggers = set(re.findall(r"CREATE (?:CONSTRAINT )?TRIGGER (\w+)", SQL))
    assert triggers == {*tool.TRIGGERS, *OF_THE_TURNS}
    deferred = r"REFERENCES ([\w.]+) \([\w, ]+\)\s+DEFERRABLE INITIALLY DEFERRED"
    assert re.findall(deferred, SQL) == ["trading.lots", "trading.funding_bookings"]
    assert set(tool.KEYS) == {"trading.lots", "trading.funding_bookings", *tool.ROW_RULES}
    assert all(SQL.count(f"CONSTRAINT {rule} ") == 1 for rule in tool.ROW_RULES)
    assert len({m.number for m in ALL}) == len(ALL)


def test_without_the_test_context_nothing_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KBOT_TEST_DB", raising=False)
    assert tool.main(["--destino", "/var/run/postgresql"]) == 2
    monkeypatch.setenv("KBOT_TEST_DB", "1")
    assert tool.main([]) == 2
