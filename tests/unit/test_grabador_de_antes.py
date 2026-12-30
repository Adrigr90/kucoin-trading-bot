"""The check of the recorder of before (02 §7.8.8 and §7.12.8, Q10): which heads it goes through,
and that a tag of before gives a whole tree. That it writes in each base, only the CI and its
PostgreSQL say."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tools.grabador_de_antes import (
    AJENAS,
    INSTALADO,
    PRUEBAS,
    RAIZ,
    cabezas,
    entorno,
    es_el_suyo,
    extrae,
    nuevas,
    parte,
)


def test_it_goes_through_all_the_new_heads() -> None:
    assert nuevas(["1", "2"], ["1", "2", "3", "4"]) == ["3", "4"]
    assert nuevas(["1", "2"], ["1", "2"]) == []


@pytest.mark.parametrize("heads", range(1, 12))
@pytest.mark.parametrize("n", range(1, 5))
def test_each_head_is_in_one_part_and_in_its_order(heads: int, n: int) -> None:
    whole = [str(head) for head in range(heads)]
    assert [head for k in range(1, n + 1) for head in parte(whole, k, n)] == whole
    for k in (0, n + 1):
        with pytest.raises(SystemExit):
            parte(whole, k, n)


def test_a_history_that_is_not_the_one_of_before_stops_it() -> None:
    for now in (["1", "3", "4"], ["1"], []):
        with pytest.raises(SystemExit):
            nuevas(["1", "2"], now)


def test_the_heads_are_in_their_order() -> None:
    heads = cabezas(RAIZ)
    assert heads == sorted(heads) and heads[0] == "0001" and "0005" in heads


def test_its_own_code_goes_before_what_is_installed(tmp_path: Path) -> None:
    paths = entorno(tmp_path)["PYTHONPATH"].split(os.pathsep)
    assert paths == [str(tmp_path / "src"), str(tmp_path)]


def test_the_tag_in_use_gives_its_whole_tree(tmp_path: Path) -> None:
    """The jobs that run this one have the tags: they fetch the whole history."""
    extrae(INSTALADO, tmp_path)
    assert all((tmp_path / name).is_file() for name in PRUEBAS)
    tests = "".join((tmp_path / name).read_text(encoding="utf-8") for name in PRUEBAS)
    assert all(tests.count(f"def {name}(") == 1 for name in AJENAS), "it leaves out what is not"
    assert es_el_suyo(tmp_path), "what runs is the code of the tag, and not the one of now"
    assert cabezas(tmp_path)[-1] not in nuevas(cabezas(tmp_path), cabezas(RAIZ))
