"""The programs of the reproduction, one at a time (``02`` §7.8.6).

Rules, as "TP<n> | what failed":
  TP1 one works at a time, the one that has to wake up first, and of several, the first one said;
  TP2 the clock moves only when nobody works, and never goes back;
  TP3 what comes out is the same in every run;
  TP4 one that is killed does nothing else, wherever it was, and one that fails stops everything.
"""

from __future__ import annotations

import random
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta

import pytest

from tools.reproduccion import turnos
from tools.reproduccion.reloj import EPOCA, MICRO
from tools.reproduccion.turnos import Atascado, Planificador, Programa

S = timedelta(seconds=1)


class Hora:
    """The clock, without a base. It fails if it goes back."""

    def __init__(self) -> None:
        self.ahora = EPOCA

    def pon(self, simulada: datetime) -> None:
        check("TP2", simulada >= self.ahora, f"from {self.ahora} to {simulada}")
        self.ahora = simulada


def check(rule: str, fine: bool, detail: str) -> None:
    if not fine:
        raise AssertionError(f"{rule} | {detail}")


@pytest.fixture
def plan() -> Iterator[Planificador]:
    made = Planificador(Hora())  # type: ignore[arg-type]
    yield made
    made.acaba()


def diario(said: list[str], name: str, waits: list[float]) -> Callable[[Programa], None]:
    def body(own: Programa) -> None:
        for wait in waits:
            said.append(f"{own.tic():g} {name}")
            own.dormir(wait)

    return body


def test_the_first_one_that_wakes_up(plan: Planificador) -> None:
    said: list[str] = []
    plan.programa("b", diario(said, "b", [2, 1, 1, 9]))
    plan.programa("a", diario(said, "a", [1, 1, 2, 9]))
    plan.corre(EPOCA + 5 * S)
    want = ["0 b", "0 a", "1 a", "2 b", "2 a", "3 b", "4 b", "4 a"]
    check("TP1", said == want, f"{said}")
    check("TP2", plan.reloj.ahora == EPOCA + 5 * S, f"it stopped at {plan.reloj.ahora}")
    plan.corre(EPOCA + 13 * S)
    check("TP1", said == want, f"after its last turn: {said[len(want) :]}")
    check("TP1", [p.acabado for p in plan.programas] == [False, False], "their last sleep")
    plan.corre(EPOCA + 13 * S + MICRO)
    check("TP1", [p.acabado for p in plan.programas] == [True, True], "they do not end")


@pytest.mark.parametrize("seed", range(20))
def test_any_programs(seed: int) -> None:
    """Against a queue that orders the same waits, and twice the same."""
    rng = random.Random(seed)
    waits = {f"p{i}": [rng.choice([0, 0.5, 1, 1, 3]) for _ in range(rng.randrange(1, 12))]
             for i in range(rng.randrange(1, 5))}  # fmt: skip

    def run(until: list[float]) -> tuple[list[str], int]:
        said: list[str] = []
        most, inside = 0, 0

        def body(own: Programa, name: str) -> None:
            nonlocal most, inside
            for wait in waits[name]:
                inside += 1
                most = max(most, inside)
                said.append(f"{own.tic():g} {name}")
                inside -= 1
                own.dormir(wait)

        plan = Planificador(Hora())  # type: ignore[arg-type]
        for name in waits:
            plan.programa(name, lambda own, name=name: body(own, name))  # type: ignore[misc]
        for end in until:
            plan.corre(EPOCA + end * S)
        plan.acaba()
        return said, most

    want: list[str] = []
    left = {name: (0.0, list(mine)) for name, mine in waits.items()}
    while alive := {name: at for name, (at, mine) in left.items() if mine}:
        name = min(alive, key=lambda x: alive[x])  # of several, the first one said
        at, mine = left[name]
        while mine:
            want.append(f"{at:g} {name}")
            if wait := mine.pop(0):  # without a wait the turn goes on
                left[name] = (at + wait, mine)
                break
    said, most = run([100])
    check("TP1", said == want, f"{said} and not {want}")
    check("TP1", most == 1, f"{most} at once")
    check("TP3", run([1.25, 2, 2, 7, 100])[0] == said, "in another number of parts")


def test_a_killed_one_does_nothing_else(plan: Planificador) -> None:
    said: list[str] = []

    def body(own: Programa) -> None:
        try:
            while True:
                said.append("vive")
                own.dormir(1)
        except Exception:
            said.append("sigue")
        finally:
            own.dormir(1)
            said.append("limpia")

    one, two = plan.programa("a", body), plan.programa("b", diario(said, "b", [1, 1, 1]))
    plan.corre(EPOCA + S)
    plan.mata(one)
    check("TP4", one.acabado and not one.hilo.is_alive(), "it goes on")
    check("TP4", one.error is None, f"{one.error!r}")
    plan.corre(EPOCA + 9 * S)
    check("TP4", said == ["vive", "0 b", "1 b", "2 b"], f"{said}")
    check("TP4", two.acabado, "the other one does not go on")
    never = plan.programa("c", body)
    plan.mata(never)
    check("TP4", said.count("vive") == 1, "one that never had a turn")


def test_one_that_fails_stops_everything(plan: Planificador) -> None:
    said: list[str] = []

    def body(own: Programa) -> None:
        own.dormir(1)
        raise ZeroDivisionError

    plan.programa("a", body)
    plan.programa("b", diario(said, "b", [1] * 9))
    with pytest.raises(ZeroDivisionError):
        plan.corre(EPOCA + 9 * S)
    check("TP4", said == ["0 b"], f"{said}")


def test_one_that_never_gives_back_its_turn(
    plan: Planificador, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(turnos, "ATASCO_S", 0.05)
    over = threading.Event()

    def body(_: Programa) -> None:
        over.wait(20)

    plan.programa("a", body)
    try:
        with pytest.raises(Atascado, match="a"):
            plan.corre(EPOCA + S)
    finally:
        over.set()


def test_told_to_stop(plan: Planificador) -> None:
    said: list[str] = []

    def body(own: Programa) -> None:
        while not own.parado():
            own.dormir(1)
        said.append(f"{own.tic():g}")

    plan.programa("a", body)
    plan.corre(EPOCA + 3 * S)
    plan.parando = True
    plan.corre(EPOCA + 9 * S)
    check("TP4", said == ["3"], f"{said}")
