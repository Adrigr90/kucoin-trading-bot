"""The measure of the mutants of the evaluation over Kraken
(``tools/mutantes_explora_kraken.py``)."""

from __future__ import annotations

import re

from tools.mutantes_explora_kraken import MUTANTES
from tools.mutantes_kraken import REPO


def test_each_mutant_applies_once_and_has_its_own_name() -> None:
    assert len({m.nombre for m in MUTANTES}) == len(MUTANTES)
    for m in MUTANTES:
        assert m.ruta.read_text(encoding="utf-8").count(m.antes) == 1, m.nombre
        assert m.antes != m.despues, m.nombre


def test_each_mutant_names_tests_that_exist() -> None:
    for m in MUTANTES:
        assert m.pruebas, m.nombre
        for prueba in m.pruebas:
            file, _, name = prueba.partition("::")
            text = (REPO / file).read_text(encoding="utf-8")
            assert not name or re.search(rf"^def {name}\(", text, re.M), f"{m.nombre}: {prueba}"


def test_every_rule_of_the_new_code_has_a_mutant() -> None:
    """KE7 has none: ``explore`` does not change, and its own tests say what it gives."""
    assert {m.regla for m in MUTANTES} == {"KS3", *(f"KE{n}" for n in range(1, 7))}
