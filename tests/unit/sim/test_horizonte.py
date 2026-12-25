"""Where the branches of a line end (02 §7.2.12): the range of a component left open and of the
ones after it, and the marks that a component leaves behind (S36); and the other lines of a
precautionary exit (S43). Found by the comparison with every order."""

from __future__ import annotations

import random
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from kbot.sim import motor
from kbot.sim.alternativas import peor_rama
from kbot.sim.clasificador import Criterio
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.marca import CanalSucesos, Hueco
from kbot.sim.motor import (
    Mercado,
    NivelStop,
    Plan,
    Simulacion,
    TasaFunding,
    ValorMark,
    simular,
)
from kbot.sim.ramas import Resolucion
from kbot.sim.resultado import rango
from tests.unit.sim.reglas import admite, sola
from tests.unit.sim.test_alternativas import judge
from tests.unit.sim.test_motor import (
    TIEMPOS,
    Q,
    S,
    at,
    market,
    op,
    plan,
    position,
    received,
    vela,
)
from tests.unit.sim.test_ramas_vivas import OPS, PARTIAL
from tests.unit.sim.test_resultado import series

simular = admite("S36")(simular)


def line(m: Mercado, until: float, pl: Plan | None = None) -> Simulacion:
    """The line of the worst branches, two contracts long at 100."""
    given = pl or plan()

    def replay(choice: tuple[tuple[str, int], ...]) -> Simulacion:
        return simular(position(), given, m, TIEMPOS, Q, at(until), 24, choice)

    return peor_rama(replay)


# the range of several components -----------------------------------------------------------


def test_the_range_of_an_open_component_holds_the_later_ones() -> None:
    """The target at 110 closes both contracts (+20), or the stop sells one at 95 and the other
    waits: it pays 1 at T_k and is sold at 94, in either order. No branch ends at 21."""
    books = [received("C1", 0), PARTIAL, received("LATER", 119.5, bid="94"), received("NEW", 130)]
    marks, rate = [ValorMark(at(120), D(100), at(122))], [TasaFunding(at(120), D("0.01"), at(122))]
    sim = line(market(OPS, books, marks=marks, funding=rate), 200)
    assert len(sim.resoluciones) == 2, f"S20 | two components: {sim.resoluciones}"
    first, second = sim.resoluciones
    assert not sim.sin_cota and (second.mejor, second.peor) == (D(-11), D(-12)), (
        f"S36 | the funding and the last contract: {second.mejor}, {second.peor}"
    )
    assert (first.mejor, first.peor) == (D(20), D(-12)), "S36 | its range holds the later one"
    assert rango(sim) == (D(20), D(-12)), f"S36 | nothing is counted twice: {rango(sim)}"


class Arbol:
    """A line with its components, made at random, and the ends of each one of its branches."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.run = motor._Run(self.posicion(), [], [])  # type: ignore[arg-type]
        nodes = []
        for k in range(rng.randint(1, 4)):
            if rng.random() < 0.4:
                gap = D(rng.randint(0, 9))
                self.run.resoluciones.append(Resolucion(None, True, gap, D(0), None))
                nodes.append((gap, None))
                continue
            n = rng.randint(2, 4)
            choice = rng.randrange(n)
            leaves = [(j, self.hoja()) for j in range(n) if j != choice]
            self.run.abiertas.append((k, choice, leaves))
            self.run.resoluciones.append(Resolucion(None, False, None, None, None, eleccion=choice))
            nodes.append((None, leaves))
        self.nodes = nodes

    def posicion(self) -> SimpleNamespace:
        same = self.rng.random() < 0.95
        return SimpleNamespace(res=D(self.rng.randint(-20, 20)), estado=0 if same else 1)

    def hoja(self) -> tuple[SimpleNamespace, D] | None:
        return None if self.rng.random() < 0.05 else (self.posicion(), D(self.rng.randint(0, 5)))

    def ends(self, k: int) -> list[tuple[D, int] | None]:
        """Every end of the branches of the component ``k``, with what comes after it: each one
        with its residual state, or None without a bound."""
        if k == len(self.nodes):
            return [(self.run.posicion.res, self.run.posicion.estado)]  # type: ignore[attr-defined]
        gap, leaves = self.nodes[k]
        rest = self.ends(k + 1)
        if leaves is None:
            return [e and (e[0] + more, e[1]) for e in rest for more in (D(0), gap)]
        for _, leaf in leaves:
            rest += (
                [None]
                if leaf is None
                else [(leaf[0].res + g, leaf[0].estado) for g in (D(0), leaf[1])]
            )
        return rest


def test_the_bounds_of_a_line_are_the_ends_of_all_its_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(motor, "estado_residual", lambda p, _: p.estado)
    ctx = SimpleNamespace(rama=False, mercado=market(), hasta=at(300))
    bounded = 0
    for seed in range(3000):
        tree = Arbol(random.Random(seed))
        run = tree.run
        try:
            motor._horizonte(run, ctx)  # type: ignore[arg-type]
        except (TypeError, ValueError) as error:
            raise AssertionError(f"S36 | {seed}: a branch without its end: {error}") from error
        for k, (gap, _) in enumerate(tree.nodes):
            if gap is not None:
                continue
            ends = tree.ends(k)
            wanted = None not in ends and len({e[1] for e in ends if e}) == 1
            found = run.resoluciones[k]
            assert found.acotada == wanted, f"S36 | {seed}: {k} bounded, {wanted}"
            if wanted:
                values = [e[0] for e in ends if e]
                assert (found.mejor, found.peor) == (max(values), min(values)), f"S36 | {seed}: {k}"
        assert run.sin_cota == any(not r.acotada for r in run.resoluciones), f"S36 | {seed}"
        if not run.sin_cota:
            bounded += 1
            values = [e[0] for e in tree.ends(0) if e]
            assert run.mejor == max(values), f"S36 | {seed}: the best end"
            opened = any(gap is None for gap, _ in tree.nodes)
            assert not opened or run.peor == min(values), f"S36 | {seed}: the worst end"
    assert bounded > 500, f"S36 | too few with a bound: {bounded}"


# the other line of a precautionary exit -----------------------------------------------------


def gapped(ops, books) -> Mercado:
    """The last is lost from 3 to 30 s: the candle of minute 0, that comes at 62, speaks for it.
    It crosses the stop, maybe before the entry."""
    lost = Hueco(at(3), at(8), at(30), ((at(0), at(62)),))
    canal = CanalSucesos("last", tuple(at(s) for s in (*range(4), *range(30, 400))), (lost,))
    return replace(market(ops, books), velas=(vela(0, "101", "94", 62),), canales=(canal,))


SHORT = (("C1", 0, "101"), ("C2", 50, "105.5"), ("C3", 201, "101"), ("C4", 260, "101"))
BOOKS = [
    received("C1", 0),
    received("C2", 50, bid="94.5"),
    received("C3", 131, bid="93"),
    received("C4", 260),
]


def test_without_the_precautionary_exit_the_stop_goes_on_supervised() -> None:
    """The exit at 94.5 (-11), or the candle crossed before the entry and the stop triggers with
    the crossing of 130, at 93 (-14). The worst is booked, once both have a bound."""
    m = gapped([op(1, 130, "94")], BOOKS)
    early = line(m, 100)
    assert early.sin_cota and early.posicion.res == D(-11), "S43 | booked without a bound"
    late = line(m, 300)
    assert not late.sin_cota and late.posicion.res == D(-14), (
        f"S43 | the other line has its own exit: {late.sin_cota}, {late.posicion.res}"
    )
    assert late.precautoria == (D(-11), D(-14)) and rango(late) == (D(-11), D(-14)), (
        f"S43 | and its range is that of both: {late.precautoria}, {rango(late)}"
    )
    assert late.disparo is not None and late.disparo.instante == at(132), "S43 | its trigger"
    judged, _ = judge(late, plan(), m, series())
    assert judged.criterios.f2v is Criterio.PARCIAL and judged.rango == (D(-11), D(-14)), (
        f"S43 | the minute of the entry has two lines: {judged.criterios.f2v}, {judged.rango}"
    )


def test_the_exit_stays_booked_if_the_other_line_ends_better() -> None:
    m = gapped([op(1, 130, "111")], BOOKS)
    sim = line(m, 300)
    assert not sim.sin_cota and sim.posicion.res == D(-11) and rango(sim) == (D(20), D(-11)), (
        f"S43 | the exit, or the target later: {sim.sin_cota}, {rango(sim)}"
    )
    judged, _ = judge(sim, plan(), m, series())
    assert judged.criterios.f2v is Criterio.PARCIAL, "S43 | and its minute is an alternative"


def test_each_doubtful_candle_has_its_line_and_the_last_has_none() -> None:
    """The candle of the entry crosses the stop (out at 99), the one of a level consumed at 70
    crosses it too (out at 97.8), and the one of minute 3 crosses it for sure (out at 96)."""
    books = [received("C1", 0), received("C2", 100, bid="97.8"), received("C3", 241, bid="96")]
    lows = ((0, "94", 61), (1, "97.5", 122), (2, "99", 182), (3, "97", 242))
    velas = tuple(vela(k, "101", low, came) for k, low, came in lows)
    m = replace(market(books=[*books, received("C4", 260)]), velas=velas, solo_velas=True)
    pl = replace(plan(), stops=(NivelStop(at(70), D("98")),), frescura=60 * S)
    early = line(m, 200, pl)
    assert early.sin_cota and early.posicion.res == D(-2), "S43 | the first exit stays booked"
    sim = line(m, 290, pl)
    assert not sim.sin_cota and sim.posicion.res == D(-8), (
        f"S43 | the last line is the worst: {sim.sin_cota}, {sim.posicion.res}"
    )
    assert sim.precautoria == (D(-2), D(-8)) == rango(sim), f"S43 | {sim.precautoria}"


def test_the_other_line_does_not_forget_its_components() -> None:
    """Without the exit, the target and the stop are crossed in the same second at 200, with a
    book that takes one contract: that line has branches open until the last one is sold."""
    part = LibroRecibido(
        Libro("PART", (Nivel(D(94), D(1)),), (Nivel(D(100), D(50)),)), at(190), True
    )
    ops = [op(1, 199, "94"), op(2, 200, "111")]
    m = gapped(ops, [*BOOKS[:2], part, received("C5", 250, bid="92"), received("C6", 280)])
    waits = line(m, 240)
    assert waits.sin_cota and waits.posicion.res == D(-11), (
        f"S43 | a branch of the other line is still open: {waits.sin_cota}"
    )
    ended = line(m, 295)
    assert not ended.sin_cota and rango(ended) == (D(20), D(-14)), (
        f"S43 | one at 94 and one at 92, or the target: {ended.sin_cota}, {rango(ended)}"
    )


def test_a_branch_that_takes_the_exit_alone_has_its_other_line_too() -> None:
    """A short of two at 100: the mark of 58 liquidates it only after the funding of 60 is paid,
    and they compete. The followed branch is closed before the candle comes; in the other one the
    exit sells at 105.5 (-15), or the candle crossed before the entry and it sells at 101 (-6)."""
    books = [received(name, s, bid="100", ask=ask) for name, s, ask in SHORT]
    m = replace(
        gapped([op(1, 200, "106")], books),
        velas=(vela(0, "106", "99", 62),),
        marks=(ValorMark(at(58), D(199), at(59)), ValorMark(at(60), D(100), at(61))),
        funding=(TasaFunding(at(60), D("-0.02"), at(61)),),
    )
    pl = replace(plan(stop="105", target="90"), reservada=D(200))

    def ends(until: float) -> Simulacion:
        return peor_rama(
            lambda c: simular(position("200", -1), pl, m, TIEMPOS, Q, at(until), 24, c)
        )

    assert ends(150).sin_cota, "S43 | without that exit, the branch is still open"
    late = ends(300)
    assert not late.sin_cota and rango(late) == (D(-6), D(-200)), (
        f"S43 | the three ends: {late.sin_cota}, {rango(late)}"
    )


# what a component leaves behind --------------------------------------------------------------


def test_a_mark_left_behind_is_not_judged_after_what_it_came_before() -> None:
    """A short of two at 100, with δ = 29 s. The mark of 199, at 40, liquidates only after the
    funding of 180 is paid, which is known to come later. The component that joins both ends
    (stop at 31, target at 148, T_k at 180) leaves it behind."""

    def ask(name: str, seconds: float, price: str, size: int = 50) -> LibroRecibido:
        bids, asks = (Nivel(D(100), D(50)),), (Nivel(D(price), D(size)),)
        return LibroRecibido(Libro(name, bids, asks), at(seconds), True)

    books = [ask("C1", 0, "101"), ask("PART", 11, "105", 1), ask("LATE", 300, "104")]
    m = market(
        [op(1, 29, "105"), op(2, 148, "89")],
        [*books, ask("NEW", 360, "104")],
        proofs=[at(s) for s in range(421)],
        marks=[ValorMark(at(40), D(199), at(42)), ValorMark(at(180), D(150), at(182))],
        funding=[TasaFunding(at(180), D("-0.01"), at(182))],
    )
    tiempos = replace(TIEMPOS, delta=29 * S)
    pl = plan(stop="105", target="90")
    waits = simular(position(direction=-1), pl, m, tiempos, Q, at(290), 24)
    r = sola("S20", waits.resoluciones)
    assert not r.acotada, "S36 | one contract is still open in some branches"
    ended = simular(position(direction=-1), pl, m, tiempos, Q, at(420), 24)
    r = sola("S20", ended.resoluciones)
    assert r.acotada and r.peor == D("-10.5"), (
        f"S36 | one at 105, one at 104 and its funding, and no liquidation: {r.acotada}, {r.peor}"
    )
