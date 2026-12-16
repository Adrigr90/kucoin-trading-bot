"""The mutants of the feed in the recorder (``tools/mutantes_alimento.py``) apply, each once,
to the code they mutate, with a rule R and a label of their own."""

from __future__ import annotations

from tools.mutantes_alimento import MUTANTS, RULES_R


def test_every_mutant_applies_once_with_its_rule() -> None:
    labels = [m.label for m in MUTANTS]
    assert len(labels) == len(set(labels))
    for mutant in MUTANTS:
        assert RULES_R.match(f"{mutant.rule} | x"), mutant.label
        assert mutant.label.startswith(mutant.rule + " "), mutant.label
        for edit in mutant.edits:
            text = edit.path.read_text(encoding="utf-8")
            assert text.count(edit.old) == 1, mutant.label
            assert edit.old != edit.new, mutant.label
