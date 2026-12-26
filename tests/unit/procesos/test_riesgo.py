"""The loop of ``svc-risk`` (02 §7.7.4) with a simulated clock: rules PR2 and PR10. What each thing
does and takes is of a world at random; the loop decides only when it is done. What is checked is
written apart, over the list of what was done and when."""

from __future__ import annotations

import itertools
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest

from kbot.procesos.comun import Averias
from kbot.procesos.riesgo import Bucle, Solicitud
from kbot.puente.calendario import Calendario
from tests.unit.procesos.reloj import T0, RelojFalso, nada

LAP = 15.0
PAR = ("FUTURES", "XBTUSDTM")


@dataclass
class Pedida:
    """A request of the world: when it is registered, and when its coverage comes."""

    clave: str
    nace: float
    cubierta: float = 0.0
    plazo: float | None = None  # of an entry
    rota: float = 0.0  # until when each attempt fails
    fin: tuple[float, str] | None = None

    def solicitud(self) -> Solicitud:
        kind = "cierre" if self.plazo is None else "entrada"
        plazo = None if self.plazo is None else T0 + timedelta(seconds=self.plazo)
        return Solicitud(self.clave, kind, "0" * 64, PAR, plazo)


@dataclass
class Mundo:
    """What the base would say, and what each thing takes. It keeps what was done and when."""

    reloj: RelojFalso
    pedidas: list[Pedida] = field(default_factory=list)
    dura: Any = lambda que: 0.02  # the seconds of each thing
    medias_en: Any = lambda t: False
    latido: float = 0.0  # the first beat of the watchdog
    listo: float = 0.0  # when the start is complete
    faltan: int = 0  # of what the bridge needs in memory
    por_auditar: int = 0
    falla: Any = lambda que, t: False
    hechos: list[tuple[float, float, str, Any]] = field(default_factory=list)
    hechas: set[float] = field(default_factory=set)  # the evaluations of the bridge that count
    alertas: list[str] = field(default_factory=list)

    def hacer(self, que: str, dato: Any = None) -> float:
        """The instant in which it takes the account, or reads: the one of the beginning."""
        began = self.reloj.t
        self.reloj.t += self.dura(que)
        self.hechos.append((began, self.reloj.t, que, dato))
        if self.falla(que, began):
            raise RuntimeError(f"{que} fails at {began}")
        return began

    def puente(self, e: datetime) -> Any:
        s = (e - T0).total_seconds()
        at = self.hacer("puente", s) + self.reloj.pared
        if round(at, 6) < s:
            return "pronto"
        if at > s + 5 or self.faltan:
            return "perdida"
        self.hechas.add(s)
        return "hecha"

    def preparar(self, e: datetime) -> int:
        self.hacer("preparar", (e - T0).total_seconds())
        self.faltan = max(0, self.faltan - 1)
        return self.faltan

    def solicitudes(self) -> Sequence[Solicitud]:
        now = self.hacer("solicitudes")
        found = [p for p in self.pedidas if p.nace <= now and p.fin is None]
        found.sort(key=lambda p: (p.plazo is not None, p.plazo or p.nace, p.clave))
        return [p.solicitud() for p in found]

    def decidir(self, solicitud: Solicitud) -> None:
        (p,) = [p for p in self.pedidas if p.clave == solicitud.intencion]
        at = self.hacer("decidir", p)
        assert p.fin is None and p.nace <= at, "PR10 | decided twice, or before it exists"
        if at < p.rota:
            raise RuntimeError(f"{p.clave} is broken at {at}")
        if p.plazo is not None and at > p.plazo:
            p.fin = at, "sin_cobertura" if p.cubierta > p.plazo else "admision_vencida"
        elif at >= p.cubierta and (p.plazo is None or not self.medias_en(at)):
            p.fin = at, "decidida"

    def watchdog(self) -> bool:
        return self.hacer("watchdog") >= self.latido

    def medias(self) -> bool:
        half = bool(self.medias_en(self.reloj.t))
        self.hacer("medias", half)
        return half

    def barrer(self) -> None:
        self.hacer("barrer")

    def arrancar(self) -> bool:
        return self.hacer("arrancar") >= self.listo

    def evaluar(self) -> bool:
        half = bool(self.medias_en(self.reloj.t))
        self.hacer("evaluar", half)
        return not half

    def auditar(self) -> bool:
        self.hacer("auditar")
        self.por_auditar -= 1
        return self.por_auditar >= 0

    def perdidas(self, desde: datetime) -> None:
        self.hacer("perdidas", (desde - T0).total_seconds())

    def latir(self, estado: str) -> None:
        self.hacer("latir", estado)

    def alertar(self, clave: str, dicho: Any, par: Any) -> None:
        self.alertas.append(clave)

    def de(self, que: str) -> list[tuple[float, float, Any]]:
        return [(a, b, d) for a, b, q, d in self.hechos if q == que]


def correr(mundo: Mundo, hasta: float) -> Bucle:
    reloj = mundo.reloj
    reloj.fin = hasta
    averias = Averias(reloj, mundo.alertar, lambda: False)
    bucle = Bucle(mundo, reloj, averias, Calendario(), nada)
    bucle.servir()
    return bucle


LECTURAS = {"solicitudes", "medias", "watchdog"}


def revisar(mundo: Mundo, hasta: float) -> None:
    """What holds in any world."""
    hechos = [h for h in mundo.hechos if h[2] not in LECTURAS]
    evaluada = next((b for a, b, q, _ in hechos if q == "evaluar"), float("inf"))
    alive = min(max(mundo.latido, 0.0), 60.0)
    first = next((a for a, _, q, _ in hechos if q == "evaluar"), float("inf"))
    assert first >= alive, f"PR2 | the first evaluation at {first}, and the watchdog at {alive}"
    hechas = [d for a, _, d in mundo.de("puente") if round(a, 6) >= d]
    assert hechas == sorted(set(hechas)), f"PR10 | an evaluation of the bridge twice: {hechas}"
    for a, _, e in mundo.de("puente"):
        assert a <= e + 5 and e % LAP == 0, f"PR10 | the evaluation of {e} at {a}"

    made = {e: a for a, _, e in mundo.de("puente") if round(a, 6) >= e}
    began = mundo.hechos[0][0]
    grid = [LAP * k for k in range(int(hasta // LAP) + 4) if LAP * k >= began]
    for a, _, que, dato in hechos:
        if que in ("puente", "perdidas"):  # to tell it is part of losing it
            continue
        for e in grid:
            assert a < e or a > e + 5 or made.get(e, a) < a, (
                f"PR10 | {que} at {a}, before the evaluation of {e}"
            )
        following = min(e for e in grid if e > a)
        if que == "auditar":
            assert a < following - 2, f"PR10 | an audit at {a}, before {following}"
        if que != "decidir":
            continue
        assert a >= evaluada, f"PR2 | {dato.clave} at {a}, before the first evaluation"
        if dato.plazo is not None:
            assert a < following - 2, f"PR10 | an entry at {a}, before {following}"
    _sin_puente(mundo, grid, made)
    _orden(mundo, hechos, evaluada)
    _esperas(mundo, grid, evaluada)
    _vueltas(mundo, hechos, made)


def _sin_puente(mundo: Mundo, grid: list[float], made: dict[float, float]) -> None:
    """Told once each time that four evaluations in a row are lost, with the first of them."""
    last = max(mundo.hechos[-1][0], 0.0)
    want, run = [], 0
    for e in grid:
        if made.get(e, e + 5) > last - 0.1 or (e not in made and e + 5 >= last):
            break  # it was told to stop meanwhile
        run = 0 if e in mundo.hechas else run + 1
        if run == 4:
            want.append(e - 3 * LAP)
    told = [d for _, _, d in mundo.de("perdidas")]
    assert told[: len(want)] == want and len(told) <= len(want) + 1, f"PR10 | {told}, not {want}"


def _orden(mundo: Mundo, hechos: list[Any], evaluada: float) -> None:
    """The first attempt of an exit before anything else; between two of an exit that waits, one of
    an entry; in each class, the one that waits since longest; and nobody waits for nothing."""
    tried: dict[str, float] = {}  # when each may be tried again
    repeated = False  # the last attempt was another one of an exit
    looks = [(a, b) for a, b, q, _ in mundo.hechos if q == "solicitudes"]
    for a, b, que, dato in hechos:
        if que in ("puente", "perdidas") or (que != "decidir" and (not looks or a < looks[0][1])):
            continue
        seen, known = max((x, y) for x, y in looks if y <= a)  # the last look before it
        if que != "decidir":
            new = [p.clave for p in mundo.pedidas if p.plazo is None and p.nace <= seen]
            new = [clave for clave in new if clave not in tried]
            assert not new, f"PR10 | {que} at {a}, and the exits {new} wait"
            continue
        could = [
            p
            for p in mundo.pedidas
            if p.nace <= seen
            and (p.fin is None or p.fin[0] >= a)
            and tried.get(p.clave, 0.0) <= known
        ]
        assert dato in could, f"PR10 | {dato.clave} at {a}, before its time"
        new = [p.clave for p in could if p.plazo is None and p.clave not in tried]
        assert not new or dato.clave in new, f"PR10 | {dato.clave} at {a}, and the exits {new} wait"
        kinds = {p.plazo is None for p in could}
        entries = a < min(LAP * k for k in range(1000) if LAP * k > a) - 2
        if not new and len(kinds) == 2 and entries:
            turn = "an entry" if repeated else "an exit"
            assert (dato.plazo is None) != repeated, f"PR10 | {dato.clave} at {a}: {turn} waits"
        for p in could:
            if (p.plazo is None) == (dato.plazo is None):
                mine, its = (tried.get(k.clave, float("-inf")) for k in (dato, p))
                assert (mine, dato.plazo or 0) <= (its, p.plazo or 0) or mine < its, (
                    f"PR10 | {dato.clave} at {a}, and {p.clave} waits since {its}"
                )
        repeated = dato.plazo is None and dato.clave in tried
        tried[dato.clave] = b + (1.0 if a < dato.rota else 0.25)


def _esperas(mundo: Mundo, grid: list[float], evaluada: float) -> None:
    """It waits a quarter of a second at most, and never with a request that can be tried."""
    ends = {}
    for _, b, q, d in mundo.hechos:
        if q == "decidir":
            ends.setdefault(d.clave, []).append(b)
    for t, wait in mundo.reloj.esperas:
        assert wait <= 0.25, f"PR10 | a wait of {wait} at {t}"
        looked = [a for a, _, q, _ in mundo.hechos if q == "solicitudes" and a <= t]
        if t < evaluada or not looked or wait <= 0.01:  # the base said that it is not time yet
            continue
        entries = t < min(e for e in grid if e >= t) - 2
        for p in mundo.pedidas:
            tried = [b for b in ends.get(p.clave, ()) if b <= t]
            ready = (tried[-1] + (1.0 if tried[-1] < p.rota + 1 else 0.25)) if tried else p.nace
            live = p.fin is None or p.fin[0] >= t
            could = p.nace <= looked[-1] and ready < looked[-1] and (p.plazo is None or entries)
            assert not (live and could), f"PR10 | it waits at {t}, and {p.clave} since {ready}"


def _laps(mundo: Mundo, made: dict[float, float]) -> list[float]:
    """When each lap begins: with its evaluation, or when it is seen that it is lost."""
    times = [a for a, _, _, _ in mundo.hechos]
    grid = [LAP * k for k in range(int(times[-1] // LAP) + 1) if LAP * k >= times[0]]
    lost = [min((a for a in times if a > e + 5), default=None) for e in grid if e not in made]
    return sorted({*made.values(), *(a for a in lost if a is not None)})


def _vueltas(mundo: Mundo, hechos: list[Any], made: dict[float, float]) -> None:
    """Once per lap, and in its order."""
    starts = [0.0, *_laps(mundo, made), float("inf")]
    for start, end in itertools.pairwise(starts):
        lap = [(a, q, d) for a, _, q, d in hechos if start <= a < end]
        times = Counter(q for _, q, _ in lap)
        assert times["barrer"] <= 1 and times["latir"] <= 1, f"PR10 | {start}: {times}"
        assert times["auditar"] <= 100, f"PR10 | {start}: {times['auditar']} audits"
        evals = [(a, d) for a, q, d in lap if q == "evaluar" and not mundo.falla(q, a)]
        halves = [d for _, d in evals]
        assert halves == sorted(halves, reverse=True) and halves.count(False) <= 1, (
            f"PR10 | {start}: the evaluations of the account {evals}"
        )
        waited = 0
        for a, _ in evals:
            seen = [d for _, y, d in mundo.de("medias") if y <= a][-1]
            waited += seen
            assert not seen or a >= start + 3, f"PR4 | {start}: half settled at {a}"
        assert waited <= 1, f"PR4 | {start}: {waited} evaluations half settled"
        beats = [a for a, q, _ in lap if q == "latir"]
        if beats:
            assert evals and evals[0][0] < beats[0] and times["barrer"], (
                f"PR11 | {start}: a beat at {beats[0]}, before the lap is done"
            )
        _progresa(mundo, start, end)


def _progresa(mundo: Mundo, start: float, end: float) -> None:
    """Whatever waits, each lap has its sweep, its evaluation and its beat, and one that found the
    account half settled looks at it again until it is whole (F5E6A-02)."""
    lap = [h for h in mundo.hechos if start <= h[0] < end]
    first = next((a for a, _, q, _ in mundo.hechos if q == "evaluar"), float("inf"))
    if first >= start or end - start < 14 or end == float("inf"):
        return  # it has not begun, or it is not a whole lap
    if any(b - a > 1 or mundo.falla(q, a) for a, b, q, _ in lap):
        return  # something took its time from the rest, or fails
    times = Counter(q for _, _, q, _ in lap)
    done = [times[q] > 0 for q in ("barrer", "evaluar", "latir")]
    assert all(done), f"PR10 | {start}: without its sweep, its evaluation or its beat: {times}"
    whole = any(q == "evaluar" and not d for _, _, q, d in lap)
    assert whole or times["medias"] >= 4, f"PR10 | {start}: it does not look again: {times}"


def azar(seed: int) -> tuple[Mundo, float]:
    rnd = random.Random(seed)
    hasta = rnd.choice([40.0, 100.0])
    cost = {
        q: rnd.choice([0.001, 0.02, 0.2, 0.6])
        for q in ("puente", "preparar", "decidir", "evaluar", "arrancar", "barrer", "auditar")
    }
    slow = rnd.choice([0.0, 0.0, 0.01])  # the times that something takes seconds

    def dura(que: str) -> float:
        base = cost.get(que, 0.001) * rnd.uniform(0.5, 1.5)
        return base + (rnd.uniform(1, 25) if rnd.random() < slow else 0.0)

    pedidas = []
    for n in range(rnd.randint(0, 14)):
        nace = rnd.uniform(0, hasta)
        if rnd.random() < 0.4:
            pedidas.append(Pedida(f"c{n}", nace))
        else:
            e = nace - nace % LAP
            cubierta = nace + rnd.choice([0.0, 1.0, 1.5, 4.99, 6.0])
            pedidas.append(Pedida(f"e{n}", nace, cubierta, e + 5))
        if rnd.random() < 0.15:
            pedidas[-1].rota = nace + rnd.uniform(0, 5)
    # the rounds of the broker: something is booked in some of them
    booked = rnd.choice([0.0, 0.3, 1.0])
    rounds = {k: rnd.random() < booked for k in range(200)}
    share = rnd.uniform(0.1, 0.6)
    broken = rnd.choice([None, None, "evaluar", "puente", "preparar", "barrer", "auditar"])
    mundo = Mundo(
        RelojFalso(rnd.uniform(0, 0.1)),
        pedidas,
        dura,
        lambda t: rounds[int(t)] and t % 1 < share,
        rnd.choice([0.0, 0.0, 5.0, 70.0]),
        rnd.choice([0.0, 0.0, 20.0]),
        rnd.choice([0, 0, 5, 30]),
        rnd.choice([0, 3, 500]),
        lambda que, t: que == broken and t % 30 < 7,
    )
    return mundo, hasta


@pytest.mark.parametrize("block", range(8))
def test_in_any_world(block: int) -> None:
    ends: Counter[str] = Counter()
    for seed in range(block * 40, block * 40 + 40):
        mundo, hasta = azar(seed)
        try:
            correr(mundo, hasta)
            revisar(mundo, hasta)
        except AssertionError as error:
            raise AssertionError(f"{error} (seed {seed})") from error
        ends.update(p.fin[1] for p in mundo.pedidas if p.fin is not None)
    assert len(ends) == 3, f"PR10 | what the worlds reach: {ends}"


def hacer(pedidas: list[Pedida], hasta: float = 60.0, **de: Any) -> Mundo:
    mundo = Mundo(RelojFalso(0.5), pedidas, **de)
    correr(mundo, hasta)
    revisar(mundo, hasta)
    return mundo


def test_an_entry_alone_is_decided_as_soon_as_it_has_its_coverage() -> None:
    """The evaluation of 15 asks for it, and the recorder answers with its next batches."""
    late = Pedida("e2", 30.1, 35.05, 35.0)
    ends = hacer([Pedida("e1", 15.1, 16.1, 20.0), late, Pedida("e3", 45.1, 49.99, 50.0)])
    first, second, third = (p.fin for p in ends.pedidas)
    assert first is not None and first[1] == "decidida" and 16.1 <= first[0] <= 16.5, f"{first}"
    assert second is not None and second[1] == "sin_cobertura" and second[0] < 35.5, f"{second}"
    # with its coverage 10 ms before the deadline and the next attempt after it: too late
    assert third is not None and third[1] == "admision_vencida", f"PR10 | {third}"


@pytest.mark.parametrize(("beat", "first"), [(0.0, 0.5), (20.0, 20.0), (float("inf"), 60.5)])
def test_the_first_evaluation_waits_for_the_watchdog(beat: float, first: float) -> None:
    ends = hacer([Pedida("c1", 1.0)], 80.0, latido=beat)
    began = next((a for a, _, _ in ends.de("evaluar")), float("inf"))
    assert first <= began <= first + 1, f"PR2 | the first evaluation at {began}"
    (closed,) = ends.pedidas
    assert closed.fin is not None and began < closed.fin[0] < began + 1, f"PR2 | {closed}"
    assert len(ends.de("puente")) == 5, "PR10 | the bridge waits for the watchdog"


def test_with_something_booked_in_each_round_there_is_a_whole_evaluation_in_each_lap() -> None:
    """The broker leaves the account whole half a second of each one."""
    ends = hacer([], 150.0, medias_en=lambda t: t % 1 < 0.5, dura=lambda que: 0.05)
    whole = [a for a, _, half in ends.de("evaluar") if not half]
    laps = {int(a // LAP) for a in whole}
    assert laps == set(range(10)), f"PR4 | the laps with one: {laps}"


def test_with_the_account_always_half_settled_it_looks_at_it_once_per_lap() -> None:
    ends = hacer([Pedida("e1", 15.1, 15.2, 20.0)], medias_en=lambda t: True)
    assert [round(a % LAP) for a, _, _ in ends.de("evaluar")] == [4, 3, 3, 3], "PR4 | the 3 s"
    assert ends.pedidas[0].fin is not None and ends.pedidas[0].fin[1] == "admision_vencida"
    assert len(ends.de("latir")) == 4, "PR11 | it beats: it does what it can"


def test_after_one_half_settled_there_is_another_as_soon_as_the_account_is_whole() -> None:
    ends = hacer([], medias_en=lambda t: t % LAP < 8)
    made = [(int(a // LAP), round(a % LAP), half) for a, _, half in ends.de("evaluar") if a >= LAP]
    assert made == [(n, at, at == 3) for n in (1, 2, 3) for at in (3, 8)], f"PR4 | {made}"


def test_the_entries_that_wait_leave_time_for_the_rest() -> None:
    """There is always one of them to try again: between two, one thing of the lap."""
    many = [Pedida(f"e{n}", 15.1, 99.0, 90.0) for n in range(40)]
    ends = hacer(many)
    for que in ("barrer", "evaluar", "latir"):
        late = [a % LAP for a, _, _ in ends.de(que) if a > 15]
        assert len(late) >= 3 and max(late) < 2, f"PR10 | {que} waits for the entries: {late}"


@pytest.mark.parametrize("attempt", [0.1, 0.4])
@pytest.mark.parametrize("broken", [0.0, 99.0])
@pytest.mark.parametrize("half", [0.0, 5.0, 8.0])
def test_the_exits_that_wait_leave_time_for_the_rest(
    attempt: float, broken: float, half: float
) -> None:
    """F5E6A-02: closes that nothing decides, because their photo is not valid or because each
    attempt fails, with the account whole from some second of each lap on. The lap goes on, the
    second evaluation comes, and each of them, and the entries, have their turn."""
    many = [Pedida(f"c{n}", 2.0, 999.0, rota=broken) for n in range(8)]
    many += [Pedida("e1", 15.1, 16.0, 20.0), Pedida("e2", 30.1, 99.0, 35.0)]
    dura = {"decidir": attempt}
    ends = hacer(many, 90.0, dura=lambda q: dura.get(q, 0.001), medias_en=lambda t: t % LAP < half)
    for que in ("barrer", "evaluar", "latir"):
        laps = {int(a // LAP) for a, _, _ in ends.de(que)}
        assert laps == set(range(6)), f"PR10 | {que} waits for the exits: {laps}"
    whole = [a % LAP for a, _, seen in ends.de("evaluar") if not seen]
    assert len(whole) == 6 and max(whole) < half + 3, f"PR4 | with the account whole: {whole}"
    assert len(ends.de("puente")) == 5, "PR10 | the bridge waits for the exits"
    tries = Counter(d.clave for _, _, d in ends.de("decidir"))
    exits = [tries[f"c{n}"] for n in range(8)]
    assert min(exits) >= 5 and max(exits) - min(exits) <= 1, f"PR10 | not by turns: {exits}"
    said = [p.fin and (p.fin[1], p.fin[0] < 38) for p in many[8:]]
    ends_as = "decidida" if half < 5 else "admision_vencida"  # its deadline: 5 s after 15
    assert said == [(ends_as, True), ("sin_cobertura", True)], f"PR10 | the entries: {said}"


def test_an_evaluation_that_fails_leaves_no_beat() -> None:
    ends = hacer([], falla=lambda que, t: que == "evaluar" and 14 < t < 31)
    assert [int(a // LAP) for a, _, _ in ends.de("latir")] == [0, 2, 3], "PR11 | the beats"
    assert ends.alertas == ["cuenta:RuntimeError: evaluar fails at #.#"], f"PR10 | {ends.alertas}"


@pytest.mark.parametrize("jump", [-7200.0, -20.0, 20.0, 7200.0])
def test_a_correction_of_the_clock_goes_on_with_the_grid(jump: float) -> None:
    """Whatever it is, the next evaluation is the next one of the clock, and no wait changes."""
    mundo = Mundo(RelojFalso(0.5))
    dura = mundo.dura

    def corrected(que: str) -> float:
        if mundo.reloj.t > 20:
            mundo.reloj.pared = jump
        return dura(que)

    mundo.dura = corrected
    correr(mundo, 70.0)
    after = [(a + jump, e) for a, _, e in mundo.de("puente") if a > 21]
    assert len(after) in (3, 4), f"PR10 | {after}"
    assert all(e - 0.3 <= a <= e + 5 for a, e in after), f"PR10 | {after}"
