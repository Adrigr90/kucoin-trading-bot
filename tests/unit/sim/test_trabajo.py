"""The limit of work of a result (02 §7.2.12, point 13; S46). It is counted in events played, and
it reaches the branches inside the worlds. Tried with every limit from 1 to what the whole result
needs: either the result is the whole one, or nothing of a part of it is used."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from typing import ClassVar

import pytest

from kbot.sim import alternativas, motor, ramas, vivo
from kbot.sim.alternativas import Mundos, mundos
from kbot.sim.clasificador import Criterio
from kbot.sim.motor import Mercado, MotorError, TasaFunding, ValorMark, simular
from kbot.sim.resultado import evaluar
from kbot.sim.trabajo import B_TRABAJO, Agotados, SinTrabajo, Trabajo
from kbot.sim.vivo import Caso, Paso, Vivo, avanzar, clasificar, iniciar, retomar
from tests.unit.sim.reglas import admite
from tests.unit.sim.test_alternativas import discrepant
from tests.unit.sim.test_motor import TIEMPOS, Q, at, market, op, plan, position, received
from tests.unit.sim.test_resultado import minute, series
from tests.unit.sim.test_testigos import CIERRE, LATE

simular, mundos, iniciar, avanzar, retomar = (
    admite("S46")(f) for f in (simular, mundos, iniciar, avanzar, retomar)
)

# The stop crossed in the minute of a T_k (a component of two events), with the target in doubt
# in the first minute: worlds with branches inside.
MARKET = market(
    [op(1, 10, "96"), op(4, 118.5, "95")],
    [received("C1", 0), received("C2", 119.5, bid="94.5"), received("C3", 190)],
    marks=[ValorMark(at(120), D(100), at(122))],
    funding=[TasaFunding(at(120), D(".005"), at(122))],
)
SERIES = series({minute(0): discrepant(maximos=("101", "111"))})
BOOKS = dict.fromkeys(("C1", "C2", "C3"), "valida")
STEPS = (30, 100, 121, 126, 200, 300)


class Contado(Trabajo):
    """One that tells how many it did."""

    todos: ClassVar[list[Contado]] = []

    def __post_init__(self) -> None:
        super().__post_init__()
        Contado.todos.append(self)


def result(limit: int) -> Mundos | None:
    """The worlds with that limit; None if there is no result at all."""
    try:
        return mundos(position(), plan(), MARKET, TIEMPOS, Q, at(300), 24, SERIES, limit)
    except SinTrabajo:
        return None


def ends(found: Mundos) -> list:
    return [(w.versiones, w.linea.posicion, w.linea.asentados) for w in found.mundos]


def needs(monkeypatch: pytest.MonkeyPatch, compute) -> int:
    """The least limit that is enough for all that ``compute`` works out."""
    Contado.todos = []
    monkeypatch.setattr(alternativas, "Trabajo", Contado)
    compute()
    monkeypatch.setattr(alternativas, "Trabajo", Trabajo)
    return max(t.hecho for t in Contado.todos)


def test_with_less_work_there_is_no_bound_and_nothing_of_a_part() -> None:
    whole = result(B_TRABAJO)
    assert whole is not None and whole.acotados and whole.rango == (D(20), D(-12)), "S46 | whole"
    kinds = []
    for limit in range(1, 2000):
        found = result(limit)
        if found is None:
            kinds.append("nothing")
            continue
        if found.acotados:
            assert ends(found) == ends(whole), f"S46 | {limit}: bounded, and not the whole one"
            kinds.append("whole")
            break
        kinds.append("observed")
        assert len(found.mundos) == 1 and ends(found) == ends(whole)[:1], (
            f"S46 | {limit}: only the observed one, complete"
        )
        assert found.falta == f"more than {limit} events played", f"S46 | {limit}: {found.falta}"
        w = found.peor
        ev = evaluar(
            w.linea, plan(), TIEMPOS, True, at(300), SERIES, BOOKS, w.mercado, mundos=found
        )
        assert ev.criterios.f2v is Criterio.FALLA and ev.rango is None, f"S46 | {limit}: a range"
    order = sorted(set(kinds), key=("nothing", "observed", "whole").index)
    assert order == ["nothing", "observed", "whole"], f"S46 | each happens: {order}"
    assert kinds == sorted(kinds, key=order.index), "S46 | more work never gives less"


def test_the_branches_inside_the_worlds_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every event of every branch of every component of each world is in the count."""
    original, played = motor.resolver, []

    def counted(*args):
        res = original(*args)
        played.append(sum(len(r.orden) for r in res.ramas or ()))
        return res

    monkeypatch.setattr(motor, "resolver", counted)
    total = needs(monkeypatch, lambda: result(B_TRABAJO))
    monkeypatch.setattr(motor, "resolver", lambda *args: original(*args[:-1]))
    without = needs(monkeypatch, lambda: result(B_TRABAJO))
    assert len(played) > 1 and total - without == sum(played) > 0, (
        f"S46 | {total} in all, {without} without the branches, which are {played}"
    )


@pytest.mark.parametrize("n", [0, 1, 4])
def test_what_comes_by_itself_counts_too(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    """Two for each event that competes with none, played to see what it does and booked, and one
    for the target, when it becomes active."""
    tks = [60 * k for k in range(1, n + 1)]
    m = market(
        marks=[ValorMark(at(t), D(100), at(t + 2)) for t in tks],
        funding=[TasaFunding(at(t), D(".001"), at(t + 2)) for t in tks],
    )
    got = needs(
        monkeypatch, lambda: mundos(position(), plan(), m, TIEMPOS, Q, at(300), 24, series(), 500)
    )
    assert got == 2 * n + 1, f"S46 | {n} fundings: {got}"


def test_the_count_is_the_same_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = {needs(monkeypatch, lambda: result(B_TRABAJO)) for _ in range(3)}
    assert len(counts) == 1, f"S46 | {counts}"


def test_a_limit_is_at_least_one() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Trabajo(0)


def live(limit: int) -> tuple[list[Paso | None], int]:
    """The steps with that limit (None: a step refused, and nothing of it is kept), and how many
    were compared with the free line."""
    case = Caso(position(), plan(), TIEMPOS, Q, 24, "r-p", limit)
    vivo, out, compared = None, [], 0
    for t in STEPS:
        now = MARKET.conocido(at(t))
        try:
            paso = (
                iniciar(case, now, at(t), SERIES)
                if vivo is None
                else avanzar(vivo, case, now, at(t), SERIES)
            )
        except SinTrabajo:
            out.append(None)
            continue
        vivo = paso.vivo
        compared += paso.mundos.falta is None or "events played" not in paso.mundos.falta
        out.append(paso)
    return out, compared


def test_in_live_mode_what_is_booked_does_not_depend_on_the_worlds() -> None:
    """With little work: a step books whole groups of the settled line, the same as with all of
    it, or nothing; without the comparison, the account is blocked and nothing is corrected."""
    whole, _ = live(B_TRABAJO)
    assert not whole[-1].vivo.bloqueada, "S46 | with all the work, there is a bound"
    settled = [f for p in whole for a in p.asentados for f in a.eventos]
    seen = set()
    for limit in (*range(1, 40, 3), 60, 100, 1000):
        steps, compared = live(limit)
        seen.add((None in steps, compared == len(STEPS)))
        events = [e for p in steps if p is not None for a in p.asentados for e in a.eventos]
        assert [e.key for e in events] == [e.key for e in settled][: len(events)], (
            f"S46 | {limit}: a group half booked, or another"
        )
        for paso in steps:
            if paso is None or "events played" not in (paso.mundos.falta or ""):
                continue
            assert paso.vivo.bloqueada, f"S46 | {limit}: without the comparison, no risk"
            assert paso.revision is None or paso.revision.correccion is None, f"S46 | {limit}"
            assert not paso.mundos.acotados and len(paso.mundos.mundos) == 1, f"S46 | {limit}"
    assert (True, False) in seen and (False, False) in seen and (False, True) in seen, (
        f"S46 | a step refused, one not compared and all of them: {seen}"
    )


@pytest.mark.parametrize("bloqueada", [True, False])
def test_without_work_what_was_known_of_the_difference_stays(bloqueada: bool) -> None:
    """The free line runs out of work after the step that found it different: the difference is
    not forgotten, and with enough again it is compared as if nothing had happened."""
    case = Caso(position(), plan(), TIEMPOS, Q, 24, "r-p")
    one = iniciar(case, MARKET.conocido(at(200)), at(200), SERIES)
    other = replace(one.vivo, distinta=True, bloqueada=bloqueada)
    now = MARKET.conocido(at(300))
    for least in range(1, 500):
        try:
            two = avanzar(other, replace(case, b_trabajo=least), now, at(300), SERIES)
            break
        except SinTrabajo:
            continue
    assert two.libre is two.linea, "S46 | the free line had no work"
    assert two.vivo.distinta and two.vivo.bloqueada and two.revision is None, "S46 | kept"
    assert two.vivo.fijado == avanzar(other, case, now, at(300), SERIES).vivo.fijado, "S46 | same"
    three = avanzar(two.vivo, case, MARKET.conocido(at(310)), at(310), SERIES)
    assert not three.vivo.bloqueada and not three.vivo.distinta, "S46 | and with work, the bound"
    judged = clasificar(two, case, SERIES, BOOKS)
    assert judged.rango is None and judged.criterios.f2v is Criterio.FALLA, "S46 | no range"


# -- What is booked is played again at each step, and it is paid too (F5E2C-09) ------------------


@pytest.fixture
def aplicados(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many events and memories are really applied to a position."""
    original, count = ramas.aplicar_suceso, [0]

    def counted(posicion, suceso):
        count[0] += 1
        return original(posicion, suceso)

    monkeypatch.setattr(ramas, "aplicar_suceso", counted)
    monkeypatch.setattr(motor, "aplicar_suceso", counted)
    return count


def test_what_a_line_takes_and_leaves_out_counts_too(aplicados: list[int]) -> None:
    """The stop of 10 waits for the book of 140. The target is crossed at 90, already cancelled:
    the line looks at it, and nothing is played."""
    books = [received("C1", 0), received("C2", 140, bid="94.5")]
    proofs = [at(s) for s in range(301) if not 5 < s < 140]

    def left(*more) -> int:
        aplicados[0], work = 0, Trabajo(B_TRABAJO)
        m = market([op(1, 10, "95"), *more], books, proofs)
        line = simular(position(), plan(), m, TIEMPOS, Q, at(300), 24, trabajo=work)
        assert line.posicion.cerrada, "S46 | it goes out on the book of 140"
        return work.hecho - aplicados[0]

    alone, more = left(), left(op(2, 90, "111"))
    assert more == alone + 1, f"S46 | paid and not played: {alone} without it, {more} with it"


def fundings(n: int, rate: str) -> Mercado:
    tks = [60 * k for k in range(1, n + 1)]
    return market(
        marks=[ValorMark(at(t), D(100), at(t + 2)) for t in tks],
        funding=[TasaFunding(at(t), D(rate), at(t + 2)) for t in tks],
    )


# The stop and a T_k that compete, booked together, with the memories of the exit before them.
JUNTOS = replace(MARKET, operaciones=MARKET.operaciones[1:])
PREFIJOS = {
    "a funding of 0": (fundings(1, "0"), 80),
    "4 fundings of 0": (fundings(4, "0"), 260),
    "20 fundings of 0": (fundings(20, "0"), 1220),
    "20 fundings": (fundings(20, ".001"), 1220),
    "a component and its memories": (JUNTOS, 300),
}


@pytest.mark.parametrize("name", PREFIJOS)
def test_what_is_booked_already_is_paid_when_it_is_played_again(
    name: str, aplicados: list[int]
) -> None:
    m, end = PREFIJOS[name]
    args = position(), plan(), m, TIEMPOS, Q, at(end), 24
    first = simular(*args)
    booked = tuple(a.fijado() for a in first.asentados[1:] if a.efecto)
    if "component" in name:
        assert any(len(f.sucesos) > 1 for f in booked), "S46 | there is a component"
    aplicados[0] = 0
    enough = Trabajo(B_TRABAJO)
    again = simular(*args, fijado=booked, trabajo=enough)
    assert again.posicion == first.posicion, "S46 | the same"
    assert enough.hecho == aplicados[0] >= 2 * sum(len(f.sucesos) for f in booked), (
        f"S46 | {name}: {aplicados[0]} applied, {enough.hecho} paid"
    )
    for limit in range(1, enough.hecho):
        aplicados[0] = 0
        with pytest.raises(SinTrabajo):
            simular(*args, fijado=booked, trabajo=Trabajo(limit))
        assert aplicados[0] <= limit, f"S46 | {name}, {limit}: {aplicados[0]} done before paying"
    simular(*args, fijado=booked, trabajo=Trabajo(enough.hecho))


def _retomado(v: Vivo, case: Caso, now: Mercado) -> Vivo:
    return retomar(
        case,
        now,
        v.hasta,
        v.entrada,
        v.fijado,
        v.correcciones,
        v.revision,
        v.base,
        v.corregidos,
        distinta=v.distinta,
        bloqueada=v.bloqueada,
    )


@pytest.mark.parametrize("name", PREFIJOS)
def test_in_live_mode_too_and_what_a_step_can_do_can_be_resumed(
    name: str, aplicados: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settled line and the free one, each with its count. A limit that was enough for a step
    is enough to resume it, and a step that is refused leaves nothing."""
    m, end = PREFIJOS[name]
    whole = Caso(position(), plan(), TIEMPOS, Q, 24, "r-p")
    half = iniciar(whole, m.conocido(at(end * 2 // 3)), at(end * 2 // 3), series()).vivo
    now = m.conocido(at(end))
    monkeypatch.setattr(alternativas, "Trabajo", Contado)
    monkeypatch.setattr(vivo, "Trabajo", Contado)
    kinds = set()
    for limit in range(1, 200):
        case = replace(whole, b_trabajo=limit)
        aplicados[0], Contado.todos = 0, []
        try:
            step = avanzar(half, case, now, at(end), series())
        except SinTrabajo:
            assert len(Contado.todos) == 1, f"S46 | {name}, {limit}: the free line was begun"
            assert aplicados[0] <= limit, f"S46 | {name}, {limit}: done before it was paid"
            kinds.add("refused")
            continue
        assert len(Contado.todos) == 2, f"S46 | {name}, {limit}: one count for each line"
        assert aplicados[0] <= sum(min(t.hecho, limit) for t in Contado.todos), f"S46 | {limit}"
        short = "events played" in (step.mundos.falta or "")
        kinds.add("settled" if short else "compared")
        assert _retomado(step.vivo, case, now) == step.vivo, f"S40 | {name}, {limit}: resumed"
        if not short:
            break
    assert "compared" in kinds and "refused" in kinds, f"S46 | {name}: {kinds}"


# -- A difference that is known is not forgotten when it is resumed (F5E2C-10) -------------------

CONSERVADA = (market((LATE, op(2, 11, 13)), [received("C1", 0), received("C2", 40)]), 60)
CORREGIDA = (
    market(
        [op(1, 10, "100")],
        [received("C1", 0), received("C2", 40)],
        marks=[ValorMark(at(10), D(100), at(12)), ValorMark(at(19), D(94), at(60))],
        funding=[TasaFunding(at(10), D(".975"), at(12))],
    ),
    65,
)


def _sigue_igual(state: Vivo, other: Vivo, case: Caso, m: Mercado, label: str) -> None:
    """With work again, both go on the same way: the same revisions and the same events."""
    for t in (80, 95, 140):
        a = avanzar(state, case, m.conocido(at(t)), at(t))
        b = avanzar(other, case, m.conocido(at(t)), at(t))
        assert (a.vivo, a.revision, a.eventos) == (b.vivo, b.revision, b.eventos), (
            f"S40 | {label}, {t}: it goes on another way"
        )
        state, other = a.vivo, b.vivo
    assert state.distinta and not state.bloqueada, f"S40 | {label}: compared again"


def _diferente(desenlace: str) -> tuple[Caso, Mercado, Vivo]:
    """After a step that opened that revision."""
    m, seen = CONSERVADA if desenlace == "conservada" else CORREGIDA
    case = Caso(position(), CIERRE, TIEMPOS, Q, 24, "r-p")
    one = iniciar(case, m.conocido(at(30)), at(30))
    two = avanzar(one.vivo, case, m.conocido(at(seen)), at(seen))
    assert two.revision is not None and two.revision.desenlace == desenlace, "S40 | the revision"
    assert two.vivo.distinta and not two.vivo.bloqueada, "S40 | known, and with a bound"
    return case, m, two.vivo


@pytest.mark.parametrize("desenlace", ["conservada", "corregida"])
def test_resumed_without_work_the_difference_is_still_there(
    desenlace: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The free line runs out, and the process starts again before there is work for it."""
    case, m, two = _diferente(desenlace)
    now, whole = m.conocido(at(70)), vivo.mundos
    monkeypatch.setattr(vivo, "mundos", lambda *args: whole(*args[:-1], 1))
    three = avanzar(two, case, now, at(70))
    assert "events played" in (three.mundos.falta or ""), "S40 | without work"
    assert three.vivo.distinta and three.vivo.bloqueada and three.revision is None, "S40 | kept"
    again = _retomado(three.vivo, case, now)
    assert again == three.vivo, "S40 | resumed, it is not the same"
    monkeypatch.setattr(vivo, "mundos", whole)
    assert _retomado(three.vivo, case, now) == three.vivo, "S40 | nor with work again"
    _sigue_igual(three.vivo, again, case, m, desenlace)


def test_what_is_resumed_is_played_again_with_the_data_there_was() -> None:
    """With another rate for a funding that is booked, nothing is resumed: the owner looks at it."""
    case, m, two = _diferente("corregida")
    assert _retomado(two, case, m.conocido(two.hasta)) == two, "S40 | with the same data"
    other = replace(m, funding=(TasaFunding(at(10), D(".5"), at(12)),))
    with pytest.raises(MotorError, match="does not come back"):
        _retomado(two, case, other.conocido(two.hasta))
        raise AssertionError("S40 | resumed with other data")


def test_with_each_limit_what_is_resumed_is_what_there_was() -> None:
    case, m, two = _diferente("corregida")
    now, tried = m.conocido(at(70)), 0
    for limit in range(1, 200):
        small = replace(case, b_trabajo=limit)
        try:
            three = avanzar(two, small, now, at(70))
        except SinTrabajo:
            continue
        for how in (small, case):  # with the same limit, or after giving it more
            again = _retomado(three.vivo, how, now)
            assert again == three.vivo, f"S40 | {limit}: resumed, it is not the same"
            _sigue_igual(three.vivo, again, case, m, str(limit))
        if "events played" not in (three.mundos.falta or ""):
            break
        tried += 1
        assert three.vivo.distinta and three.vivo.bloqueada, f"S40 | {limit}: known, no bound"
    assert tried, "S40 | some limit settles, and does not compare"


# -- The worlds that did not fit wait (§7.7.5) ----------------------------------------------------


def test_each_time_in_a_row_doubles_the_wait_up_to_five_minutes() -> None:
    said, waits, now = None, [], 0
    for _ in range(9):
        said = Agotados.otra(said, at(now))
        wait = next((s for s in range(1, 1000) if not said.esperan(at(now + s))), 1000)
        assert said.esperan(at(now + wait - 0.001)), "S46 | tried before its time"
        waits.append(wait)
        now += wait + 3  # the batch that tries again comes later than it could
    assert waits == [10, 20, 40, 80, 160, 300, 300, 300, 300], f"S46 | {waits}"
    assert said == Agotados(9, at(now - 303)), f"S46 | {said}"
    many = Agotados(10**9, at(0))
    assert many.esperan(at(299)) and not many.esperan(at(300)), "S46 | and no more than that"


APLAZADOS = {name: (m, plan(), end) for name, (m, end) in PREFIJOS.items()} | {
    "the target in doubt": (MARKET, plan(), 300),
    "conservada": (CONSERVADA[0], CIERRE, 120),
    "corregida": (CORREGIDA[0], CIERRE, 140),
}


@pytest.mark.parametrize("name", APLAZADOS)
def test_worlds_that_wait_delay_nothing_of_what_is_settled(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With any of the steps in between without its worlds: the same is booked, at the same step,
    and the last one, that works them out, leaves what there would be."""
    m, pl, end = APLAZADOS[name]
    case, until = Caso(position(), pl, TIEMPOS, Q, 24, "r-p"), [end * k / 6 for k in range(1, 7)]
    whole, worked = vivo.mundos, []

    def counted(*args):
        worked.append(1)
        return whole(*args)

    monkeypatch.setattr(vivo, "mundos", counted)

    def run(waits: set[int]) -> list[Paso]:
        steps = [iniciar(case, m.conocido(at(until[0])), at(until[0]), series())]
        for k, t in enumerate(until[1:], 1):
            before, done = steps[-1].vivo, len(worked)
            step = avanzar(before, case, m.conocido(at(t)), at(t), series(), aplazar=k in waits)
            assert step.alcance == ("aplazados" if k in waits else "completos"), "S46 | it says so"
            if k in waits:
                assert len(worked) == done, "S46 | they are not worked out"
                assert step.vivo.bloqueada and step.revision is None, "S46 | the account waits"
                kept = (before.correcciones, before.revision, before.distinta, before.corregidos)
                state = step.vivo
                assert kept == (
                    *(state.correcciones, state.revision),
                    *(state.distinta, state.corregidos),
                ), "S46 | what was known stays"
            assert _retomado(step.vivo, case, m.conocido(at(t))) == step.vivo, "S46 | resumed"
            steps.append(step)
        return steps

    want = run(set())
    opened = [s.revision.desenlace for s in want[1:5] if s.revision is not None]
    assert opened == [name] * (name in ("conservada", "corregida")), f"S46 | {name}: {opened}"
    for mask in range(1, 16):
        got = run({k + 1 for k in range(4) if mask >> k & 1})
        for one, other in zip(want, got, strict=True):
            assert one.asentados == other.asentados, f"S46 | {name}, {mask}: booked another way"
        a, b = want[-1], got[-1]
        assert (a.retenido, a.vivo.bloqueada, a.mundos) == (
            *(b.retenido, b.vivo.bloqueada),
            b.mundos,
        ), f"S46 | {name}, {mask}: it ends in another way"


def test_a_step_without_enough_work_says_so() -> None:
    m, end = PREFIJOS["a component and its memories"]
    case = Caso(position(), plan(), TIEMPOS, Q, 24, "r-p")
    half = iniciar(case, m.conocido(at(end / 2)), at(end / 2), series()).vivo
    seen = set()
    for limit in range(1, 200):
        try:
            step = avanzar(half, replace(case, b_trabajo=limit), m.conocido(at(end)), at(end))
        except SinTrabajo:
            continue
        short = step.mundos.falta == f"more than {limit} events played"
        assert step.alcance == ("agotados" if short else "completos"), f"S46 | {step.alcance}"
        seen.add(step.alcance)
    assert seen == {"agotados", "completos"}, f"S46 | {seen}"
