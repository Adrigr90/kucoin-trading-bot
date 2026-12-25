"""The measure of the simulator's mutants (``tools/mutantes_sim.py``) runs every test of it: a
merge once lost one of the files, and its four mutants escaped with their tests in place."""

from __future__ import annotations

from pathlib import Path

from tools.mutantes_sim import FIXED, MUTANTS, REPO, SEARCH


def test_the_measure_runs_every_test_file_of_the_simulator() -> None:
    named = {selected.split("::")[0] for selected in (*FIXED, *SEARCH)}
    files = {
        path.relative_to(REPO).as_posix() for path in Path(REPO, "tests/unit/sim").glob("test_*.py")
    }
    assert files and files == named


def test_each_mutant_applies_once_and_has_its_own_name() -> None:
    assert len({mutant.label for mutant in MUTANTS}) == len(MUTANTS)
    for mutant in MUTANTS:
        for edit in mutant.edits:
            text = edit.path.read_text(encoding="utf-8")
            assert text.count(edit.old) == 1, mutant.label
            assert edit.new != edit.old, mutant.label
