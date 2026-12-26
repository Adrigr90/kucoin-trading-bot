"""What the measures of a crossing say (02 §7.7.10; PR12 of §7.7.11), without a base.

The oracle does not look at the bounds: it goes over every instant at which the crossing and the
COMMIT could have been, and says what all of them have in common."""

from __future__ import annotations

import itertools
import random
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from kbot.sim.tiempos import Comprobacion, Recorrido, Tiempos, Tramo, conformidad
from tools import medir_recorrido as medir
from tools.medir_recorrido import Camino, Paso, Salida

T0 = datetime(2026, 12, 25, 12, tzinfo=UTC)
S = timedelta(seconds=1)
FIN = 60  # later than any deadline of the cases


def check(rule: str, good: bool, what: str) -> None:
    if not good:
        raise AssertionError(f"{rule} | {what}")


def t(seconds: float) -> datetime:
    return T0 + seconds * S


def oraculo(
    cruce: int, hasta: int, plazo: int, horas: Sequence[int], confirmado: int | None
) -> str:
    """By whole seconds: ``horas`` are those of the step, the last one before its COMMIT."""
    if any(b < a for a, b in itertools.pairwise(horas)):
        return "indeterminado"  # nobody knows which are right
    if confirmado is not None and confirmado < horas[-1]:
        confirmado = None  # it is not of after the COMMIT, so it says nothing of it
    ends = range(horas[-1], (FIN if confirmado is None else confirmado) + 1)
    said = {end - crossed <= plazo for end in ends for crossed in range(cruce, hasta + 1)}
    return {(True,): "cumplimiento", (False,): "exceso"}.get(tuple(said), "indeterminado")


Caso = tuple[int, int, int, tuple[int, ...], int | None]


def casos(n: int, seed: int) -> list[Caso]:
    """Around the deadline, where the bounds decide, and some with a clock that goes back."""
    dice = random.Random(seed)
    out: list[Caso] = []
    for _ in range(n):
        crossed, tau = dice.randrange(5), dice.randrange(1, 6)
        until = crossed + dice.choice((0, 0, 0, 2))
        last = crossed + tau + dice.randrange(-3, 6)
        hours = sorted(last - dice.randrange(4) for _ in range(4))
        if dice.random() < 0.15:
            dice.shuffle(hours)
        ended = None if dice.random() < 0.2 else last + dice.randrange(-1, 5)
        out.append((crossed, until, tau, (*hours, last), ended))
    return out


def paso(horas: Sequence[int], confirmado: int | None, clase: str = "medida") -> Paso:
    return Paso(
        *(("vida", 7), t(horas[0] - 1), None, *(t(h) for h in horas), {}),
        clase=None if confirmado is None else clase,
        confirmado=None if confirmado is None else t(confirmado),
    )


def camino(caso: Caso, **changes: Any) -> Camino:
    crossed, until, tau, hours, ended = caso
    path = Camino(
        *("p", "stop:1", "orden", t(crossed), t(until), tau * S, None), paso(hours, ended)
    )
    return replace(path, **changes)


def test_a_path_says_only_what_its_bounds_prove() -> None:
    seen = set()
    for caso in casos(4000, 1):
        want = oraculo(*caso)
        got = medir.resultado(camino(caso))
        check("PR12", got == want, f"{caso}: {got}, and it is {want}")
        seen.add(want)
    check("PR12", seen == set(medir.RESULTADOS), f"the cases never give all: {seen}")


@pytest.mark.parametrize(
    ("what", "caso", "want"),
    [
        # the case of the design: done in 3, and its measure is lost until 100
        ("a measure that is lost", (0, 0, 12, (1, 1, 2, 3, 3), 100), "indeterminado"),
        ("the same, measured", (0, 0, 12, (1, 1, 2, 3, 3), 3), "cumplimiento"),
        ("up to the very deadline", (0, 0, 12, (1, 1, 2, 3, 3), 12), "cumplimiento"),
        ("written in the very deadline", (0, 0, 12, (1, 1, 2, 3, 12), 13), "indeterminado"),
        ("written after it", (0, 0, 12, (1, 1, 2, 3, 13), None), "exceso"),
        ("without any confirmation", (0, 0, 12, (1, 1, 2, 3, 3), None), "indeterminado"),
        ("confirmed before it was written", (0, 0, 12, (1, 1, 2, 3, 5), 4), "indeterminado"),
        ("an excess with that same clock", (0, 0, 1, (1, 1, 2, 3, 5), 4), "exceso"),
        ("a minute that may excuse it", (0, 60, 12, (1, 1, 2, 3, 70), 71), "indeterminado"),
        ("one that does not", (0, 60, 12, (1, 1, 2, 3, 73), 74), "exceso"),
        ("a clock that went back", (0, 0, 1, (30, 30, 30, 30, 20), 40), "indeterminado"),
    ],
)
def test_the_cases_of_the_design(what: str, caso: Caso, want: str) -> None:
    got = medir.resultado(camino(caso))
    check("PR12", got == want, f"{what}: {got}")


def test_without_its_times_nothing_is_known() -> None:
    path = camino((0, 0, 12, (1, 1, 2, 3, 3), 3), paso=None)
    check("PR12", medir.resultado(path) == "indeterminado", "a step that kept no times")
    said = medir.operacion([path], [])
    check("PR12", said["sin_tiempos"] == 1, f"{said}")
    check("PR12", said["resultados"]["orden"]["indeterminado"] == 1, f"{said['resultados']}")


def test_only_what_has_its_two_ends_is_in_a_percentile() -> None:
    """The step in 2, 3, 5, 9 and 10, of a batch written in 1; committed by 11 as it was read, or
    by 500 as it was found by another session."""
    hours = (2, 3, 5, 9, 10)
    base = replace(paso(hours, 11), recibidos={"stop:1": t(0.5)})
    path = Camino("p", "stop:1", "orden", t(0), t(0), 12 * S, t(1.5), base)
    late = replace(base, clave=("vida", 8), clase="acotada", confirmado=t(500))
    back = replace(paso((9, 3, 5, 9, 10), 11), clave=("vida", 9))
    said = medir.operacion([path], [base, late, back])
    want = {
        **{"recepcion": (1, 0.5), "liberacion": (1, 1.0), "entre_pasos": (2, 1.0)},
        **{"cuenta": (2, 2.0), "calculo": (2, 4.0), "escritura": (2, 1.0)},
    }
    got = {name: (v["n"], v["max"]) for name, v in said["tramos_s"].items()}
    check("PR12", got == want, f"the segments: {got}")
    check("PR12", said["pasos_con_el_reloj_atrasado"] == 1, f"{said}")
    kinds = {"medida": 2, "acotada": 1, "ninguna": 0}
    check("PR12", said["confirmaciones"] == kinds, f"{said['confirmaciones']}")
    ended = said["cotas_s"]["confirmacion"]["hasta"]
    check("PR12", (ended["n"], ended["max"]) == (1, 1.0), f"what only bounds is told: {ended}")


def test_nothing_of_a_step_whose_hours_go_back_is_in_a_percentile() -> None:
    """F5E6B-05: nor the reception and the release of what it crossed, though they are positive. The
    same path with its hours in order does count."""
    for hours, samples in (((2, 3, 5, 4, 6), 0), ((2, 3, 4, 5, 6), 1)):
        step = replace(paso(hours, 7), recibidos={"stop:1": t(1)})
        path = Camino("p", "stop:1", "orden", t(0), t(0), 12 * S, t(1.5), step)
        said = medir.operacion([path], [step])
        got = {name: v["n"] for name, v in said["tramos_s"].items()}
        names = ("recepcion", "liberacion", "entre_pasos", "cuenta", "calculo", "escritura")
        check("PR12", got == (dict.fromkeys(names, 1) if samples else {}), f"{hours}: {got}")
        bounds = said["cotas_s"]
        found = (bounds["publicacion"]["hasta"], bounds["confirmacion"]["hasta"])
        check("PR12", all((f is not None) == bool(samples) for f in found), f"{hours}: {found}")
        check("PR12", said["pasos_con_el_reloj_atrasado"] == 1 - samples, f"{hours}: {said}")
        proved = said["resultados"]["orden"]
        want = "cumplimiento" if samples else "indeterminado"
        check("PR12", proved[want] == 1 and sum(proved.values()) == 1, f"{hours}: {proved}")


@pytest.mark.parametrize(
    ("unseen", "want"),
    [(None, (-0.5, 0.5)), (0.5, (-0.5, 0.5)), (1.75, (0.25, 0.5)), (3.0, None)],
)
def test_when_a_batch_was_published_is_between_bounds(
    unseen: float | None, want: tuple[float, float] | None
) -> None:
    """Written in 1 and seen in 2, of what was released in 1.5: not before the last look that did
    not see it, nor before it was written."""
    step = replace(paso((2, 3, 5, 9, 10), 11), no_visto=None if unseen is None else t(unseen))
    path = Camino("p", "stop:1", "orden", t(0), t(0), 12 * S, t(1.5), step)
    got = medir.publicacion(path)
    found = None if got is None else tuple(x.total_seconds() for x in got)
    check("PR12", found == want, f"not seen until {unseen}: {found}")


def test_a_candle_has_no_reception_of_its_crossing() -> None:
    """Its instant is not known: only its minute."""
    step = replace(paso((62, 63, 64, 65, 66), 67), recibidos={"stop:1": t(61)})
    path = Camino("p", "stop:1", "orden", t(0), t(60), 12 * S, t(62), step)
    check("PR12", medir.tramos_del_cruce(path) == {"liberacion": S}, "a minute is an instant")
    check("PR12", medir.resultado(path) == "indeterminado", "nobody knows when in its minute")


def test_the_percentiles_are_values_that_were_measured() -> None:
    dice = random.Random(3)
    for n in (1, 2, 19, 20, 21, 100, 101):
        values = [dice.randrange(1000) * S for _ in range(n)]
        said = medir.percentiles(values)
        assert said is not None
        for name, share in (("p50", 0.50), ("p95", 0.95), ("p99", 0.99), ("max", 1.0)):
            under = sum(v.total_seconds() <= said[name] for v in values)
            below = sum(v.total_seconds() < said[name] for v in values)
            check("PR12", said[name] * S in values, f"{name} of {n} was not measured")
            check("PR12", under >= share * n > below, f"{name} of {n}: {below} and {under}")
    check("PR12", medir.percentiles([]) is None, "something of nothing")


def test_the_check_of_the_model_goes_apart_and_as_it_is() -> None:
    """§7.2.4: one that does not fail, one that already fails when it acts, one that does only until
    its confirmation, one still open and one of which nobody kept the reception. The hours of the
    process are in none."""
    times = Tiempos(L=2 * S, V=20 * S, lam=S / 5, c=S / 2, delta=4 * S, ejecucion=10 * S)
    good = Recorrido(t(0), t(1), t(2), t(3), t(4), t(4.5))
    slow = Recorrido(t(0), t(3), t(4), t(5), t(13), t(13.5))
    edge = Recorrido(t(0), t(1), t(2), t(3), t(11.75), t(12.25))
    still = Recorrido(t(0), t(1), t(2), t(3))
    exits = [Salida(r, conformidad(r, times)) for r in (good, slow, edge, still)]
    said = medir.modelo([*exits, Salida(None, None)])
    counts = ("salidas", "conformes", "no_conformes", "abiertas", "sin_recepcion")
    check("PR12", [said[k] for k in counts] == [5, 1, 2, 1, 1], f"{said}")
    fails = {str(Comprobacion.TOTAL): 2, str(Comprobacion.RECEPCION): 1}
    check("PR12", said["incumple"] == fails, f"{said['incumple']}")
    where = {str(Tramo.ACTUACION): 1, str(Tramo.CONFIRMACION): 1}
    check("PR12", said["tramo_excedido"] == where, f"{said}")
    spent = said["tramos_s"][str(Tramo.CONFIRMACION)]
    check("PR12", (spent["n"], spent["max"]) == (3, 0.5), f"c, of the three that ended: {spent}")
