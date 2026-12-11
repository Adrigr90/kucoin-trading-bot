"""The options of the ledger mutation tool (F5E1A-06): a selection that does not name a mutant
in every term measures nothing, and it ends with 2 before any file is touched or pytest runs."""

from __future__ import annotations

import pytest

from tools import mutantes_ledger as tool


@pytest.mark.parametrize(
    "argv",
    [
        ["--only", ""],
        ["--only", "dirección", ""],
        ["--only", "dirección", "no existe ningún mutante así"],
        ["--only", "no existe ningún mutante así"],
        ["--repeat", "0"],
        ["--examples", "0"],
    ],
)
def test_options_that_measure_nothing_end_with_2_untouched(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = {edit.path: edit.path.read_bytes() for m in tool.MUTANTS for edit in m.edits}

    def never(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("ha ejecutado pytest")

    monkeypatch.setattr(tool, "_run", never)
    monkeypatch.setattr(tool.base, "RULES", tool.base.RULES)  # main() sets the rules L
    assert tool.main(argv) == 2
    assert capsys.readouterr().out.startswith("NO SE MIDE  ")
    assert {path: path.read_bytes() for path in before} == before
