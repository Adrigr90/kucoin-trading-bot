"""The credited minutes in the engine (02 §7.6.4, rule S48): one is worth the same as the minute
with a candle that crosses nothing, from its record and not before; and a trade known later undoes
it from then on, with one correction at most."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

from kbot.sim.alternativas import Mundos, _instantes, mundos
from kbot.sim.marca import MINUTO, Acreditado, CanalSucesos, Hueco, progreso, sin_fuente, t_lib
from kbot.sim.motor import Mercado, NivelStop, Plan, visto_last
from kbot.sim.resultado import Series, evaluar
from kbot.sim.ventanas import MinutoLast
from kbot.sim.vivo import Caso, Paso, avanzar, iniciar
from tests.unit.sim.test_alternativas import _tagged, discrepant
from tests.unit.sim.test_motor import TIEMPOS, Q, at, market, op, plan, position, received, vela
from tests.unit.sim.test_resultado import minute, series

L, V = TIEMPOS.L, TIEMPOS.V
FLAT = "100"  # between the stop, at 95 or 98, and the target, at 110
CLOSED = MinutoLast("cerrada_rest", None)
END = 420


@dataclass(frozen=True)
class Mundillo:
    """What happened, in seconds and prices: the gaps (a, d, r), the trades (τ, price), the candles
    of the minutes of the gaps (high, low, when) and the credits (when) of those without trades."""

    huecos: tuple[tuple[int, int, int | None], ...]
    ops: tuple[tuple[int, int], ...]
    velas: tuple[tuple[int, int, int, int], ...]
    creditos: tuple[tuple[int, int], ...]
    duda: tuple[int, int, int] | None = None  # a minute with two versions, and its other extremes
    nivel: int | None = None  # when the stop moves to 98
    desmentidos: tuple[tuple[int, int], ...] = ()  # when a trade of a credited minute is known

    def plan(self) -> Plan:
        if self.nivel is None:
            return plan()
        return replace(plan(), stops=(NivelStop(at(self.nivel), D("98")),), frescura=60 * Q)

    def mercado(self, como_velas: bool = False) -> Mercado:
        """Its market: with each credit as such, or as a candle of the same moment that crosses
        nothing."""
        given = [(m, vela(m, str(hi), str(lo), came)) for m, hi, lo, came in self.velas]
        if como_velas:
            given += [(m, vela(m, FLAT, FLAT, came)) for m, came in self.creditos]
        ends = dict(self.desmentidos)
        credits = [
            (m, Acreditado(at(60 * m), at(came), at(ends[m]) if m in ends else None))
            for m, came in (() if como_velas else self.creditos)
        ]
        gaps, known = [], {}
        for a, d, r in self.huecos:
            last = END // 60 if r is None else r // 60
            inside = range((a - 2) // 60, last + 1)
            for m in inside:
                known.setdefault(m, d)
            gaps.append(
                Hueco(
                    at(a),
                    at(d),
                    None if r is None else at(r),
                    tuple((v.minuto, v.disponible_en) for m, v in given if m in inside),
                    tuple(x for m, x in credits if m in inside),
                )
            )
        alive = [
            s
            for s in range(END + 1)
            if all(s <= a or (r is not None and s >= r) for a, _, r in self.huecos)
        ]
        canales = (CanalSucesos("last", tuple(at(s) for s in alive), tuple(gaps)),)
        ops = []
        for n, (s, price) in enumerate(self.ops, 1):
            when = t_lib(at(s), at(s + 1), canales, L, V)
            if when is not None:
                ops.append(replace(op(n, s, str(price)), disponible_en=at(s + 1), t_lib=when))
        velas = tuple(replace(v, t_lib=max(v.t_lib, at(known[m]))) for m, v in given)
        books = [received(f"C{s}", s) for s in range(0, END, 30)]
        proofs = [at(s) for s in range(END + 1)]
        return replace(market(ops, books, proofs), velas=velas, canales=canales)

    def series(self, como_velas: bool = False, hasta: float = END) -> Series:
        """What each minute is by a cut."""
        out = {minute(m): CLOSED for m in range(END // 60 + 1)}
        out |= {minute(m): MinutoLast(None, None) for m, *_, came in self.velas if came > hasta}
        ends = dict(self.desmentidos)
        closed = {m for m, *_, came in self.velas if came <= hasta}
        for m, came in self.creditos:
            if came > hasta or ends.get(m, END + 1) <= hasta:
                out[minute(m)] = CLOSED if m in closed else MinutoLast(None, None)
            elif not como_velas:
                out[minute(m)] = MinutoLast(None, None, acreditado=at(came))
        if self.duda is not None:
            m, low, high = self.duda
            out[minute(m)] = discrepant((FLAT, str(low)), (FLAT, str(high)))
        return series(out, minutes=END // 60 + 1)

    def antes(self, hasta: float) -> Mundillo:
        """The same without the credits recorded after ``hasta``."""
        return replace(self, creditos=tuple(x for x in self.creditos if x[1] <= hasta))


@st.composite
def mundillos(draw: st.DrawFn, trades: st.SearchStrategy[int] | None = None) -> Mundillo:
    gaps: list[tuple[int, int, int | None]] = []
    since = draw(st.integers(20, 130))
    for _ in range(draw(st.integers(1, 2))):
        a = since + draw(st.integers(0, 60))
        d = a + draw(st.integers(0, 30))
        r = d + draw(st.integers(1, 90))
        gaps.append((a, d, r))
        since = r
    if gaps[-1][1] < 250 and draw(st.integers(0, 4)) == 0:
        gaps[-1] = (*gaps[-1][:2], None)
    out = [(a, END + 1 if r is None else r) for a, _, r in gaps]
    taus = draw(st.sets(st.integers(2, 390), max_size=8))
    taus = sorted(s for s in taus if all(s <= a or s >= r for a, r in out))
    price = trades or st.sampled_from([94, 95, 97, 98, 99, 100, 101, 109, 110, 111])
    ops = tuple((s, draw(price)) for s in taus)
    velas, credits = [], []
    minutes = {m for a, r in out for m in range((a - 2) // 60, min(r, END - 60) // 60 + 1)}
    for m in sorted(minutes):
        inside = [p for s, p in ops if s // 60 == m]
        came = 60 * (m + 1) + draw(st.integers(1, 90))
        if inside or draw(st.integers(0, 3)) == 0:
            seen = [*inside, draw(price)]
            velas.append((m, max(seen), min(seen), came))
        elif draw(st.integers(0, 5)):  # and if not, nothing comes of it
            credits.append((m, came))
    doubt = None
    free = [m for m in range(6) if m not in minutes]
    if free and draw(st.booleans()):
        k = draw(st.sampled_from(free))
        doubt = (k, draw(st.sampled_from([94, 97, 100])), draw(st.sampled_from([100, 111])))
    level = draw(st.none() | st.integers(5, 300))
    return Mundillo(tuple(gaps), ops, tuple(velas), tuple(credits), doubt, level)


def libre(mundo: Mundillo, hasta: float, como_velas: bool = False) -> Mundos:
    m, s = mundo.mercado(como_velas), mundo.series(como_velas, hasta)
    return _tagged("S48", lambda: mundos(position(), mundo.plan(), m, TIEMPOS, Q, at(hasta), 24, s))


def dice(found: Mundos) -> list[Any]:
    """All that a result says: its bound, the line of what was observed, and what can come of the
    others. A candle also has them tried just before and just after its own minute, in vain."""
    seen = found.mundos[0]
    others = {
        (
            tuple((v.minuto, v.motivo, v.cruza) for v in w.versiones),
            w.linea.posicion.res,
            w.linea.posicion.cerrada,
            w.linea.sin_cota,
        )
        for w in found.mundos
    }
    line = seen.linea
    first = (line.asentados, line.disparo, line.vistos, line.procesado_hasta, seen.tabla)
    return [found.acotados, found.dudosos, found.falta, found.rango, first, others]


def sin_vistos(found: Mundos) -> list[Any]:
    """The same without when each event was known to have happened."""
    acotados, dudosos, falta, ends, (asentados, disparo, vistos, *rest), others = dice(found)
    events = tuple((v.id, v.instante) for v in vistos)
    return [acotados, dudosos, falta, ends, (asentados, disparo, events, *rest), others]


def soltadas(mundo: Mundillo) -> list[Any]:
    """When each trade is released."""
    return [(o.secuencia, o.t_lib) for o in mundo.mercado().operaciones]


def juicio(mundo: Mundillo, found: Mundos, hasta: float, como_velas: bool = False) -> Any:
    m, s = mundo.mercado(como_velas), mundo.series(como_velas, hasta)
    books = {f"C{k}": "valida" for k in range(0, END, 30)}
    line = found.peor.linea
    try:
        out = evaluar(line, mundo.plan(), TIEMPOS, True, at(hasta), s, books, m, mundos=found)
    except ValueError as error:  # still provisional: a minute waits
        return type(error).__name__
    return out.criterios, out.rango


@settings(max_examples=120, deadline=None)
@given(mundillos(), st.lists(st.integers(60, END), min_size=1, max_size=3))
def test_a_credit_is_worth_a_candle_that_crosses_nothing(mundo: Mundillo, cuts: list[int]) -> None:
    """The lines, the worlds, their bound and what is judged of them, at any cut."""
    assume(mundo.creditos)
    for hasta in (*cuts, END):
        one, other = libre(mundo, hasta), libre(mundo, hasta, como_velas=True)
        said, want = dice(one), dice(other)
        assert said == want, f"S48 | at {hasta}: credited {said}, with a candle {want}"
        judged = juicio(mundo, one, hasta), juicio(mundo, other, hasta, como_velas=True)
        assert judged[0] == judged[1], f"S48 | at {hasta}: {judged}"


@settings(max_examples=500, deadline=None)
@given(mundillos(), st.integers(60, END))
# The credit of minute 1 is recorded before its gap is known: until then it says nothing
@example(
    Mundillo(((20, 25, 50), (121, 150, 170)), (), ((0, 94, 94, 140),), ((1, 125), (2, 181))), 160
)
def test_it_says_as_much_of_how_far_the_last_had_got(mundo: Mundillo, hasta: int) -> None:
    """What a decision knew to have happened: a credit says it as that candle does, whatever
    crossing it is asked about."""
    one, other = mundo.mercado(), mundo.mercado(como_velas=True)
    for cut in (hasta, END):
        for cruce in (*one.operaciones, *one.velas):
            seen, want = visto_last(cruce, one, at(cut)), visto_last(cruce, other, at(cut))
            assert seen == want, f"S48 | at {cut}: {cruce} seen at {seen}, with a candle {want}"


@settings(max_examples=100, deadline=None)
@given(mundillos(), st.integers(60, END))
def test_before_its_record_it_is_worth_nothing(mundo: Mundillo, hasta: int) -> None:
    before = mundo.antes(hasta)
    assume(before != mundo)
    one, other = libre(mundo, hasta), libre(before, hasta)
    # A trade after the gap has its release worked out with all that is known: that later one is
    # after this cut in both, and nothing else of the market changes.
    said, want = dice(one), dice(other)
    assert said == want, f"S48 | at {hasta}: {said}, and without the credits {want}"


@settings(max_examples=30, deadline=None)
@given(mundillos())
def test_the_alternatives_look_at_when_a_credit_is_released(mundo: Mundillo) -> None:
    """An operation that was not received is tried at both sides of it, as with that candle."""
    assume(mundo.creditos)
    own, line = mundo.mercado(), libre(mundo, END).mundos[0].linea
    _, seen = _instantes(line, mundo.plan(), own, TIEMPOS, Q, at(END))
    flat = {m for m, _ in mundo.creditos}
    want = {
        v.t_lib
        for v in mundo.mercado(como_velas=True).velas
        if (v.minuto - at(0)) // MINUTO in flat
    }
    assert want <= seen, f"S48 | not looked at: {sorted(want - seen)}"


@pytest.mark.parametrize("late", [0, 1])
def test_a_credit_has_the_same_24_hours_as_a_candle(late: int) -> None:
    """That instant included (02 §7.2.8)."""
    came = at(60) + timedelta(hours=24, microseconds=late)
    gap = Hueco(at(20), at(30), at(50))
    credited = replace(gap, acreditados=(Acreditado(at(0), came),))
    with_candle = replace(gap, velas=((at(0), came),))
    for t in (came - timedelta(microseconds=1), came, came + timedelta(hours=1)):
        said, want = credited.resuelto(t, L), with_candle.resuelto(t, L)
        assert said == want == (late == 0 and t >= came), f"S48 | {late} us, at {t}: {said}"


@settings(max_examples=100, deadline=None)
@given(mundillos(), st.integers(1, 90), st.integers(0, END))
def test_a_cut_knows_no_credit_nor_denial_of_later(mundo: Mundillo, denied: int, t: int) -> None:
    """Of a cut of before, a credit recorded later does not exist, and a trade known later has not
    undone one."""
    gone = tuple((m, came + denied) for m, came in mundo.creditos)
    (canal,) = replace(mundo, desmentidos=gone).mercado().canales
    assert isinstance(canal, CanalSucesos), "S48 | the channel of the trades"
    for gap in canal.huecos:
        credits = gap.conocido(at(t)).acreditados
        want = [
            (x.minuto, x.desde, x.hasta if x.hasta is not None and x.hasta <= at(t) else None)
            for x in gap.acreditados
            if x.desde <= at(t)
        ]
        said = [(x.minuto, x.desde, x.hasta) for x in credits]
        assert said == want, f"S48 | known at {t}: {said}, and not {want}"


# A trade of a credited minute, known later ------------------------------------------------------


def paso_a_paso(mundo: Mundillo, cuts: list[int]) -> list[Paso]:
    """The live engine at each instant: undoing what is settled, or failing, breaks S48."""
    pasos: list[Paso] = []
    m, pl = mundo.mercado(), mundo.plan()
    who = Caso(position(), pl, TIEMPOS, Q, 24, "r-p")
    for hasta in cuts:
        given = who, m, at(hasta), mundo.series(hasta=hasta)
        pasos.append(
            _tagged(
                "S48",
                lambda g=given: avanzar(pasos[-1].vivo, *g) if pasos else iniciar(*g),
            )
        )
    return pasos


@st.composite
def desmentidos(draw: st.DrawFn) -> tuple[Mundillo, int, int, int | None]:
    """A world without anything else in doubt, one of its credited minutes, when a trade of it is
    known and when its candle comes, if it does: it may cross any level."""
    mundo = replace(draw(mundillos()), duda=None)
    assume(mundo.creditos)
    m, came = draw(st.sampled_from(mundo.creditos))
    denied = came + draw(st.integers(1, 120))
    candle = draw(st.none() | st.integers(0, 120).map(lambda n: denied + n))
    if candle is not None:
        hi, lo = draw(st.sampled_from([(100, 100), (111, 100), (100, 94), (111, 94), (101, 97)]))
        mundo = replace(mundo, velas=tuple(sorted((*mundo.velas, (m, hi, lo, candle)))))
    return replace(mundo, desmentidos=((m, denied),)), m, denied, candle


@settings(max_examples=100, deadline=None)
@given(desmentidos(), st.lists(st.integers(3, END), min_size=1, max_size=4))
# Of what a decision knew, what the denied list said of the last stays
@example(
    (
        Mundillo(
            ((20, 30, 120),),
            (),
            ((0, 94, 94, 61), (1, 111, 111, 182)),
            ((2, 181),),
            None,
            None,
            ((2, 182),),
        ),
        2,
        182,
        None,
    ),
    [3],
)
# A trade that was going to be released between the denial and the candle waits for it
@example(
    (
        Mundillo(
            ((62, 62, 120),),
            ((2, 97), (180, 94)),
            ((1, 100, 100, 182),),
            ((1, 121), (2, 181)),
            None,
            None,
            ((1, 122),),
        ),
        1,
        122,
        182,
    ),
    [3],
)
# The gap is known when the credit no longer counts
@example(
    (
        Mundillo(((32, 62, 63),), (), ((1, 94, 94, 121),), ((0, 61),), None, None, ((0, 62),)),
        0,
        62,
        None,
    ),
    [3],
)
# Another gap held the progress: the credit of the second one let nothing on
@example(
    (
        Mundillo(
            ((62, 62, 63), (118, 123, 124)),
            (),
            ((1, 94, 94, 182),),
            ((2, 181),),
            None,
            None,
            ((2, 182),),
        ),
        2,
        182,
        None,
    ),
    [3],
)
def test_a_trade_known_later_undoes_the_credit(
    found: tuple[Mundillo, int, int, int | None], cuts: list[int]
) -> None:
    """Until then it counted, and what it let settle stays. From then on, without its candle, there
    is no bound if something went on beyond the minute, and it is as if nobody had credited it if
    nothing did; with a candle that crosses nothing, as if nobody had denied it, or credited it."""
    mundo, m, denied, candle = found
    kept = replace(mundo, desmentidos=(), velas=tuple(v for v in mundo.velas if v[0] != m))
    never = replace(mundo, desmentidos=(), creditos=tuple(c for c in mundo.creditos if c[0] != m))
    for hasta in (*cuts, denied - 1, min(denied, END), END):
        if hasta < denied:
            assert dice(libre(mundo, hasta)) == dice(libre(kept, hasta)), f"S48 | at {hasta}"
            continue
        one = libre(mundo, hasta)
        if candle is not None and candle <= hasta:
            (vela_,) = [v for v in mundo.velas if v[0] == m]
            # Between the denial and the candle nothing of after it is released: what was going to
            # be comes later, as if nobody had credited it, and only then it can end otherwise.
            for otro in (kept, never) if vela_[1:3] == (100, 100) else ():
                if soltadas(otro) == soltadas(mundo):
                    said, want = sin_vistos(one), sin_vistos(libre(otro, hasta))
                    assert said == want, f"S48 | {hasta}: {said}, and not {want}"
            continue
        reached = [progreso(x.mercado().canales[0], at(denied - 1), L, V) for x in (kept, never)]
        passed = reached[0] != reached[1]  # the credit let something on
        line = one.mundos[0].linea
        closed = [a.t_eco for a in line.asentados if a.posicion and a.posicion.cerrada]
        if not passed:
            # Only what the list said of how far the last had got stays: it had a trade of after it.
            other = libre(replace(never, desmentidos=()), hasta)
            said, want = sin_vistos(one), sin_vistos(other)
            assert said == want, f"S48 | {hasta}, nothing went on: {said}, not {want}"
            for v, w in zip(line.vistos, other.mundos[0].linea.vistos, strict=True):
                assert w.visto is None or (v.visto is not None and v.visto <= w.visto), (
                    f"S48 | {hasta}: {v.id} seen at {v.visto}, and without the credit {w.visto}"
                )
        elif not closed or min(closed) >= at(60 * (m + 1)):
            assert not one.acotados, f"S48 | {hasta}: a bound without the candle of {m}: {one}"
    pasos = paso_a_paso(mundo, sorted({*cuts, denied - 1, denied, denied + 121, denied + 240}))
    for paso in pasos:
        assert len(paso.vivo.correcciones) <= 1, f"S48 | {paso.vivo.correcciones}"


def test_a_trade_known_later_takes_the_bound_of_any_world() -> None:
    """What was received set off the stop in minute 1, and one version of that minute does not
    confirm it. In that world the position lives through minute 3, that was credited and denied."""
    mundo = Mundillo(
        ((125, 130, 185),),
        ((70, 94), (250, 94)),
        ((2, 100, 100, 181),),
        ((3, 245),),
        duda=(1, 94, 100),
    )
    before = libre(mundo, 300)
    assert before.acotados and len(before.mundos) > 1, f"S48 | {before.falta}"
    denied = libre(replace(mundo, desmentidos=((3, 260),)), 300)
    assert not denied.acotados, f"S48 | a bound without the candle of minute 3: {denied.rango}"


# Several credits denied (F5E2D-01) ----------------------------------------------------------------


@st.composite
def negados(draw: st.DrawFn) -> Mundillo:
    """A world with each credit denied or not, at any time, and with its candle or not."""
    mundo = replace(draw(mundillos()), duda=None)
    assume(len(mundo.creditos) > 1)
    ends, velas = [], list(mundo.velas)
    for m, came in mundo.creditos:
        if draw(st.integers(0, 3)):
            ends.append((m, came + draw(st.integers(1, 120))))
            if draw(st.booleans()):
                velas.append((m, 100, 100, ends[-1][1] + draw(st.integers(0, 90))))
    return replace(mundo, velas=tuple(sorted(velas)), desmentidos=tuple(ends))


def soltaron(mundo: Mundillo, t: int) -> list[int]:
    """The minutes denied by ``t``, without their candle, whose credit let the progress on at any
    instant of those in which it counted: each instant by itself, with what counted at it."""
    ends = dict(mundo.desmentidos)
    given = [*mundo.creditos, *mundo.desmentidos, *((m, came) for m, *_, came in mundo.velas)]
    turns = {x for _, x in given} | {x for _, *seen in mundo.huecos for x in seen if x is not None}
    turns |= {x - 1 for x in turns}  # what counts changes only at them
    out = []
    for m, came in mundo.creditos:
        if m not in ends or ends[m] > t or any(k == m and c <= t for k, *_, c in mundo.velas):
            continue
        for s in sorted(x for x in turns if came <= x < ends[m]):
            count = tuple(x for x in mundo.creditos if x[1] <= s < ends.get(x[0], s + 1))
            now = replace(mundo, desmentidos=(), creditos=count)
            never = replace(now, creditos=tuple(x for x in count if x[0] != m))
            one, other = (x.mercado().canales[0] for x in (now, never))
            if progreso(one, at(s), L, V) != progreso(other, at(s), L, V):
                out.append(m)
                break
    return out


@settings(max_examples=60, deadline=None)
@given(negados(), st.integers(60, END))
def test_each_denied_credit_answers_for_what_it_let_on(mundo: Mundillo, t: int) -> None:
    """Whatever the others were denied before it, and whichever candle comes first."""
    (canal,) = mundo.mercado().canales
    assert isinstance(canal, CanalSucesos), "S48 | the channel of the trades"
    for hasta in {t, END, *(end for _, end in mundo.desmentidos)}:
        said = sorted((m - at(0)) // MINUTO for m in sin_fuente(canal, at(hasta), L, V))
        want = soltaron(mundo, hasta)
        assert said == want, f"S48 | at {hasta}, without a source {said}, and not {want}"


@pytest.mark.parametrize("vela_de", [0, 1])
@pytest.mark.parametrize("primero", [0, 1])
def test_the_candle_of_one_is_not_the_one_of_the_other(primero: int, vela_de: int) -> None:
    """Two credited minutes let the stop of 180 be processed, and both are denied: there is no bound
    until each has its candle, seen step by step or from nothing, and what was settled stays."""
    gone = ((primero, 200), (1 - primero, 210))
    velas = tuple(sorted(((vela_de, 100, 100, 220), (1 - vela_de, 100, 100, 300))))
    mundo = Mundillo(((2, 5, 61),), ((180, 95),), velas, ((0, 130), (1, 131)), desmentidos=gone)
    cuts = {190: True, 205: False, 215: False, 225: False, 299: False, 301: True}
    pasos = paso_a_paso(mundo, list(cuts))
    first = pasos[0].vivo
    for (hasta, bounded), paso in zip(cuts.items(), pasos, strict=True):
        alone = libre(mundo, hasta)
        said = paso.mundos.acotados, alone.acotados, not paso.vivo.bloqueada
        assert said == (bounded,) * 3, f"S48 | at {hasta}: {said}, and not {bounded}"
        assert paso.vivo.fijado[: len(first.fijado)] == first.fijado, (
            f"S48 | at {hasta}: what was settled changed"
        )


def test_a_credit_behind_a_denied_one_let_nothing_on() -> None:
    """Minute 1 is credited when minute 0 is not any more: it is as if nobody had credited it."""
    mundo = Mundillo(
        ((2, 5, 61),), ((180, 95),), (), ((0, 130), (1, 170)), desmentidos=((0, 150), (1, 210))
    )
    (canal,) = mundo.mercado().canales
    assert isinstance(canal, CanalSucesos), "S48 | the channel of the trades"
    said = sin_fuente(canal, at(300), L, V)
    assert said == (at(0),), f"S48 | without a source: {said}"
