"""The precedence of the states and what is retained (02 §7.1 and §7.2.7, F5-A4)."""

from __future__ import annotations

import itertools
from decimal import Decimal as D

import pytest

from kbot.sim.clasificador import (
    Clasificacion,
    ClasificadorError,
    Criterio,
    Criterios,
    Estado,
    Rama,
    clasificar,
    corrige,
    estadistica,
    estado,
)

C, P, F, N = Criterio.CUMPLE, Criterio.PARCIAL, Criterio.FALLA, Criterio.NO_APLICA
TODOS = Criterios(C, C, N, C)


@pytest.mark.parametrize("combo", list(itertools.product(list(Criterio), repeat=4)))
def test_every_combination_gives_the_state_of_the_precedence(combo: tuple[Criterio, ...]) -> None:
    expected = (
        Estado.NO_VERIFICABLE
        if F in combo
        else Estado.ACOTADA
        if P in combo
        else Estado.FINAL_MODELO
    )
    assert estado(Criterios(*combo)) is expected


def first(
    criterios: Criterios = TODOS, rango: tuple[D, D] | None = None, res: str = "10"
) -> Clasificacion:
    return clasificar(1, criterios, rango, Rama("a", D(res)), None)


def test_acotada_needs_its_range_and_settles_the_worst_branch() -> None:
    with pytest.raises(ClasificadorError):
        first(Criterios(P, C, N, C))
    with pytest.raises(ClasificadorError):
        first(Criterios(P, C, N, C), (D("10"), D("-5")), res="10")
    ok = first(Criterios(P, C, N, C), (D("10"), D("-5")), res="-5")
    assert ok.estado is Estado.ACOTADA and ok.peor_retenido == D("-5")


def test_three_revisions_only_get_worse() -> None:
    one = first(res="10")
    two = clasificar(2, Criterios(P, C, N, C), (D("10"), D("0")), Rama("b", D("0")), one)
    three = clasificar(3, Criterios(F, C, N, C), None, Rama("b", D("0")), two)
    assert [one.estado_retenido, two.estado_retenido, three.estado_retenido] == [
        Estado.FINAL_MODELO,
        Estado.ACOTADA,
        Estado.NO_VERIFICABLE,
    ]
    # A later revision that would be final_modelo keeps no_verificable retained.
    four = clasificar(4, TODOS, None, Rama("b", D("0")), three)
    assert four.estado is Estado.FINAL_MODELO and four.estado_retenido is Estado.NO_VERIFICABLE


def test_the_worst_extreme_retained_never_improves() -> None:
    acotada = Criterios(P, C, N, C)
    one = first(acotada, (D("10"), D("-100")), res="-100")
    # A better worst extreme would move the settled branch to a better result: refused.
    with pytest.raises(ClasificadorError):
        clasificar(2, acotada, (D("10"), D("-50")), Rama("b", D("-50")), one)
    same = clasificar(2, acotada, (D("10"), D("-100")), one.rama, one)
    worse = clasificar(3, acotada, (D("10"), D("-150")), Rama("c", D("-150")), same)
    final = clasificar(4, TODOS, None, worse.rama, worse)
    assert [same.peor_retenido, worse.peor_retenido, final.peor_retenido] == [
        D("-100"),
        D("-150"),
        D("-150"),
    ]
    assert final.estado_retenido is Estado.ACOTADA


def test_the_branch_never_moves_to_a_better_result() -> None:
    one = first(res="0")
    with pytest.raises(ClasificadorError):
        clasificar(2, TODOS, None, Rama("mejor", D("5")), one)
    worse = clasificar(2, TODOS, None, Rama("peor", D("-5")), one)
    assert corrige(one, worse)
    assert not corrige(one, clasificar(2, TODOS, None, one.rama, one))


def test_the_same_or_an_earlier_revision_is_refused() -> None:
    one = first()
    for revision in (0, 1):
        with pytest.raises(ClasificadorError):
            clasificar(revision, TODOS, None, one.rama, one)


def test_a_provisional_result_never_reaches_the_statistics() -> None:
    assert estadistica(None) is None
    assert estadistica(first()) is Estado.FINAL_MODELO
