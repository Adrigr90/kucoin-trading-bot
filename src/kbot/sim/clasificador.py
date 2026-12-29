"""The state of a simulated result from its criteria, and what is retained (02 §7.1, §7.2.7).

``estado`` applies the precedence of §7.1: a criterion that fails gives ``no_verificable``;
a partial one without failures, ``acotada``, which needs its range; all fulfilled or not
applicable, ``final_modelo``. ``clasificar`` adds what is retained across revisions, which
never improves (F5E2-11): the worst state, the lowest worst extreme, and the settled branch,
which only changes to one with an equal or worse result. The range and the branch of each
revision are its evidence, kept apart from what is retained: a revision with a better worst
extreme is admitted and changes nothing retained (F5E2A-05).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class ClasificadorError(ValueError):
    """A classification that breaks the precedence or improves what is retained."""


class Criterio(StrEnum):
    CUMPLE = "cumple"
    PARCIAL = "parcial"
    FALLA = "falla"
    NO_APLICA = "no_aplica"


class Estado(StrEnum):
    PROVISIONAL = "provisional"
    FINAL_MODELO = "final_modelo"
    ACOTADA = "acotada"
    NO_VERIFICABLE = "no_verificable"


# The order of what is retained: final_modelo < acotada < no_verificable (§7.2.7).
_GRAVEDAD = {Estado.FINAL_MODELO: 0, Estado.ACOTADA: 1, Estado.NO_VERIFICABLE: 2}


@dataclass(frozen=True, slots=True)
class Criterios:
    f1: Criterio
    f2v: Criterio
    f2m: Criterio
    f3: Criterio

    def all(self) -> tuple[Criterio, ...]:
        return (self.f1, self.f2v, self.f2m, self.f3)


@dataclass(frozen=True, slots=True)
class Rama:
    """The settled branch: its identity and its result Res_p."""

    rama_id: str
    res: Decimal


@dataclass(frozen=True, slots=True)
class Clasificacion:
    revision: int
    criterios: Criterios
    estado: Estado
    rango: tuple[Decimal, Decimal] | None  # [best, worst] of Res_p
    rama: Rama
    estado_retenido: Estado
    peor_retenido: Decimal | None
    rama_retenida: Rama


def estado(criterios: Criterios) -> Estado:
    """The precedence of §7.1 (and §7.2.7)."""
    for item in criterios.all():
        if not isinstance(item, Criterio):
            raise ClasificadorError(f"not a criterion: {item!r}")
    if Criterio.FALLA in criterios.all():
        return Estado.NO_VERIFICABLE
    if Criterio.PARCIAL in criterios.all():
        return Estado.ACOTADA
    return Estado.FINAL_MODELO


def peor(a: Estado, b: Estado) -> Estado:
    return a if _GRAVEDAD[a] >= _GRAVEDAD[b] else b


def clasificar(
    revision: int,
    criterios: Criterios,
    rango: tuple[Decimal, Decimal] | None,
    rama: Rama,
    anterior: Clasificacion | None,
) -> Clasificacion:
    """The classification of one revision of the evidence, with what is retained."""
    if revision < 1 or (anterior is not None and revision <= anterior.revision):
        raise ClasificadorError("a classification refers to a later revision")
    state = estado(criterios)
    if rango is not None:
        best, worst = rango
        if worst > best:
            raise ClasificadorError("a range is [best, worst], with worst <= best")
        if rama.res != worst:
            raise ClasificadorError("with a range, the settled branch is the worst one")
    if state is Estado.ACOTADA and rango is None:
        raise ClasificadorError("acotada needs its range")
    worst_now = rango[1] if rango is not None else None
    if anterior is None:
        return Clasificacion(revision, criterios, state, rango, rama, state, worst_now, rama)
    # The branch of this revision is admitted as evidence; the settled one only changes to a
    # result equal or worse (F5E2A-05): a better one keeps what was settled, with no gain.
    retained = rama if rama.res <= anterior.rama_retenida.res else anterior.rama_retenida
    retained_worst = anterior.peor_retenido
    if worst_now is not None:
        retained_worst = worst_now if retained_worst is None else min(retained_worst, worst_now)
    return Clasificacion(
        revision,
        criterios,
        state,
        rango,
        rama,
        peor(state, anterior.estado_retenido),
        retained_worst,
        retained,
    )


def corrige(anterior: Clasificacion, nueva: Clasificacion) -> bool:
    """Whether the change of the settled branch needs a ``correccion`` (§7.2.8)."""
    return nueva.rama_retenida != anterior.rama_retenida


def estadistica(clasificacion: Clasificacion | None, objetada: bool = False) -> Estado | None:
    """What the statistics take: final_modelo and acotada, with what is retained, and
    no_verificable apart; a provisional result (no classification yet), never. One with an
    objection to what it rests on (§7.6.6) counts as no_verificable, whatever it says."""
    if clasificacion is None:
        return None
    return Estado.NO_VERIFICABLE if objetada else clasificacion.estado_retenido


__all__ = [
    "Clasificacion",
    "ClasificadorError",
    "Criterio",
    "Criterios",
    "Estado",
    "Rama",
    "clasificar",
    "corrige",
    "estadistica",
    "estado",
    "peor",
]
