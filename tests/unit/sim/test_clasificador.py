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
from tests.unit.sim.reglas import rechaza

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
    assert estado(Criterios(*combo)) is expected, (
        "S11 | every combination gives the state of the precedence"
    )


def first(
    criterios: Criterios = TODOS, rango: tuple[D, D] | None = None, res: str = "10"
) -> Clasificacion:
    return clasificar(1, criterios, rango, Rama("a", D(res)), None)


def test_acotada_needs_its_range_and_settles_the_worst_branch() -> None:
    with rechaza("S11", ClasificadorError):
        first(Criterios(P, C, N, C))
    with rechaza("S11", ClasificadorError):
        first(Criterios(P, C, N, C), (D("10"), D("-5")), res="10")
    ok = first(Criterios(P, C, N, C), (D("10"), D("-5")), res="-5")
    assert ok.estado is Estado.ACOTADA and ok.peor_retenido == D("-5"), (
        "S11 | acotada needs its range and settles the worst branch"
    )


def test_three_revisions_only_get_worse() -> None:
    one = first(res="10")
    two = clasificar(2, Criterios(P, C, N, C), (D("10"), D("0")), Rama("b", D("0")), one)
    three = clasificar(3, Criterios(F, C, N, C), None, Rama("b", D("0")), two)
    assert [one.estado_retenido, two.estado_retenido, three.estado_retenido] == [
        Estado.FINAL_MODELO,
        Estado.ACOTADA,
        Estado.NO_VERIFICABLE,
    ], "S12 | three revisions only get worse"
    # A later revision that would be final_modelo keeps no_verificable retained.
    four = clasificar(4, TODOS, None, Rama("b", D("0")), three)
    assert four.estado is Estado.FINAL_MODELO and four.estado_retenido is Estado.NO_VERIFICABLE, (
        "S12 | three revisions only get worse"
    )


def test_the_worst_extreme_retained_never_improves() -> None:
    """The example of §7.2.7 (F5E2A-05): [10, -100] with branch A, then [10, -50], which is
    admitted as evidence and keeps A and -100, then a worse one, -150."""
    acotada = Criterios(P, C, N, C)
    one = first(acotada, (D("10"), D("-100")), res="-100")
    better = clasificar(2, acotada, (D("10"), D("-50")), Rama("b", D("-50")), one)
    assert better.rango == (D("10"), D("-50")) and better.rama == Rama("b", D("-50")), (
        "S12 | the evidence of each revision is kept"
    )
    assert better.rama_retenida == one.rama and not corrige(one, better), (
        "S12 | the worst extreme retained never improves"
    )
    worse = clasificar(3, acotada, (D("10"), D("-150")), Rama("c", D("-150")), better)
    assert worse.rama_retenida == Rama("c", D("-150")) and corrige(better, worse), (
        "S12 | the worst extreme retained never improves"
    )
    final = clasificar(4, TODOS, None, worse.rama, worse)
    assert [better.peor_retenido, worse.peor_retenido, final.peor_retenido] == [
        D("-100"),
        D("-150"),
        D("-150"),
    ], "S12 | the worst extreme retained never improves"
    assert final.estado_retenido is Estado.ACOTADA, (
        "S12 | the worst extreme retained never improves"
    )


def test_the_branch_never_moves_to_a_better_result() -> None:
    one = first(res="0")
    better = clasificar(2, TODOS, None, Rama("mejor", D("5")), one)
    assert better.rama == Rama("mejor", D("5")) and better.rama_retenida == one.rama, (
        "S12 | the branch never moves to a better result"
    )
    assert not corrige(one, better), "S12 | the branch never moves to a better result"
    worse = clasificar(3, TODOS, None, Rama("peor", D("-5")), better)
    assert worse.rama_retenida == Rama("peor", D("-5")) and corrige(better, worse), (
        "S12 | the branch never moves to a better result"
    )
    assert not corrige(one, clasificar(2, TODOS, None, one.rama, one)), (
        "S12 | the branch never moves to a better result"
    )


def test_the_same_or_an_earlier_revision_is_refused() -> None:
    one = first()
    for revision in (0, 1):
        with rechaza("S12", ClasificadorError):
            clasificar(revision, TODOS, None, one.rama, one)


def test_a_result_with_an_objection_counts_apart() -> None:
    """Something contradicts what a released life rested on (§7.6.6)."""
    for one in (first(), first(Criterios(P, C, N, C), (D("10"), D("-5")), res="-5")):
        assert estadistica(one, objetada=True) is Estado.NO_VERIFICABLE, "R20 | it counts as it was"
    assert estadistica(None, objetada=True) is None, "R20 | a provisional one is not counted yet"


def test_a_provisional_result_never_reaches_the_statistics() -> None:
    assert estadistica(None) is None, "S13 | a provisional result never reaches the statistics"
    assert estadistica(first()) is Estado.FINAL_MODELO, (
        "S13 | a provisional result never reaches the statistics"
    )
