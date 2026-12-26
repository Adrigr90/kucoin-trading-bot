"""The T_k without their mark (02 §7.6.5, rule S50): settled with the worst end that the index
leaves. Where there is a range or a bound, the result with any mark of the intervals is in it;
where the two ends do not do the same, there is none."""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import replace
from datetime import datetime
from decimal import Decimal as D
from typing import Any

import pytest

from kbot.core.decimal import accounting
from kbot.sim.alternativas import Mundos, mundos
from kbot.sim.clasificador import Criterio
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import (
    Mercado,
    Simulacion,
    SinMark,
    TasaFunding,
    ValorMark,
    _cobros,
    _Fijos,
)
from kbot.sim.posicion import FundingTk
from kbot.sim.resultado import Series, descartes, evaluar
from kbot.sim.trabajo import SinTrabajo
from kbot.sim.ventanas import Minuto, MinutoMark, VelaIndex
from kbot.sim.vivo import Caso, Vivo, avanzar, iniciar, retomar
from tests.unit.sim.azar import TRABAJO, Q, S, casos, con_cierres, estados_de, mundo
from tests.unit.sim.test_alternativas import _tagged
from tests.unit.sim.test_contexto import CALLERS, _judged, caller
from tests.unit.sim.test_motor import T0, TIEMPOS, at, market, op, plan, position, received
from tests.unit.sim.test_resultado import VALID, minute, series

HASTA = T0 + 330 * S
SIZE = ("contracts", "price")


def velas(t_k: datetime, bajo: D, alto: D, when: datetime) -> SinMark:
    """The two candles of the index around a T_k; the second one is recorded ``when``."""
    first = VelaIndex(bajo, alto, t_k + 5 * S)
    return SinMark(t_k, (first, VelaIndex(bajo, alto, when)))


def liberado(m: Mercado, s: SinMark) -> datetime:
    """When the supposed mark is known: the channel went past T_k, and the candles came."""
    return max(s.registrada, min(x.t_lib for x in m.marks if x.tau > s.t_k))


def con_mark(m: Mercado, values: dict[datetime, D]) -> Mercado:
    """The market if the mark of each of those T_k had come, just when it was supposed."""
    given = [ValorMark(s.t_k, values[s.t_k], liberado(m, s)) for s in m.sin_mark]
    return replace(m, marks=tuple(sorted((*m.marks, *given), key=lambda x: x.tau)), sin_mark=())


def tranquila(pl: Any, m: Mercado, tiempos: Any) -> tuple[Any, Mercado, Any]:
    """The same life with what its orders do well after its T_k: nothing competes with them."""
    late = 130 * S
    ops = tuple(
        replace(o, tau=o.tau + late, disponible_en=o.disponible_en + late, t_lib=o.t_lib + late)
        for o in m.operaciones
    )
    out = tuple(replace(s, t_d=s.t_d + late) for s in pl.salidas)
    funding = tuple(f for f in m.funding if f.t_k <= T0 + 120 * S)
    tks = tuple(t for t in m.tks if t <= T0 + 120 * S)
    quiet = replace(m, operaciones=ops, funding=funding, tks=tks)
    return replace(pl, salidas=out), quiet, replace(tiempos, delta=S)


def vida(rng: random.Random) -> tuple[Any, Any, Mercado, Any]:
    """A random life with partial closings, targets, stops and other fundings, and one or more T_k
    without their mark; and marks near the price that liquidates after them."""
    p, pl, m, tiempos = con_cierres(rng, mundo(rng, False))
    if rng.random() < 0.5:
        pl, m, tiempos = tranquila(pl, m, tiempos)
    rates = tuple(replace(f, tasa=f.tasa * rng.choice((1, 1, 30, 90, 300))) for f in m.funding)
    d = p.direccion
    lost = [f for f in rates if rng.random() < 0.7] or list(rates[:1])
    gone = {f.t_k for f in lost}
    marks = {x.tau: x for x in m.marks if x.tau not in gone}
    paid = D(0)
    sin = []
    for f in sorted(rates, key=lambda f: f.t_k):
        paid += d * f.tasa * 100
        if f.t_k in gone:
            low = D(100) + D(rng.choice(("-0.7", "-0.02", "0", "0.3")))
            wide = D(rng.choice(("0", "0.013", "0.5")))
            sin.append(velas(f.t_k, low, low + wide, f.t_k + rng.choice((61, 63, 90, 125)) * S))
            after = f.t_k + rng.choice((1, 2, 40)) * S
            marks.setdefault(after, ValorMark(after, D(100), after + rng.choice((1, 4)) * S))
        # The short is liquidated near 200 less what it has paid, and the long near that itself.
        edge = (200 - paid) if d == -1 else paid
        at = f.t_k + rng.choice((3, 17, 50, 80, 110)) * S + S / 2
        if rng.random() < 0.6:
            value = max(D("0.01"), edge + D(rng.choice((-900, -300, -30, 0, 30, 300, 900))) / 100)
            marks[at] = ValorMark(at, value, at + rng.choice((1, 3)) * S)
    in_order = tuple(marks[t] for t in sorted(marks))
    return p, pl, replace(m, funding=rates, marks=in_order, sin_mark=tuple(sin)), tiempos


def con_tardios(rng: random.Random) -> tuple[Any, Any, Mercado, Any]:
    """A random life in which some of the marks that never came do come, later: near the ends of
    their intervals or far from them."""
    p, pl, m, tiempos = vida(rng)
    late = []
    for s in m.sin_mark:
        if rng.random() < 0.5:
            low, high = s.intervalo()
            value = rng.choice((low, high, low / 2, high * 2, (low + high) / 2))
            came = liberado(m, s) + rng.choice((1, 20, 90, 170)) * S
            late.append(ValorMark(s.t_k, value, came))
    marks = tuple(sorted((*m.marks, *late), key=lambda x: x.tau))
    return p, pl, replace(m, marks=marks), tiempos


def hace(linea: Simulacion) -> tuple[Any, ...]:
    """What a line does to the position, in order: the closings, with their size and their price,
    and the liquidation. Not the amount of a funding."""
    return tuple(
        (p.suceso.id, p.suceso.instante, e.name, *(getattr(e, x, None) for x in SIZE))
        for a in linea.asentados
        for p in a.partes
        if p.efecto and not isinstance(p.suceso, FundingTk)
        for e in p.eventos
    )


def unica(found: Mundos) -> bool:
    """One world, and one line whose order is known or does not matter."""
    line = found.mundos[0].linea
    return (
        len(found.mundos) == 1 and len(line.vidas) == 1 and all(r.igual for r in line.resoluciones)
    )


@pytest.mark.parametrize("block", range(6))
def test_any_mark_of_the_intervals_is_in_the_bound(block: int) -> None:
    said: Counter[str] = Counter()
    for seed in range(casos(50)):
        rng = random.Random(f"{block}-{seed}")
        p, pl, m, tiempos = vida(rng)
        if not m.sin_mark:
            continue
        doubts = estados_de(rng, pl, m, p.direccion)[0] if rng.random() < 0.3 else {}

        def juega(market: Mercado, given: Any = (p, pl, tiempos, doubts)) -> Mundos:
            p, pl, tiempos, doubts = given
            series = Series(doubts, {})
            return mundos(p, pl, market, tiempos, Q, HASTA, 24, series, TRABAJO)

        found = juega(m)
        line = found.peor.linea
        used = {s.instante for v in line.vidas for a in v.asentados for s in a.supuestos}
        if not used or line.suspenso is not None:
            continue
        paga = {s.t_k: p.direccion * _tasa(m, s.t_k) > 0 for s in m.sin_mark}
        with accounting():
            ends = {s.t_k: s.intervalo() for s in m.sin_mark}
        worst = juega(con_mark(m, {t: ends[t][1 if paga[t] else 0] for t in ends}))
        best = juega(con_mark(m, {t: ends[t][0 if paga[t] else 1] for t in ends}))
        inside = [
            juega(
                con_mark(
                    m, {t: a + (b - a) * rng.randrange(101) / 100 for t, (a, b) in ends.items()}
                )
            )
            for _ in range(2)
        ]
        where = f"S50 | {block}-{seed}"
        assert line.posicion.res == worst.peor.linea.posicion.res, f"{where}: not the worst end"
        liquidated = any(w.linea.liquidada for w in found.mundos)
        if not worst.acotados:
            assert not found.acotados, f"{where}: a bound that the general rules do not give"
            said["general"] += 1
            continue
        if found.acotados:
            for real in (worst, best, *inside):
                assert real.acotados, f"{where}: with a mark of the interval, {real.falta}"
                low, high = found.rango[1], found.rango[0]
                assert low <= real.rango[1], f"{where}: {real.rango} is worse than {low}"
                if found.mejor is not None:
                    assert real.rango[0] <= high, f"{where}: {real.rango} is better than {high}"
            if found.mejor is not None:
                assert unica(found) and not liquidated, f"{where}: a range with something else"
                assert found.rango == (best.rango[0], worst.rango[1]), f"{where}: {found.rango}"
                said["range"] += 1
            else:
                said["both" if liquidated else "other"] += 1
                assert not (unica(worst) and unica(best)) or liquidated, f"{where}: without a range"
                if liquidated:
                    assert hace(worst.peor.linea) == hace(best.peor.linea), f"{where}: apart"
            continue
        said["none"] += 1
        assert liquidated or best.peor.linea.liquidada, f"{where}: {found.falta}"
        if unica(worst) and unica(best):
            assert hace(worst.peor.linea) != hace(best.peor.linea), f"{where}: {found.falta}"
    assert min(said[k] for k in ("range", "other", "none", "general")) > 0, f"S50 | {block}: {said}"


def _tasa(m: Mercado, t_k: datetime) -> D:
    return next(f.tasa for f in m.funding if f.t_k == t_k)


# The traces of the design (02 §7.6.5) ---------------------------------------------------------


def corto(
    tasa: str = "-0.01",
    marks: tuple[tuple[float, str], ...] = (),
    rates: tuple[tuple[float, str], ...] = (),
    ops: tuple[Any, ...] = (),
    index: str = "100",
    sin: tuple[float, ...] = (60,),
    tasa_lib: float | None = None,
) -> Mercado:
    """A short of one contract at 100 with a T_k in minute 1 whose mark never came, and the marks
    of after it, each known a second later."""
    values = [(sin[0] + 1, "100"), *marks]
    funding = [TasaFunding(at(sin[0]), D(tasa), at(tasa_lib) if tasa_lib is not None else None)]
    funding += [TasaFunding(at(t), D(r)) for t, r in rates]
    books = [received("C1", 0, bid="100", ask="101"), received("C2", 251, bid="99", ask="106")]
    books.append(received("C3", 280, bid="100", ask="101"))
    m = market(
        ops,
        books,
        marks=[ValorMark(at(t), D(v), at(t + 1)) for t, v in sorted(values)],
        funding=sorted(funding, key=lambda f: f.t_k),
    )
    around = [velas(at(t), D(index), D(index), at(t + 65)) for t in sin]
    return replace(m, sin_mark=tuple(around))


CORTO = plan(contracts=1, stop="105", target=None)


def ver(m: Mercado, until: float = 300, pl: Any = CORTO, trabajo: int = TRABAJO) -> Mundos:
    series = Series({}, {})
    return mundos(position(direction=-1), pl, m, TIEMPOS, Q, at(until), 24, series, trabajo)


def test_the_two_ends_give_the_range_if_nobody_is_liquidated() -> None:
    """98.95 of margin with the 105 of the worst end: a mark of 198.71 does not liquidate it."""
    found = ver(corto(marks=((200, "198.71"),)))
    assert found.acotados and found.mejor is not None, f"S50 | {found.falta}"
    assert found.rango == (D("-0.95"), D("-1.05")), f"S50 | {found.rango}"


def test_a_mark_that_liquidates_only_one_of_the_ends_leaves_no_bound() -> None:
    """The trace of the reviewer (F5DAT-03): 198.75 liquidates with 105 and not with 95."""
    found = ver(corto(marks=((200, "198.75"),)))
    assert not found.acotados and found.mejor is None, f"S50 | {found.rango}"
    assert found.peor.linea.posicion.res == D("-100"), "S50 | what is booked is the model's record"


def test_the_end_that_began_as_the_worst_may_end_better() -> None:
    """And then a T_k at -100 % with its mark at 100: the one that held on ends at -100.95."""
    m = corto(marks=((150, "198.75"), (240, "100")), rates=((240, "-1"),))
    found = ver(m)
    other = ver(replace(m, mejor_index=True))
    assert found.peor.linea.posicion.res == D("-100"), f"S50 | {found.rango}"
    assert other.peor.linea.posicion.res == D("-100.95"), f"S50 | {other.rango}"
    assert not found.acotados, "S50 | nothing is said of what is booked"


def test_the_two_ends_have_to_do_the_same_even_if_both_close() -> None:
    """One is liquidated at 200 and the other goes out by its stop at 250."""
    found = ver(corto(marks=((200, "198.75"),), ops=(op(1, 250, "105"),)))
    assert found.peor.linea.posicion.cerrada, "S50 | still open"
    assert not found.acotados and found.mejor is None, f"S50 | {found.rango}"


def test_both_ends_liquidated_at_the_same_mark_have_a_bound_and_no_range() -> None:
    found = ver(corto(marks=((200, "199.9"),)))
    assert found.acotados and found.mejor is None, f"S50 | {found.falta}, {found.mejor}"
    assert found.peor.linea.posicion.res == D("-100"), f"S50 | {found.rango}"


def test_the_funding_is_known_with_the_last_of_its_inputs() -> None:
    """The channel went past T_k at 62, the candles came at 125, and the rate at 150 or at 70."""
    for rate, known in ((150, 150), (70, 125)):
        m = corto(tasa_lib=rate)
        early = ver(m, known - 0.001)
        assert early.peor.linea.suspenso is not None, f"S50 | {rate}: settled before {known}"
        line = ver(m, known).peor.linea
        (paid,) = [a for a in line.asentados if a.suceso.startswith("funding")]
        assert (paid.t_eco, paid.t_lib) == (at(60), at(known)), f"S50 | {rate}: {paid.t_lib}"
        assert paid.t_con == at(known) + TIEMPOS.c, f"S50 | {rate}: {paid.t_con}"


def test_the_interval_takes_in_the_two_candles_and_waits_for_both() -> None:
    first, second = VelaIndex(D(99), D(100), at(70)), VelaIndex(D(101), D(103), at(125))
    for around in ((first, second), (second, first)):
        s = SinMark(at(60), around)
        assert s.intervalo() == (D("94.05"), D("108.15")), f"S50 | {s.intervalo()}"
        assert s.registrada == at(125), f"S50 | {s.registrada}"
        given = replace(corto(), sin_mark=(s,))
        for hasta, seen in ((124, ()), (125, (s,))):
            assert given.conocido(at(hasta)).sin_mark == seen, f"S50 | at {hasta}"


def test_what_is_booked_keeps_its_value() -> None:
    """Even if the interval were another one now, and even with the true mark."""
    m, sid = corto(), "funding:20261211T120100000000Z"
    booked = _Fijos(ids=frozenset({sid}), supuestos={sid: D("104")})
    for marks in (m.marks, (ValorMark(at(60), D("97"), at(200)), *m.marks)):
        ((paid, _),) = _cobros(-1, m, marks, at(1), at(300), booked)
        assert (paid.mark, paid.supuesto) == (D("104"), True), f"S50 | {paid}"


def test_a_payment_supposed_counts_while_it_may_come_before_the_closing() -> None:
    """02 §7.6.5, 1: 5 % of 105 leaves 94.75 of margin, and from 194.52 up it is liquidated; the
    index gets to 194.6, and with the payment of the other end it would not be."""
    ops = (op(1, 118.5, "105"),)
    m = corto(tasa="-0.05", ops=ops, sin=(120,))
    line = ver(m).peor.linea
    assert not all(r.igual for r in line.resoluciones), "S50 | they do not compete"
    for alto, expected in (("155.68", Minuto.FALLA), ("155.5", Minuto.CUMPLE)):
        lost = MinutoMark(False, None, True, VelaIndex(D(99), D(alto), at(200)))
        found = descartes([(line, m)], CORTO, TIEMPOS, at(300), Series({}, {minute(1): lost}))
        assert found == {minute(1): expected}, f"S50 | {alto}: {found}"


def test_without_a_later_mark_it_goes_on_waiting() -> None:
    m = corto()
    quiet = replace(m, marks=())
    assert ver(quiet).peor.linea.suspenso is not None, "S50 | the mark may still come"
    alone = replace(m, sin_mark=())
    assert ver(alone).peor.linea.suspenso is not None, "S50 | without the index there is nothing"


def test_with_two_orders_there_is_no_range_and_the_bound_stays_without_a_liquidation() -> None:
    """The exit competes with a T_k that has its mark. Nobody is liquidated: it is bounded as ever.
    With a mark that liquidates the worst end, nothing is."""
    ops = (op(1, 178.5, "105"),)
    known = {"rates": ((180, "-0.01"),), "ops": ops}
    calm = ver(corto(marks=((180, "100"),), **known))
    assert calm.acotados and calm.mejor is None, f"S50 | {calm.falta}"
    assert any(not r.igual for r in calm.peor.linea.resoluciones), "S50 | nothing competes"
    hit = ver(corto(marks=((150, "198.75"), (180, "100")), **known))
    assert not hit.acotados, "S50 | a liquidation, and something else"


def test_a_liquidation_in_an_order_that_is_not_the_worst_leaves_no_bound() -> None:
    """The target and the exit of the stop compete. If the target goes first it closes the three at
    90. If not, the exit takes two, at 20, and the third is liquidated later: that ends better, and
    with the other end of the interval nobody knows how it ends."""
    pl = plan(contracts=3, stop="105", target="90")
    ops = (op(1, 178.5, "105"), op(2, 179.5, "89"))
    cheap = Libro("C1", (Nivel(D("19"), D(50)),), (Nivel(D("20"), D(2)),))
    books = (
        received("C0", 0, bid="100", ask="101"),
        LibroRecibido(cheap, at(100), True),
        received("C3", 280, bid="100", ask="101"),
    )
    m = replace(corto(marks=((250, "198.75"),), ops=ops), libros=books)
    general = ver(con_mark(m, {at(60): D(105)}), pl=pl)
    line = general.peor.linea
    assert general.acotados and line.posicion.res == D("26.85"), f"S50 | {general.falta}: {line}"
    ends = [v.asentados[-1].suceso.split(":")[0] for v in line.vidas]
    assert ends[0] != "mark" and "mark" in ends, f"S50 | the orders end with {ends}"
    found = ver(m, pl=pl)
    assert not found.acotados and found.mejor is None, f"S50 | {found.rango}"


def test_the_general_rules_are_not_removed() -> None:
    """The trace of F5DAT-06: two contracts, a stop and a target whose order is not known, and a
    book that only takes one. Nobody is liquidated, and there is no bound."""
    pl = plan(contracts=2, stop="105", target="90")
    ops = (op(1, 178.5, "105"), op(2, 179.5, "89"))
    m = corto(ops=ops)
    thin = Libro("C1", (Nivel(D("100"), D(50)),), (Nivel(D("101"), D(1)),))
    books = (received("C0", 0, bid="100", ask="101"), LibroRecibido(thin, at(100), True))
    found = ver(replace(m, libros=books), pl=pl)
    line = found.peor.linea
    assert line.sin_cota and not line.liquidada, f"S50 | {line.resoluciones}"
    assert not found.acotados and found.mejor is None, "S50 | a bound that nobody gave"


def test_without_work_for_the_other_end_there_is_no_bound() -> None:
    m = corto()
    needs = next(n for n in range(1, 200) if _alcanza(m, n))
    found = ver(m, trabajo=needs)
    assert not found.acotados and found.mejor is None, f"S50 | {needs}: {found.falta}"


def _alcanza(m: Mercado, trabajo: int) -> bool:
    try:
        ver(m, trabajo=trabajo)
    except SinTrabajo:
        return False
    return True


# What is judged of it --------------------------------------------------------------------------


def juzga(m: Mercado, sin_index: tuple[int, ...] = ()) -> Any:
    found = ver(m)
    whole = series(None, {minute(k): MinutoMark(True, "S2", True) for k in sin_index})
    given = CORTO, TIEMPOS, True, at(300), whole, {**VALID, "C3": "valida"}, found.peor.mercado
    return evaluar(found.peor.linea, *given, mundos=found)


def test_its_minute_is_partial_and_the_result_says_on_what_it_rests() -> None:
    exit_ = (op(1, 250, "105"),)
    ev = juzga(corto(ops=exit_, index="101"))
    assert ev.criterios.f2v is Criterio.PARCIAL, f"S50 | {ev.criterios}"
    assert ev.rango == (D("-6.9595"), D("-7.0605")), f"S50 | {ev.rango}"
    assert len(ev.dependencias) == 1, f"S50 | {ev.dependencias}"
    rests = ev.dependencias[0]
    assert (rests.supuesto, rests.minuto) == ("index_5", at(60)), f"S50 | {rests}"
    assert rests.registrada == at(125) and len(rests.velas) == 2, f"S50 | {rests}"
    assert rests.vela == (D(101), D(101)), f"S50 | {rests}"
    assert (rests.intervalo, rests.valor) == ((D("95.95"), D("106.05")), D("106.05")), (
        f"S50 | {rests}"
    )


def test_its_minute_fails_with_another_uncertainty_even_if_its_candle_is_whole() -> None:
    m = corto(marks=((240, "100"),), rates=((240, "-0.01"),), ops=(op(1, 238.5, "105"),))
    ev = juzga(m)
    assert ev.criterios.f1 is Criterio.PARCIAL, f"S50 | {ev.criterios}"
    assert ev.criterios.f2v is Criterio.FALLA and ev.rango is None, f"S50 | {ev}"


# The true mark, later ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "outcome", "kept"),
    [
        ("100", "conservada", "-7.05"),  # better than the one booked, that stays
        ("105", None, "-7.05"),  # the same
        ("106", "corregida", "-7.06"),  # out of the interval, by its bad side
        ("94", "conservada", "-7.05"),  # and by the good one
    ],
)
def test_the_true_mark_corrects_only_for_the_worse(
    value: str, outcome: str | None, kept: str
) -> None:
    """It comes at 290, with the position already closed. What is booked stays as it was."""
    m = corto(ops=(op(1, 250, "105"),))
    late = tuple(sorted((*m.marks, ValorMark(at(60), D(value), at(290))), key=lambda x: x.tau))
    who = Caso(position(direction=-1), CORTO, TIEMPOS, Q, 24, "r-p")
    first = iniciar(who, m, at(285), Series({}, {}))
    assert first.retenido == D("-7.05") and not first.vivo.bloqueada, f"S50 | {first.retenido}"
    given = first.vivo, who, replace(m, marks=late), at(300), Series({}, {})
    second = _tagged("S50", lambda: avanzar(*given))
    said = second.revision.desenlace if second.revision is not None else None
    assert (said, second.retenido) == (outcome, D(kept)), f"S50 | {said}, {second.retenido}"
    assert second.vivo.fijado == first.vivo.fijado, "S50 | what is booked changed"
    assert not second.vivo.bloqueada, "S50 | blocked with both lines closed"
    again = avanzar(second.vivo, who, replace(m, marks=late), at(301), Series({}, {}))
    assert again.revision is None and again.retenido == D(kept), "S50 | it is not corrected twice"


def test_the_true_mark_of_an_open_position_blocks_until_it_closes() -> None:
    """With another margin the two lines cannot be compared until the closing."""
    m = corto(ops=(op(1, 250, "105"),))
    late = tuple(sorted((*m.marks, ValorMark(at(60), D("100"), at(200))), key=lambda x: x.tau))
    who = Caso(position(direction=-1), CORTO, TIEMPOS, Q, 24, "r-p")
    paso = iniciar(who, replace(m, marks=late), at(190), Series({}, {}))
    seen = []
    for hasta in (210, 220, 285):
        given = paso.vivo, who, replace(m, marks=late), at(hasta), Series({}, {})
        paso = _tagged("S50", lambda g=given: avanzar(*g))
        seen.append((paso.vivo.bloqueada, paso.revision and paso.revision.desenlace))
    assert seen == [(True, "sin_cota"), (True, None), (False, "conservada")], f"S50 | {seen}"


def test_nothing_is_supposed_once_the_cut_has_the_true_mark() -> None:
    """The engine sees at ``c`` later what a cut has: a true mark that comes in between is not used
    yet, and the index neither (R18). What was booked with it before stays."""
    tiempos = replace(TIEMPOS, c=10 * S)
    who = Caso(position(direction=-1), CORTO, tiempos, Q, 24, "r-p")
    m = corto()  # supposed from 125 on, and booked at 135
    late = tuple(sorted((*m.marks, ValorMark(at(60), D("100"), at(133))), key=lambda x: x.tau))
    came, none = replace(m, marks=late), Series({}, {})

    def used(m: Mercado, *cuts: int) -> list[Any]:
        paso = iniciar(who, m, at(130), none)
        for hasta in cuts:
            given = paso.vivo, who, m, at(hasta), none
            paso = _tagged("S50", lambda g=given: avanzar(*g))
        return [value for f in paso.vivo.fijado for _, value in f.supuestos]

    assert used(m, 136) == [D("105")], "S50 | not supposed without the true one"
    assert used(came, 136) == [], "S50 | supposed, and the cut had the true one"
    assert used(came, 136, 150) == [], "S50 | supposed, and it had seen the true one"
    again = replace(came, marks=tuple(x for x in late if x.tau != at(60)))
    first = avanzar(iniciar(who, again, at(130), none).vivo, who, again, at(136), none)
    then = replace(
        m, marks=tuple(replace(x, t_lib=at(140)) if x.tau == at(60) else x for x in late)
    )
    stays = _tagged("S50", lambda: avanzar(first.vivo, who, then, at(145), none))
    assert stays.vivo.fijado == first.vivo.fijado, "S50 | what is booked changed"


def _retoma(who: Caso, m: Mercado, v: Vivo) -> Vivo:
    return retomar(
        who, m, v.hasta, v.entrada, v.fijado, v.correcciones, v.revision, v.base, v.corregidos,
        distinta=v.distinta, bloqueada=v.bloqueada,
    )  # fmt: skip


@pytest.mark.parametrize("booked", [False, True])
def test_a_step_is_taken_up_again_with_the_work_that_it_took(booked: bool) -> None:
    """The trace of the reviewer (F5E5C-01): the true mark comes in the ``c`` before the cut. The
    step supposes nothing, and who takes it up again neither: the limit that was enough for one
    is enough for the other. The same when it had been booked with the index before, and in the
    steps that follow."""
    tiempos, none = replace(TIEMPOS, c=10 * S), Series({}, {})
    m = corto()  # supposed from 125 on, and booked at 135
    late = tuple(sorted((*m.marks, ValorMark(at(60), D("100"), at(133))), key=lambda x: x.tau))
    came = replace(m, marks=late)
    cuts = (130, 136, 150, 300) if booked else (136, 150, 300)
    if booked:  # it comes once the step of 136 has booked what was supposed
        came = replace(
            m, marks=tuple(replace(x, t_lib=at(140)) if x.tau == at(60) else x for x in late)
        )
    least = []
    for trabajo in range(1, 40):
        who = Caso(position(direction=-1), CORTO, tiempos, Q, 24, "r-p", b_trabajo=trabajo)
        state: Vivo | None = None
        done = 0
        for hasta in cuts:
            seen = replace(came, marks=tuple(x for x in came.marks if x.t_lib <= at(hasta)))
            given = who, seen, at(hasta), none
            try:
                paso = iniciar(*given) if state is None else avanzar(state, *given)
            except SinTrabajo:
                break
            again = _tagged("S50", lambda g=(who, seen, paso.vivo): _retoma(*g))
            assert again == paso.vivo, f"S50 | {trabajo} at {hasta}: {again}"
            # the next cut has what came since, and it is taken up again with all of it
            again = _tagged("S50", lambda g=(who, came, paso.vivo): _retoma(*g))
            assert again == paso.vivo, f"S50 | {trabajo} at {hasta}, with what came later"
            state, done = again, done + 1
        least.append(done)
    assert least[0] >= 1 and least[-1] == len(cuts), f"S50 | {least}"
    supposed = [value for f in state.fijado for _, value in f.supuestos] if state else None
    assert supposed == ([D("105")] if booked else []), f"S50 | {supposed}"


def test_what_lacked_its_mark_without_an_effect_comes_back_with_the_index() -> None:
    """The short is liquidated half a second after its T_k, of rate 0, and in the order booked the
    funding finds it closed. When the index comes, there is still nothing to suppose there."""
    m = corto(tasa="0", marks=((60.5, "300"),))
    who = Caso(position(direction=-1), CORTO, TIEMPOS, Q, 24, "r-p")
    first = iniciar(who, m.conocido(at(90)), at(90), Series({}, {}))
    booked = [e for f in first.vivo.fijado for e in f.sucesos]
    assert [effect for _, _, effect in booked].count(False) == 1, f"S50 | {booked}"
    given = first.vivo, who, m, at(130), Series({}, {})
    second = _tagged("S50", lambda: avanzar(*given))
    assert second.vivo.fijado == first.vivo.fijado, "S50 | what is booked changed"


def _paso(who: Caso, state: Any, m: Mercado, hasta: datetime) -> Any:
    def step() -> Any:
        return iniciar(who, m, hasta) if state is None else avanzar(state, who, m, hasta)

    return _tagged("S50", step)


@pytest.mark.parametrize("block", range(3))
def test_no_step_changes_what_another_left(block: int) -> None:
    seen: Counter[str] = Counter()
    for seed in range(casos(30)):
        rng = random.Random(f"{block}-{seed}")
        p, pl, m, tiempos = con_tardios(rng)
        who = Caso(p, pl, tiempos, Q, 24, "r-p", b_trabajo=TRABAJO)
        state, when = None, 1.3
        while when < 340:
            when += rng.uniform(10, 90)
            hasta = T0 + round(when, 3) * S
            now = m.conocido(hasta)
            paso = _paso(who, state, now, hasta)
            before = state.fijado if state is not None else ()
            where = f"S50 | {block}-{seed} at {when:.3f}"
            assert paso.vivo.fijado[: len(before)] == before, f"{where}: what is booked changed"
            state = paso.vivo
            came = {x.tau for x in now.marks}
            given = {s.instante for a in paso.linea.asentados for s in a.supuestos}
            seen["supuestos"] += bool(given)
            seen["tardios"] += bool(given & came)
    assert min(seen["supuestos"], seen["tardios"]) > 0, f"S50 | {seen}"


@pytest.mark.parametrize("rate", ["-0.01", "0", "0.01"])
@pytest.mark.parametrize("direction", [1, -1])
def test_the_end_does_not_depend_on_the_context_of_the_caller(direction: int, rate: str) -> None:
    """F5E2D-03: who pays was worked out in the caller's context. With narrow limits a rate of
    1 % was 0, nobody paid, and the supposed mark was the end that takes the least."""
    who = position(direction=direction)
    how = plan(contracts=1, stop="95" if direction == 1 else "105", target=None)
    case = Caso(who, how, TIEMPOS, Q, 24, "r-i", b_trabajo=TRABAJO)
    m, known = corto(tasa=rate), Series({}, {})

    def ask() -> list[tuple[object, ...]]:
        now = m.conocido(at(130))
        told = [_judged(iniciar(case, now, at(130), known), case, now, known)]
        for t in (190, 300):  # each one from the state that is read again
            now, before = m.conocido(at(t)), told[-1][2]
            told.append(_judged(avanzar(before, case, now, at(t), known), case, now, known))
        return told

    whole = ask()
    pays = D(rate) * direction > 0
    supposed = [mark for f in whole[-1][0].vivo.fijado for _, mark in f.supuestos]
    end = D(105) if pays else D(95)
    assert supposed == [end], f"S50 | {supposed} and not {end}"
    for prec in (1, 28):
        for context in CALLERS:
            with caller(prec, *context):
                found = ask()
            assert repr(found) == repr(whole), f"S47 | {prec}, {context}"
