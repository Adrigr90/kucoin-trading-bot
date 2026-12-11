"""The mutants of the ledger in PostgreSQL (F5-E1b): each one changes what the ``0006``
installs, and a measure whose tests fail without a mutant measures nothing."""

from __future__ import annotations

import pytest

from tools import mutantes_ledger_db as tool

SQL = tool.MIGRATION.read_text(encoding="utf-8")


@pytest.mark.parametrize("mutant", tool.MUTANTS, ids=lambda m: m.number)
def test_each_mutant_changes_the_migration(mutant: tool.Mutant) -> None:
    assert bool(mutant.function) != bool(mutant.drop)
    if mutant.function is not None:
        assert SQL.count(mutant.old) == 1
        assert mutant.new not in mutant.old
    for name in mutant.drop:
        table = name.removesuffix("_grupo")
        assert (
            SQL.count(f"CREATE CONSTRAINT TRIGGER {name}\n    AFTER INSERT ON ledger.{table}\n")
            == 1
        )


def test_the_tests_failing_without_a_mutant_measure_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never() -> None:
        raise AssertionError("ha tocado la base")

    monkeypatch.setattr(tool, "_connect", never)
    lines = tool.measure(run=lambda: (1, {"test_x"}, set()))
    assert [verdict for verdict, _ in lines] == ["ERROR"]


def test_the_last_line_holds_the_whole_measure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = [
        ("BIEN", "sin mutante: las pruebas pasan"),
        ("CAZADO", "18 (la huella): falla test_a"),
        ("VIVO", "21 (el recuento): las pruebas pasan"),
        ("CAZADO", "23 (la cola): falla test_b"),
    ]
    monkeypatch.setattr(tool, "measure", lambda: lines)
    assert tool.main() == 1
    last = capsys.readouterr().out.splitlines()[-1]
    assert last == "RESUMEN sin mutante: las pruebas pasan; CAZADO 18, 23; VIVO 21"
