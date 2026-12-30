"""What each end of a life did, as the accounts of Kraken take it (02 §7.12.4 and §7.12.5; KS2 and
KS8). The lives are of the engine in memory; T0 is on the hour, as the fundings of Kraken."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction as F

import pytest

from kbot.capa.cierre import Camino, caminos
from kbot.capa.contraste_plaza import Ejecucion, Recorrido, _visto, ns, recorrido
from kbot.kraken.cuentas import HORA, Cambio, Cobro, SinMedir, Tasa, financiacion
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import Mercado, TasaFunding, ValorMark
from kbot.sim.vivo import Paso, iniciar
from tests.unit.sim.test_motor import TIEMPOS, at, market, op, plan, position, received
from tests.unit.sim.test_vivo import SHORT, caso, first, short_market, step

pytestmark = pytest.mark.regla("KS8")
OPEN = 3_600


def hour_market(ops, marks=((OPEN, "100"),), books=None, rate: str = "0.001") -> Mercado:
    """An hour of books, and a funding at its end."""
    values = [ValorMark(at(t), D(v), at(t + 3)) for t, v in marks]
    proofs = [at(s) for s in range(OPEN + 301)]
    funding = [TasaFunding(at(OPEN), D(rate), at(OPEN + 5))]
    return market(ops, books, proofs, values, funding)


def played(m: Mercado, contracts: int = 2, until: float = OPEN + 200, **more: str) -> Paso:
    return iniciar(caso(position(), plan(contracts=contracts, **more)), m, at(until))


def booked(paso: Paso, visto: int | None = None) -> Recorrido:
    line = paso.linea
    return recorrido(
        line.asentados[0], Camino(None, line.asentados[1:], line.posicion, None), visto
    )


def says(rule: str, what: str, found: object, want: object) -> None:
    if found != want:
        raise AssertionError(f"{rule} | {what}: {found}, and not {want}")


def test_a_payment_and_the_target_are_what_the_ledger_did() -> None:
    paso = played(hour_market([op(1, OPEN + 30, "111")]))
    path = booked(paso)
    start, end = (ns(paso.linea.asentados[i].t_eco) for i in (0, -1))
    paid = ns(at(OPEN))
    says("KS2", "its changes", path.cambios, (Cambio(start, 2), Cambio(end, 0)))
    says("KS2", "its payment", path.cobros, (Cobro(paid, 2, D("0.001"), D("100"), D("0.200")),))
    states = [(s.instante, s.contratos, s.nocional, s.margen) for s in path.estados]
    want = [(start, 2, 200, 200), (paid, 2, 200, D("199.8")), (end, 0, 0, 0)]
    says("KS8", "its states", states, want)
    says("KS8", "nobody liquidated it", path.liquidada, None)
    rates = {h: Tasa(h, D("0.001"), D("0.1")) for h in (paid - HORA, paid)}
    funding = financiacion(1, D(1), path.cambios, path.cobros, rates)
    exact = F(2, 10) * F(end - start, HORA)
    says("KS2", "what Kraken charges", sum(h.exacto for h in funding.horas), exact)
    says("KS2", "the difference", funding.diferencia, F(2, 10) - exact)


def test_a_branch_never_goes_back() -> None:
    """Its order is the one that it supposes: a close that would be before the payment that goes
    first in it is at the instant of the payment."""
    paso = played(hour_market([op(1, OPEN + 30, "111")]))
    line = paso.linea
    *rest, last = line.asentados
    *before, part = last.partes
    early = replace(part, suceso=replace(part.suceso, instante=at(OPEN - 5)))
    path = Camino(None, (*rest[1:], replace(last, partes=(*before, early))), line.posicion, None)
    states = recorrido(line.asentados[0], path).estados
    says("KS8", "its end", (states[-1].instante, states[-1].contratos), (ns(at(OPEN)), 0))


def test_each_partial_close_is_a_state() -> None:
    """The book has one contract for the stop, and the next one the other two."""

    def book(name: str, seconds: float, quantity: str) -> LibroRecibido:
        sides = (Nivel(D("94"), D(quantity)),), (Nivel(D("100"), D("50")),)
        return LibroRecibido(Libro(name, *sides), at(seconds), True)

    books = [received("C1", 0), book("C2", 20.5, "1"), book("C3", 30, "50")]
    path = booked(played(hour_market([op(1, 20, "94")], books=books), contracts=3))
    says("KS2", "its contracts", [c.contratos for c in path.cambios], [3, 2, 0])
    says("KS8", "their notional", [s.nocional for s in path.estados], [300, 200, 0])
    at_ = [s.instante for s in path.estados]
    says("KS8", "in order, each at its own", at_, sorted(set(at_)))


def test_a_liquidation_says_when() -> None:
    m = short_market([ValorMark(at(15), D("199.8"), at(18))])
    path = booked(first(position(direction=-1), SHORT, m, 60))
    says("KS8", "its instant", path.liquidada, ns(at(15)))
    says("KS8", "its last state", path.estados[-1].instante, ns(at(15)))


def test_each_end_has_its_own_states() -> None:
    """The exit at 160, and a mark that comes late and had liquidated it before."""
    p, m = position(direction=-1), short_market([ValorMark(at(15), D("199.8"), at(25))])
    paso = first(p, SHORT, m, 24)
    two = step(paso, p, SHORT, m, 28)
    found = [recorrido(two.linea.asentados[0], c) for c in caminos(two)]
    says("KS8", "one of each", {f.liquidada for f in found}, {None, ns(at(15))})


def test_an_end_that_cannot_be_followed_is_not_measured() -> None:
    marks = [ValorMark(at(t), D("100"), at(t + 3)) for t in (60, 120)]
    funding = [TasaFunding(at(60), D("0.001"), at(130)), TasaFunding(at(120), D("0"), at(250))]
    m = market([op(1, 60, "111")], [received("C1", 0)], marks=marks, funding=funding)
    c = replace(caso(position(), plan()), tiempos=replace(TIEMPOS, delta=timedelta(seconds=20)))
    paso = iniciar(c, m, at(72))
    entry, reasons = paso.linea.asentados[0], []
    for path in caminos(paso):
        try:
            recorrido(entry, path)
        except SinMedir as why:
            reasons.append(str(why))
    says("KS8", "the branch without its rate", reasons, ["uno de sus finales no se puede rehacer"])


def test_an_open_life_ends_where_it_is_looked_at() -> None:
    paso = played(hour_market([]), until=OPEN + 60)
    with pytest.raises(SinMedir):
        booked(paso)
    paid = ns(at(OPEN))
    for seen, contracts, payments in ((paid - 1, [2, 0], 0), (paid, [2, 2, 0], 1),
                                      (paid + 5, [2, 2, 0], 1)):  # fmt: skip
        path = booked(paso, seen)
        says("KS8", f"{seen}: its states", [s.contratos for s in path.estados], contracts)
        says("KS8", f"{seen}: its payments", len(path.cobros), payments)
        says("KS8", f"{seen}: its end", path.estados[-1].instante, seen)


def test_an_end_after_what_is_looked_at_has_not_come() -> None:
    m = short_market([ValorMark(at(15), D("199.8"), at(18))])
    paso = first(position(direction=-1), SHORT, m, 60)
    cut = ns(at(14))
    path = booked(paso, cut)
    says(
        "KS8", "nobody liquidated it yet", (path.liquidada, path.estados[-1].instante), (None, cut)
    )
    path = booked(paso, ns(at(16)))
    says("KS8", "and now yes", (path.liquidada, path.estados[-1].instante), (ns(at(15)),) * 2)


def test_an_open_life_is_looked_at_while_there_are_rates() -> None:
    start = ns(at(0))
    rates = {start + i * HORA: Tasa(start + i * HORA, D(0), D(0)) for i in (0, 1, 3)}
    late = at(30_000)
    says("KS8", "what was processed", _visto(at(5_000), late, at(10), rates), ns(at(5_000)))
    says("KS8", "the hour without a rate", _visto(late, late, at(10), rates), start + 2 * HORA)
    says("KS8", "the minute that nobody judged", _visto(late, at(60), at(10), rates), ns(at(120)))
    for processed, judged, given in (
        (None, late, rates), (at(10), late, rates), (late, late, {}), (late, None, rates)
    ):  # fmt: skip
        with pytest.raises(SinMedir, match="con qué mirarla"):
            _visto(processed, judged, at(10), given)


@pytest.mark.parametrize(
    ("buys", "prices", "far"),
    [
        (True, ["100", "101"], False),
        (True, ["100", "101.01"], True),
        (False, ["99", "98.01"], False),
        (False, ["99", "98"], True),
    ],
)
def test_an_execution_is_far_beyond_one_per_cent(buys: bool, prices: list[str], far: bool) -> None:
    levels = tuple((D(p), 1) for p in prices)
    done = Ejecucion(at(0), buys, D("99"), D("100"), levels)
    says("KS4", "far", done.lejos, far)
    says("KS4", "without its book", replace(done, bid=None, ask=None).lejos, None)
