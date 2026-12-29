"""The measure of the mutants of the simulated with Kraken (``tools/mutantes_kraken_sim.py``)."""

from __future__ import annotations

import re

from tools.mutantes_kraken import REPO
from tools.mutantes_kraken_sim import MUTANTES
from tools.mutantes_riesgo_db import KRAKEN_MUTANTS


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


def test_every_rule_of_the_code_and_the_base_has_a_mutant() -> None:
    """KS2 and KS8 are of the contrast with the real rates (K2b), and KS4 of the recorder."""
    here = {m.regla for m in MUTANTES} | {m.rule for m in KRAKEN_MUTANTS}
    assert here == {"KS1", "KS3", "KS5", "KS6", "KS7"}
