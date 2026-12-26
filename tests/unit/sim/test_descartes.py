"""The minutes without a mark that the index discards for the liquidation (02 §7.6.5, rule S49): no
mark within 25 % of the index would have liquidated what was open, whatever was paid or closed
before; and what a result rests on (§7.6.1)."""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from kbot.sim.alternativas import mundos
from kbot.sim.clasificador import Criterio
from kbot.sim.motor import Simulacion, TasaFunding, ValorMark, simular
from kbot.sim.posicion import Posicion, liquida
from kbot.sim.resultado import Dependencia, Series, _tramos, descartes, evaluar
from kbot.sim.ventanas import Minuto, MinutoLast, MinutoMark, SinClasificar, VelaIndex
from tests.unit.sim.azar import MIN, Q, S, casos, con_cierres, mundo
from tests.unit.sim.test_alternativas import discrepant
from tests.unit.sim.test_motor import T0, TIEMPOS, at, market, op, plan, position, received, run
from tests.unit.sim.test_resultado import VALID, minute, series

HASTA = T0 + 330 * S


def sin_mark(bajo: D, alto: D) -> MinutoMark:
    return MinutoMark(False, None, True, VelaIndex(bajo, alto, T0 + 400 * S))


def abiertas(sim: Simulacion, m: datetime) -> list[Posicion]:
    """What was open at some instant of a minute, in the line and in each of its branches."""
    out = []
    first = sim.asentados[0]
    for vida in sim.vidas:
        steps = [(a.t_eco, a.posicion) for a in (first, *vida.asentados) if a.posicion is not None]
        ends = [t for t, _ in steps[1:]] + [HASTA]
        out += [p for (t, p), end in zip(steps, ends, strict=True) if t < m + MIN and end >= m]
    return out


@pytest.mark.parametrize("block", range(8))
def test_no_mark_of_a_discarded_minute_liquidates(block: int) -> None:
    """Random lives: partial closings, fundings of any sign and size, roundings, branches. Each
    minute has a candle of the index near the one that could liquidate, or far from it. If it is
    discarded, neither end of its interval, nor any mark inside, liquidates what was open."""
    said: Counter[Minuto] = Counter()
    after = {"funding": 0, "partial": 0, "branch": 0}
    for seed in range(casos(200)):
        rng = random.Random(f"{block}-{seed}")
        p, pl, m, tiempos = con_cierres(rng, mundo(rng, False))
        big = tuple(replace(f, tasa=f.tasa * rng.choice((1, 1, 30, 90))) for f in m.funding)
        m = replace(m, funding=big)
        sim = simular(p, pl, m, tiempos, Q, HASTA, 24)
        if not sim.asentados or any(a.posicion is None for v in sim.vidas for a in v.asentados):
            continue
        candles = {}
        for k in range(6):
            # the short is liquidated near 200, or less if it has paid, and the long near 0
            edge = D(rng.choice(("0.05", "199.76", "170", "30")))
            wide = edge / (D("1.25") if p.direccion == -1 else D("0.75"))
            near = max(D("0.001"), wide + D(rng.choice((-50, -3, -1, 0, 1, 3, 50))) / 100)
            candles[minute(k)] = sin_mark(*sorted((near, D(100))))
        found = descartes([(sim, m)], pl, tiempos, HASTA, Series({}, candles))
        for k, state in found.items():
            said[state] += 1
            assert state in (Minuto.CUMPLE, Minuto.FALLA), f"S49 | {seed}, {k}: {state}"
            index = candles[k].index
            assert index is not None and pl.r_mod is not None
            low, high = index.bajo * 3 / 4, index.alto * 5 / 4
            marks = [low, high, *(low + (high - low) * n / 7 for n in range(1, 7))]
            opened = abiertas(sim, k)
            bad = [x for x in marks for o in opened if liquida(o, x, pl.r_mod)]
            assert state is Minuto.FALLA or not bad, f"S49 | {seed}, {k:%H:%M}: {bad} liquidate"
            after["branch"] += len(sim.vidas) > 1
            after["funding"] += any(a.suceso.startswith("funding") for a in sim.asentados)
            sizes = {o.book.futures[o.id].contracts for o in opened if not o.cerrada}
            after["partial"] += len(sizes) > 1
        for k in candles.keys() - found.keys():
            still = [o for o in abiertas(sim, k) if not o.cerrada]
            assert not still, f"S49 | {seed}, {k:%H:%M}: open, and nobody looks at it"
    assert min(said[Minuto.CUMPLE], said[Minuto.FALLA], *after.values()) > 3, f"{said}, {after}"


def quieta(marks: dict[datetime, MinutoMark], last: dict[datetime, MinutoLast] | None = None):
    """A long of two contracts, quiet until its stop of minute 4, judged at the end."""
    m = market([op(1, 250, "95")], [received("C1", 0), received("C2", 251, bid="94.5")])
    sim = run(position(), plan(), m)
    return evaluar(sim, plan(), TIEMPOS, True, at(300), series(last, marks), VALID, m)


def test_a_minute_that_the_index_discards_fulfils_and_the_result_says_on_what_it_rests() -> None:
    """02 §7.6.1: the credited minute and the candle of the index, with its interval, go with it."""
    far, came = sin_mark(D("99.1"), D("101.3")), T0 + 90 * S
    credited = MinutoLast(None, None, acreditado=came)
    ev = quieta({minute(2): far}, {minute(1): credited})
    assert ev.criterios.f2v is Criterio.CUMPLE, f"S49 | {ev.criterios}"
    want = (
        Dependencia("lista_sin_saltos", minute(1), came),
        Dependencia(
            "index_25",
            minute(2),
            T0 + 400 * S,
            (D("99.1"), D("101.3")),
            (D("74.325"), D("126.625")),
        ),
    )
    assert ev.dependencias == want, f"S49 | it rests on {ev.dependencias}"
    assert quieta({}).dependencias == (), "S49 | a whole one supposes nothing"


@pytest.mark.parametrize(
    ("mark", "expected"),
    [
        (MinutoMark(False, None, True), Criterio.FALLA),  # it has no candle of the index
        (MinutoMark(True, "S2", True), Criterio.FALLA),
        (replace(sin_mark(D("99"), D("101")), cerrada_propia=True, flujo="S2"), Criterio.CUMPLE),
    ],
)
def test_what_the_index_does_not_discard_fails(mark: MinutoMark, expected: Criterio) -> None:
    ev = quieta({minute(3): mark})
    assert ev.criterios.f2v is expected, f"S49 | {mark}: {ev.criterios}"
    assert bool(ev.dependencias) is (expected is Criterio.CUMPLE), f"S49 | {ev.dependencias}"


@pytest.mark.parametrize(
    ("alto", "expected"), [("159.80", Criterio.CUMPLE), ("159.81", Criterio.FALLA)]
)
def test_the_end_of_the_interval_is_the_one_that_decides(alto: str, expected: Criterio) -> None:
    """A short at 100 with a margin of 100 is liquidated from 199.76 up: 25 % over 159.81 reaches
    it. Its other end, and that of a long, say nothing."""
    books = [received("C1", 0, bid="100", ask="101"), received("C2", 251, bid="104", ask="105")]
    m, pl = market([op(1, 250, "105")], books), plan(stop="105", target=None)
    sim = run(position(direction=-1), pl, m)
    marks = {minute(2): sin_mark(D("0.05"), D(alto))}
    ev = evaluar(sim, pl, TIEMPOS, True, at(300), series(None, marks), VALID, m)
    assert ev.criterios.f2v is expected, f"S49 | {alto}: {ev.criterios}"
    used = [d.minuto for d in ev.dependencias]
    want = [minute(2)] if expected is Criterio.CUMPLE else []
    assert used == want, f"S49 | {alto}: it rests on {used}"


def corto(tasa: str, stop_at: float) -> tuple[Simulacion, Any, Any]:
    """A short at 100 with a T_k in minute 2, and its stop."""
    books = [received("C1", 0, bid="100", ask="101")]
    books.append(received("C2", stop_at + 1, bid="104", ask="105"))
    marks, funding = [ValorMark(at(120), D("100"), at(122))], [TasaFunding(at(120), D(tasa))]
    m = market([op(1, stop_at, "105")], books, marks=marks, funding=funding)
    pl = plan(stop="105", target=None)
    return run(position(direction=-1), pl, m), pl, m


@pytest.mark.parametrize(("tasa", "expected"), [("-0.05", Minuto.FALLA), ("-0.001", Minuto.CUMPLE)])
def test_a_payment_that_may_come_before_the_closing_counts(tasa: str, expected: Minuto) -> None:
    """The closing competes with the T_k. If it comes later, for a moment the short had what the
    payment left: with 5 %, it is liquidated from 194.77 up, and the interval gets to 197. That
    position is inside the component: it is neither the one of before it nor that of after it."""
    sim, pl, m = corto(tasa, 118.5)
    assert len(sim.resoluciones) == 1, f"S49 | they do not compete: {sim.resoluciones}"
    marks = {minute(1): sin_mark(D("99"), D("157.6"))}
    found = descartes([(sim, m)], pl, TIEMPOS, at(300), Series({}, marks))
    assert found == {minute(1): expected}, f"S49 | {tasa}: {found}"


@pytest.mark.parametrize(("k", "expected"), [(3, Minuto.FALLA), (4, Minuto.CUMPLE)])
def test_what_is_received_counts_only_after_all_that_competes(k: int, expected: Minuto) -> None:
    """With the 5 % received at the T_k of minute 2 the short is liquidated from 204.75 up, and
    before it from 199.76. A mark at the start of minute 3 competes with it still."""
    sim, pl, m = corto("0.05", 270)
    marks = {minute(k): sin_mark(D("99"), D("161.6"))}
    found = descartes([(sim, m)], pl, TIEMPOS, at(300), Series({}, marks))
    assert found == {minute(k): expected}, f"S49 | minute {k}: {found}"


@pytest.mark.parametrize("tasa", ["-0.05", "0.05"])
@pytest.mark.parametrize(
    ("direction", "stop", "bajo", "alto"), [(1, "95", "5", "101"), (-1, "105", "99", "157.6")]
)
def test_a_funding_of_before_the_entry_is_not_owed(
    direction: Any, stop: str, bajo: str, alto: str, tasa: str
) -> None:
    """The feed starts before the first execution, at 1.2 s, and the engine books no T_k up to it,
    itself included (F5E2D-02): it changes neither what is discarded nor what that rests on. One
    of a microsecond later is owed, and what is paid at it brings the liquidation nearer."""
    bid, ask = ("94", "95") if direction == 1 else ("104", "105")
    books = [received("C1", 0, bid="100", ask="101"), received("C2", 251, bid=bid, ask=ask)]
    m, pl = market([op(1, 250, stop)], books), plan(stop=stop, target=None)
    states = series(None, {minute(2): sin_mark(D(bajo), D(alto))})
    said = {}
    first = at(1.2)
    for t_k in (None, at(0), first, first + timedelta(microseconds=1)):
        paid = [] if t_k is None else [TasaFunding(t_k, D(tasa))]
        mark = [] if t_k is None else [ValorMark(t_k, D(100), t_k)]
        one = replace(m, marks=tuple(mark), funding=tuple(paid))
        sim = run(position(direction=direction), pl, one)
        assert sim.asentados[0].t_eco == first, f"S49 | it entered at {sim.asentados[0].t_eco}"
        found = descartes([(sim, one)], pl, TIEMPOS, at(300), states)
        rests = evaluar(sim, pl, TIEMPOS, True, at(300), states, VALID, one).dependencias
        said[t_k] = found[minute(2)], rests
    assert said[None][0] is Minuto.CUMPLE and said[None][1], f"S49 | without it: {said[None]}"
    for t_k in (at(0), first):
        assert said[t_k] == said[None], f"S49 | with one of {t_k}: {said[t_k]}, not {said[None]}"
    paga = (direction == 1) == (D(tasa) > 0)
    owed = said[first + timedelta(microseconds=1)][0]
    assert owed is (Minuto.FALLA if paga else Minuto.CUMPLE), f"S49 | the one owed: {owed}"


def test_around_an_event_there_are_the_position_of_before_and_that_of_after() -> None:
    sim, _, _ = corto("0.05", 270)
    (first, second, _) = _tramos(sim, sim.vidas[0], TIEMPOS.delta, at(300))
    us = timedelta(microseconds=1)
    assert first[:2] == (at(1.2), at(181) - us), f"S49 | the one of before: {first[:2]}"
    assert second[0] == at(59), f"S49 | the one of after, from {second[0]}"


@pytest.mark.parametrize(("k", "expected"), [(2, Criterio.FALLA), (3, Criterio.CUMPLE)])
def test_the_index_does_not_answer_for_the_mark_of_a_t_k(k: int, expected: Criterio) -> None:
    """The minute of a T_k needs its own candle: what the index discards is only a liquidation."""
    sim, pl, m = corto("0.0001", 250)
    marks = {minute(k): sin_mark(D("99"), D("101"))}
    ev = evaluar(sim, pl, TIEMPOS, True, at(300), series(None, marks), VALID, m)
    assert ev.criterios.f2v is expected, f"S49 | minute {k}: {ev.criterios}"


def test_it_waits_for_a_candle_of_the_index_that_may_come() -> None:
    try:
        quieta({minute(3): MinutoMark(False, None, True, index_espera=True)})
    except SinClasificar:
        return
    raise AssertionError("S49 | judged before the candle of the index")


def test_what_is_closed_does_not_need_the_mark() -> None:
    """After the stop of minute 0 nothing can be liquidated, and nothing is supposed."""
    m = market([op(1, 20, "95")], [received("C1", 0), received("C2", 21, bid="94.5")])
    sim = run(position(), plan(), m)
    bad = {minute(k): sin_mark(D("0.05"), D("100")) for k in (2, 3)}
    ev = evaluar(sim, plan(), TIEMPOS, True, at(300), series(None, bad), VALID, m)
    assert ev.criterios.f2v is Criterio.CUMPLE and not ev.dependencias, f"S49 | {ev}"


def test_a_credit_of_after_the_closing_is_not_named() -> None:
    """A result rests on what its windows look at, and on nothing else."""
    m = market([op(1, 20, "95")], [received("C1", 0), received("C2", 21, bid="94.5")])
    sim = run(position(), plan(), m)
    last = {minute(3): MinutoLast(None, None, acreditado=at(250))}
    ev = evaluar(sim, plan(), TIEMPOS, True, at(300), series(last, None), VALID, m)
    assert ev.dependencias == (), f"S48 | it rests on {ev.dependencias}"


def test_the_index_has_to_discard_in_every_world() -> None:
    """In the worst world the stop was crossed in minute 1. In the other the short is still open in
    minute 3, where the mark is missing: the index answers for it, and is named."""
    asks = ((0, "101"), (62, "110"), (130, "101"), (251, "105.5"), (270, "101"))
    books = [received(f"C{s}", s, bid="100", ask=ask) for s, ask in asks]
    m, pl = market([op(1, 250, "105")], books), plan(stop="105", target=None)
    last = {minute(1): discrepant(("100", "100"), ("100", "106"))}
    for alto, expected in (("101", Criterio.PARCIAL), ("170", Criterio.FALLA)):
        states = series(last, {minute(3): sin_mark(D("99"), D(alto))})
        found = mundos(position(direction=-1), pl, m, TIEMPOS, Q, at(300), 24, states)
        peor = found.peor
        assert found.acotados and len(found.mundos) > 1, f"S49 | {found.falta}"
        assert peor.linea.posicion.res == D("-20"), f"S49 | {peor.linea.posicion.res}"
        valid = {b.libro.book_id: "valida" for b in books}
        given = peor.linea, pl, TIEMPOS, True, at(300), states, valid, peor.mercado
        ev = evaluar(*given, mundos=found)
        assert ev.criterios.f2v is expected, f"S49 | {alto}: {ev.criterios}"
        assert bool(ev.dependencias) is (expected is Criterio.PARCIAL), f"S49 | {ev.dependencias}"
