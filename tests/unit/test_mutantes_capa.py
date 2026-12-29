"""The mutants of the layer in Python (tools/mutantes_capa.py): each changes its file as it
says, the tests that must catch it exist, and nothing is measured outside the database of the
tests."""

from __future__ import annotations

import re
import subprocess
import sys
from functools import cache

import pytest

from tools import mutantes_capa as tool

PROCESOS = ("bucles", "tareas", "tareas_broker", "vigilante", "registro", "actuaciones",
            "tareas_watchdog", "comisiones", "resumen", "resumen_db", "recorrido",
            "recorrido_db")  # fmt: skip
DATOS = {  # those of the data that are missing (§7.6.7)
    **dict.fromkeys(("silencios", "silencios_db"), "G5"),
    **dict.fromkeys(("acreditados", "acreditados_db"), "S4[89]"),
    "index": "S50|S47",
    "index_db": "R1[68]",
    **dict.fromkeys(("finales", "peticiones", "renuncia", "declaradas", "declaradas_db"), "R19"),
    **dict.fromkeys(("desmentidos", "desmentidos_db"), "R20"),
}
ALL = tuple((group, m) for group, mutants in tool.GROUPS.items() for m in mutants)


@cache
def collected(where: str) -> tuple[str, ...]:
    """The names of the tests of ``where``, with the cases of each one."""
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            *where.split(),
        ],
        cwd=tool.REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return tuple(line.split("::", 1)[1] for line in done.stdout.splitlines() if "::" in line)


@pytest.mark.parametrize(("group", "mutant"), ALL, ids=[m.number for _, m in ALL])
def test_each_mutant_changes_its_file(group: str, mutant: tool.Mutant) -> None:
    text = (tool.SRC / mutant.path).read_text(encoding="utf-8")
    assert text.count(mutant.old) == 1 and mutant.new != mutant.old, mutant.name
    rules = r"PR(?:[1-9]|1[0-4])" if group in PROCESOS else r"R(?:[1-9]|1[0-7])"
    rules = DATOS.get(group, rules)
    assert re.fullmatch(rules, mutant.rule)
    for word in set(re.findall(r"\w+", mutant.tests)) - {"or", "and", "not"}:
        names = collected(tool.TESTS[group])
        assert any(word in name for name in names), f"{word}: no test of {tool.TESTS[group]}"


def test_each_number_is_of_one_mutant() -> None:
    assert len({m.number for _, m in ALL}) == len(ALL)
    assert set(tool.GROUPS) == set(tool.TESTS)


def test_without_the_test_context_nothing_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*_: object) -> None:
        raise AssertionError("something ran")

    monkeypatch.setattr(tool, "_run", never)
    monkeypatch.delenv("KBOT_TEST_DB", raising=False)
    assert tool.main(["--grupo", "foto", "--destino", "/var/run/postgresql"]) == 2
    monkeypatch.setenv("KBOT_TEST_DB", "1")
    assert tool.main(["--grupo", "foto"]) == 2
    assert tool.main(["--grupo", "unidad", "--only", "Z99"]) == 2
