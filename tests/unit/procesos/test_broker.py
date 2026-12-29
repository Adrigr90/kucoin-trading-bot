"""The loop of ``svc-broker`` (02 §7.7.5) with a simulated clock: rules PR3, PR4 and PR10. The
world says what the base has and what each thing takes; what is checked is written apart, over
the list of what was done and when."""

from __future__ import annotations

import itertools
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest

from kbot.capa.alimento import Corte
from kbot.procesos.broker import Agotada, Bucle, Plan
from kbot.procesos.comun import Averias
from tests.unit.procesos.reloj import T0, RelojFalso, nada


@dataclass
class Vida:
    clave: str
    nace: float  # its consumption
    cierra: float = float("inf")
    suelta: float = float("inf")
    asienta: frozenset[int] = frozenset()  # the batches in which something of it is booked
    rota: tuple[float, float] = (0.0, 0.0)  # between them, its step fails
    agotada: bool = False  # and it is by its limit
    lote: int = -1
    al_dia: bool = False
    paso: float = -1.0


@dataclass
class Mundo:
    reloj: RelojFalso
    vidas: list[Vida] = field(default_factory=list)
    intenciones: dict[str, float] = field(default_factory=dict)  # from when each can be consumed
    rotas: dict[str, float] = field(default_factory=dict)  # until when its consumption fails
    dura: Any = lambda que: 0.02
    primer_lote: float = 0.0
    medias: bool = True  # as a session begins
    falla: Any = lambda que, t: False
    hechos: list[tuple[float, float, str, Any]] = field(default_factory=list)
    consumidas: dict[str, float] = field(default_factory=dict)
    alertas: list[str] = field(default_factory=list)
    rondas: list[tuple[float, Plan]] = field(default_factory=list)
    pedidas: dict[str, float] = field(default_factory=dict)  # since when the owner asks for each
    sin_fin: dict[str, float] = field(default_factory=dict)  # until when its step fails
    resueltas: dict[str, float] = field(default_factory=dict)

    def hacer(self, que: str, dato: Any = None) -> float:
        began = self.reloj.t
        self.reloj.t += self.dura(que)
        self.hechos.append((began, self.reloj.t, que, dato))
        if self.falla(que, began):
            raise RuntimeError(f"{que} fails at {began}")
        return began

    def plan(self) -> Plan | None:
        now = self.hacer("plan")
        if now < self.primer_lote:
            return None
        n = int(now)
        live = sorted(
            (v for v in self.vidas if v.nace <= now < v.suelta), key=lambda v: (v.paso, v.clave)
        )
        found = Plan(
            Corte(n, T0 + timedelta(seconds=n)),
            self.medias,
            tuple(v.clave for v in live if now >= v.cierra),
            tuple(v.clave for v in live if now < v.cierra),
        )
        self.rondas.append((now, found))
        return found

    def pendientes(self) -> Sequence[str]:
        now = self.hacer("pendientes")
        left = [i for i, t in self.intenciones.items() if t <= now and i not in self.consumidas]
        return sorted(left, key=lambda i: (i.startswith("e"), i))

    def consumir(self, intencion: str) -> None:
        now = self.hacer("consumir", intencion)
        if now < self.rotas.get(intencion, 0.0):
            raise RuntimeError(f"{intencion} is broken at {now}")
        assert intencion not in self.consumidas, "PR1 | consumed twice"
        self.consumidas[intencion] = now

    def paso(self, vida: str, lote: Corte) -> None:
        (v,) = [v for v in self.vidas if v.clave == vida]
        now = self.hacer("paso", v)
        first, last = v.rota
        if first <= now < last:
            if v.agotada:
                v.paso = now
                raise Agotada("more than 1 events played")
            raise RuntimeError(f"{vida} does not come back at {now}")
        assert lote.lote >= v.lote, "PR3 | a step that goes back"
        booked = v.asienta & set(range(v.lote + 1, lote.lote + 1))
        v.lote, v.paso, v.al_dia = lote.lote, now, True
        if booked:
            self.medias = True  # in the transaction of the step, that is of this batch

    def peticiones(self) -> Sequence[str]:
        now = self.hacer("peticiones")
        return [p for p, t in self.pedidas.items() if t <= now and p not in self.resueltas]

    def resolver(self, peticion: str) -> None:
        now = self.hacer("resolver", peticion)
        assert peticion not in self.resueltas, "R19 | resolved twice"
        if now < self.sin_fin.get(peticion, 0.0):
            raise RuntimeError(f"{peticion} is broken at {now}")
        self.resueltas[peticion] = now

    def confirmar(self) -> None:
        self.hacer("confirmar")

    def supervisar(self, lote: Corte) -> bool:
        now = self.hacer("supervisar", lote)
        live = [v for v in self.vidas if v.nace <= now < v.suelta]
        whole = all(v.lote == lote.lote or (v.lote < 0 and v.nace > lote.lote) for v in live)
        if whole:
            self.medias = False
        return whole

    def sin_asentar(self) -> None:
        self.hacer("sin_asentar")

    def barrer(self) -> None:
        self.hacer("barrer")

    def latir(self, estado: str) -> None:
        self.hacer("latir", estado)

    def alertar(self, clave: str, dicho: Any, par: Any) -> None:
        self.alertas.append(clave)

    def de(self, que: str) -> list[tuple[float, float, Any]]:
        return [(a, b, d) for a, b, q, d in self.hechos if q == que]


def correr(mundo: Mundo, hasta: float) -> None:
    reloj = mundo.reloj
    reloj.fin = hasta
    Bucle(mundo, reloj, Averias(reloj, mundo.alertar, lambda: False), nada).servir()


def revisar(mundo: Mundo) -> None:
    """What holds in any world."""
    plans = mundo.de("plan")
    lives = {v.clave: v for v in mundo.vidas}
    ends = [a for a, _, _ in plans[1:]] + [float("inf")]
    seen = dict(mundo.rondas)
    failed: dict[str, float] = {}
    for (start, _, _), end in zip(plans, ends, strict=True):
        inside = [h for h in mundo.hechos if start <= h[0] < end]
        steps = [(a, b, d.clave) for a, b, q, d in inside if q == "paso"]
        beats = [a for a, _, q, _ in inside if q == "latir"]
        plan = seen.get(start)
        if plan is None:
            assert not steps, f"PR3 | {start}: a step without a batch"
            continue
        cut = end == float("inf")  # it may have been told to stop inside
        late = {v for v, t in failed.items() if t + 60 > start}
        close = [v for v in plan.cerradas if v not in late]
        want = [
            *(close if plan.medias else close[:1]),
            *(v for v in plan.abiertas if v not in late),
        ]
        got = [v for _, _, v in steps]
        assert got == want or (cut and got == want[: len(got)]), f"PR4 | {start}: {got}, {want}"
        for a, b, v in steps:
            first, last = lives[v].rota
            if first <= a < last:
                failed[v] = b
        marks = [(a, d) for a, _, q, d in inside if q == "supervisar"]
        if not cut:
            assert [d for _, d in marks] == [plan.lote], f"PR3 | {start}: the mark {marks}"
            assert all(b <= marks[0][0] for _, b, _ in steps), f"PR3 | {start}: before a step"
            assert len(beats) == 1 and beats[0] >= marks[0][0], f"PR11 | {start}: {beats}"
    # its cadence: a round begins with what the one before left without confirming
    looks = {b: a for a, b, _ in mundo.de("confirmar")}
    asks = [a for a, _, _ in mundo.de("peticiones")]
    begins = [max((p for p in asks if p <= a), default=a) for a, _, _ in plans]
    for a, b in itertools.pairwise([looks.get(p, p) for p in begins]):
        last = next(y for x, y, q, _ in mundo.hechos if q == "latir" and a <= x < b)
        until = max(a + 1, last + min(last - a, 3))
        assert b >= until - 1e-6, f"PR4 | a round at {a}, and the next at {b}, before {until}"
        idle = [t for t, _ in mundo.reloj.esperas if until + 1e-6 < t < b]
        assert not idle, f"PR4 | a round at {a}, and at {idle} it still waits"
    for t, wait in mundo.reloj.esperas:
        assert wait <= 0.25, f"PR10 | a wait of {wait} at {t}"
    _consumo(mundo)
    _confirmaciones(mundo)
    _peticiones(mundo)
    sweeps = [a for a, _, _ in mundo.de("barrer")]
    assert all(b - a >= 60 for a, b in itertools.pairwise(sweeps)), f"PR10 | {sweeps}"


def _confirmaciones(mundo: Mundo) -> None:
    """At the beginning of a round and after each step, at once; and if it fails, after a second."""
    again, before, since = 0.0, "", 0.0
    for a, b, que, _ in mundo.hechos:
        if que == "peticiones":
            continue
        if que == "confirmar":
            assert a >= again, f"PR12 | a confirmation at {a}, before its time"
            again = b + 1.0 if mundo.falla(que, a) else 0.0
        else:
            left = before in ("paso", "resolver") or (que == "plan" and before != "confirmar")
            assert not left or since < again, f"PR12 | {que} at {a}, and nobody confirms {before}"
        before, since = que, b


def _peticiones(mundo: Mundo) -> None:
    """What the owner asks goes before the steps of the round that finds it, and one that fails is
    tried again after a second, until it has its end."""
    looks = [a for a, _, _ in mundo.de("peticiones")]
    plans = [a for a, _, _ in mundo.de("plan")]
    assert len(looks) >= len(plans), f"R19 | {len(plans)} rounds, and it asks {len(looks)} times"
    for peticion, asked in mundo.pedidas.items():
        tries = [(a, b) for a, b, p in mundo.de("resolver") if p == peticion]
        again = 0.0
        for look in looks[:-1]:  # in the last round it may have been told to stop
            done = mundo.resueltas.get(peticion, float("inf"))
            after = next(p for p in plans if p > look)
            if look < asked or look > done:
                continue
            inside = [(a, b) for a, b in tries if look <= a < after]
            due = [a for a, _ in inside if a >= again]
            assert len(inside) <= 1 and due == [a for a, _ in inside], f"R19 | {inside}, {again}"
            assert inside or look < again, f"R19 | {peticion} waits at {look}"
            again = inside[0][1] + 1.0 if inside else again


def _consumo(mundo: Mundo) -> None:
    """Nobody takes a step, nor waits, with something that could be consumed when it looked."""
    looks = mundo.de("pendientes")
    tried: dict[str, float] = {}
    moments = [(a, q) for q in ("paso", "resolver") for a, _, _ in mundo.de(q)]
    moments += [(t, "espera") for t, _ in mundo.reloj.esperas]
    for a, b, intent in mundo.de("consumir"):
        last = max(x for x, _, _ in looks if x <= a)
        others = [
            i
            for i, t in mundo.intenciones.items()
            if t <= last and mundo.consumidas.get(i, float("inf")) >= a and i != intent
        ]
        for other in others:
            waits = tried.get(other, 0.0) > last
            assert waits or (intent.startswith("e"), intent) < (other.startswith("e"), other), (
                f"PR10 | {intent} at {a}, and {other} waits"
            )
        broken = a < mundo.rotas.get(intent, 0.0)
        assert a >= tried.get(intent, 0.0), f"PR10 | {intent} at {a}, before its time"
        tried[intent] = b + (1.0 if broken else 0.0)
    for t, what in moments:
        last = max((x for x, _, _ in looks if x <= t), default=None)
        assert last is not None, f"PR10 | a step at {t} without looking at what is consumed"
        for i, since in mundo.intenciones.items():
            done = mundo.consumidas.get(i, float("inf"))
            hours = [b for a, b, d in mundo.de("consumir") if d == i and b <= t]
            waits = bool(hours) and hours[-1] + 1.0 > last
            assert since > last or done <= t or waits, f"PR10 | {what} at {t}, and {i} waits"


def azar(seed: int) -> tuple[Mundo, float]:
    rnd = random.Random(seed)
    hasta = rnd.choice([12.0, 90.0])
    cost = {q: rnd.choice([0.001, 0.02, 0.3]) for q in ("paso", "consumir", "supervisar", "plan")}
    slow = rnd.choice([0.0, 0.0, 0.01])

    def dura(que: str) -> float:
        base = cost.get(que, 0.001) * rnd.uniform(0.5, 1.5)
        return base + (rnd.uniform(1, 25) if rnd.random() < slow else 0.0)

    vidas = []
    for n in range(rnd.randint(0, 7)):
        nace = rnd.uniform(-20, hasta)
        cierra = nace + rnd.uniform(1, 60)
        broken = rnd.uniform(0, hasta)
        vidas.append(
            Vida(
                f"v{n}",
                nace,
                cierra,
                cierra + rnd.uniform(5, 90),
                frozenset(rnd.sample(range(100), rnd.choice([0, 3, 60]))),
                (broken, broken + 70) if rnd.random() < 0.2 else (0.0, 0.0),
                rnd.random() < 0.5,
            )
        )
    intents = {f"{rnd.choice('ce')}{n}": rnd.uniform(0, hasta) for n in range(rnd.randint(0, 12))}
    mundo = Mundo(
        RelojFalso(rnd.uniform(0, 1)),
        vidas,
        intents,
        {i: t + rnd.uniform(0, 4) for i, t in intents.items() if rnd.random() < 0.15},
        dura,
        rnd.choice([0.0, 0.0, 5.0]),
    )
    for n in range(rnd.choice([0, 0, 1, 3])):
        mundo.pedidas[f"p{n}"] = asked = rnd.uniform(-1, hasta)
        if rnd.random() < 0.4:
            mundo.sin_fin[f"p{n}"] = asked + rnd.uniform(0, 5)
    if rnd.random() < 0.3:
        broken = rnd.uniform(0, hasta)
        mundo.falla = lambda que, t: que == "confirmar" and broken <= t < broken + 5
    return mundo, hasta


@pytest.mark.parametrize("block", range(8))
def test_in_any_world(block: int) -> None:
    reached: Counter[str] = Counter()
    for seed in range(block * 20, block * 20 + 20):
        mundo, hasta = azar(seed)
        try:
            correr(mundo, hasta)
            revisar(mundo)
        except AssertionError as error:
            raise AssertionError(f"{error} (seed {seed})") from error
        reached.update(d for _, _, d in mundo.de("latir"))
        reached.update(a.split(":")[0] for a in mundo.alertas)
    want = {"completa", "a_medias", "sin_lote", "vida", "consumo", "confirmar", "peticion"}
    assert set(reached) == want, f"PR4 | what the worlds reach: {reached}"


def hacer(hasta: float = 30.0, **de: Any) -> Mundo:
    mundo = Mundo(RelojFalso(0.5), **de)
    correr(mundo, hasta)
    revisar(mundo)
    return mundo


def test_the_first_round_takes_every_life_and_the_next_ones_a_closed_one_by_turns() -> None:
    lives = [Vida("a1", -9.0), *(Vida(f"c{n}", -9.0, -1.0) for n in range(3))]
    done = hacer(6.0, vidas=lives)
    turns = [[] for _ in done.rondas]
    for a, _, v in done.de("paso"):
        turns[sum(t <= a for t, _ in done.rondas) - 1].append(v.clave)
    assert turns[0] == ["c0", "c1", "c2", "a1"], f"PR4 | the recovery: {turns[0]}"
    assert turns[1:4] == [["c0", "a1"], ["c1", "a1"], ["c2", "a1"]], f"PR4 | {turns}"


def test_something_booked_leaves_the_next_round_whole() -> None:
    """A closed life that was not stepped in the round of the booking is up to date in the next
    one, and then the account is whole."""
    lives = [Vida("a1", -9.0, asienta=frozenset({3})), Vida("c1", -9.0, -1.0), Vida("c2", -9.0, -1)]
    done = hacer(8.0, vidas=lives)
    states = [d for _, _, d in done.de("latir")]
    assert states[0] == "completa" and "completa" in states[4:6], f"PR4 | {states}"


def test_a_life_that_fails_does_not_stop_the_others() -> None:
    lives = [Vida("a1", -9.0, rota=(5.0, 70.0)), Vida("a2", -9.0), Vida("c1", -9.0, -1.0)]
    done = hacer(140.0, vidas=lives)
    tries = [a for a, _, v in done.de("paso") if v.clave == "a1" and 5 <= a < 131]
    assert len([t for t in tries if t < 70]) == 2 and tries[1] - tries[0] >= 60, f"PR3 | {tries}"
    others = [a for a, _, v in done.de("paso") if v.clave == "a2"]
    assert max(b - a for a, b in itertools.pairwise(others)) < 1.5, "PR3 | the other one waits"
    told = ["vida:a1:RuntimeError: a# does not come back at #.#"]
    assert done.alertas == told, f"PR10 | {done.alertas}"
    states = [(a, d) for a, _, d in done.de("latir")]
    assert {d for a, d in states if 6 < a < 60} == {"a_medias"}, "PR4 | whole, with a life behind"
    assert states[-1][1] == "completa", "PR4 | and it does not end"


def test_what_can_be_consumed_waits_for_no_round() -> None:
    """With a round of 10 lives of 0.3 s: what arrives in the middle goes before the next step."""
    lives = [Vida(f"a{n}", -9.0) for n in range(10)]
    done = hacer(
        20.0, vidas=lives, intenciones={"e1": 7.1, "c1": 7.1, "e2": 12.05}, dura=lambda que: 0.3
        if que == "paso" else 0.001,
    )  # fmt: skip
    first, second = done.consumidas["c1"], done.consumidas["e1"]
    assert 7.1 <= first < second < 7.6, f"PR10 | the exit at {first} and the entry at {second}"
    assert done.consumidas["e2"] < 12.5, f"PR10 | {done.consumidas}"


def test_a_long_round_is_followed_by_a_pause_as_long_up_to_a_limit() -> None:
    for cost, pause in ((0.1, 0.9), (1.4, 1.4), (6.0, 3.0)):
        done = hacer(60.0, vidas=[Vida("a1", -9.0)], dura=lambda que, c=cost: c * (que == "paso"))
        beats, plans = done.de("latir"), done.de("plan")
        waits = [round(b[0] - a[1], 3) for a, b in zip(beats, plans[1:], strict=False)]
        assert set(waits) == {pause}, f"PR4 | after a round of {cost}: {waits[:3]}"
