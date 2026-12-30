"""The measure of the mutants of Kraken's recorder (``tools/mutantes_kraken.py``), and the pure
parts of its contract with the real Kraken (``tools/contrato_kraken.py``)."""

from __future__ import annotations

import re
from decimal import Decimal

import pytest

from tools.contrato_kraken import CAMPOS, CAMPOS_REST, compara, decimales, forma
from tools.mutantes_kraken import MUTANTES, REPO


def test_each_mutant_applies_once_and_has_its_own_name() -> None:
    assert len({m.nombre for m in MUTANTES}) == len(MUTANTES)
    for m in MUTANTES:
        assert m.ruta.read_text(encoding="utf-8").count(m.antes) == 1, m.nombre
        assert m.antes != m.despues, m.nombre


def test_each_mutant_names_tests_that_exist() -> None:
    for m in MUTANTES:
        assert m.pruebas, m.nombre
        for prueba in m.pruebas:
            file, name = prueba.split("::")
            text = (REPO / file).read_text(encoding="utf-8")
            assert re.search(rf"^def {name}\(", text, re.M), f"{m.nombre}: {prueba}"


def test_every_rule_of_the_pure_code_has_a_mutant() -> None:
    rules = {m.regla for m in MUTANTES}
    # KR8 and KR14 are of the database (tests/db/test_kraken_db.py)
    assert {f"KR{n}" for n in (1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13)} | {"SK1"} == rules


def test_no_mutant_is_run_from_its_bytecode() -> None:
    """One of the same length, put back within the second, was still there for the tests that came
    after it: all the tools that start a pytest say that nothing is kept."""
    start = [
        p
        for p in (REPO / "tools").glob("mutantes*.py")
        if "subprocess.run(" in p.read_text("utf-8")
    ]
    assert len(start) > 5
    assert [
        p.name for p in start if 'PYTHONDONTWRITEBYTECODE="1"' not in p.read_text("utf-8")
    ] == []


VELA = dict(zip(CAMPOS, ("1.0", "3", "0.5", "2", "7"), strict=True))
SUYA = dict(zip(CAMPOS_REST, ("1", "3.0", "0.5", "2", "7.00"), strict=True)) | {"time": "60000"}


@pytest.mark.parametrize("name", [*CAMPOS_REST, None])
def test_a_candle_is_compared_by_its_numbers(name: str | None) -> None:
    assert compara({60: VELA}, [SUYA]) == []
    wrong = [] if name is None else [SUYA | {name: "9"}]  # another value, or no candle at all
    assert len(compara({60: VELA}, wrong)) == 1


def test_an_answer_without_a_field_says_so() -> None:
    rate = {"timestamp": "t", "relativeFundingRate": "0"}
    assert forma("funding", {"rates": [rate]}) is None
    assert "relativeFundingRate" in str(forma("funding", {"rates": [rate, {"timestamp": "t"}]}))
    assert forma("funding", {"rates": []}) == forma("funding", {}) == "no rates"
    assert forma("tickers", {"tickers": [{"symbol": "FI_XBTUSD_270129"}]}) is not None


def test_the_decimals_of_a_tick() -> None:
    assert [decimales(x) for x in ("0.5", "1", "10", "1e-05", Decimal("0.0100"))] == [1, 0, 0, 5, 2]
