"""The live mode (02 §7.2.6, consulta C1; §7.2.12): the settled line booked when known, and the
revision that late evidence opens. Every step books each event once, and what it books, applied
to the ledger, is always the settled line and its corrections."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from kbot.ledger.book import Book, LedgerError
from kbot.ledger.entries import EntryError
from kbot.ledger.events import Correccion
from kbot.sim import vivo
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import (
    Mercado,
    MotorError,
    Plan,
    SalidaPlan,
    TasaFunding,
    ValorMark,
    simular,
)
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import Orden, Posicion
from kbot.sim.vivo import Caso, Paso, avanzar, iniciar
from tests.unit.sim.reglas import admite
from tests.unit.sim.test_motor import TIEMPOS, Q, at, book_, market, plan, position, received


def caso(p: Posicion, pl: Plan) -> Caso:
    return Caso(p, pl, TIEMPOS, Q, 24, "r-p")


def first(p: Posicion, pl: Plan, m: Mercado, until: float) -> Paso:
    try:
        return iniciar(caso(p, pl), m, at(until))
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S24 | el ledger rechaza: {error}") from error


def step(paso: Paso, p: Posicion, pl: Plan, m: Mercado, until: float) -> Paso:
    try:
        return avanzar(paso.vivo, caso(p, pl), m, at(until))
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S24 | el ledger rechaza: {error}") from error


def ledger(p: Posicion, *pasos: Paso) -> Book:
    """What the steps booked, applied in order to the book before the entry."""
    book = p.book
    for paso in pasos:
        for event in paso.eventos:
            book = book_(book, event)
    return book


def balances(book: Book) -> dict:
    return {a: v for a, v in book.balances.items() if v != 0}


def booked(paso: Paso) -> list[str]:
    """The names of what is booked after the step, the entry first."""
    entry = ["entrada"] if paso.vivo.entrada else []
    return entry + ["+".join(name for name, _, _ in f.sucesos) for f in paso.vivo.fijado]


def followed(paso: Paso) -> Book:
    """The book of the settled line at its last booked event, with its corrections."""
    done = [a for a in paso.linea.asentados if a.suceso == "entrada" or a.efecto]
    last = done[len(booked(paso)) - 1].posicion
    assert last is not None, "S24 | each booked event keeps its position"
    book = last.book
    for fix in paso.vivo.correcciones:
        book = book_(book, fix)
    return book


def late(op_: Operacion, released: float) -> Operacion:
    return replace(op_, disponible_en=at(released), t_lib=at(released))


def op(seq: int, tau: float, price: str) -> Operacion:
    return Operacion(at(tau), D(price), seq, at(tau + 2), at(tau + 2))


def short_market(marks=()) -> Mercado:
    """A short of one contract at 100: the stop at 150 crossed at 20, bought back at 160 with
    the book of 21; a later book at 30, left whole."""
    books = [
        received("C1", 0, bid="100", ask="101"),
        received("C2", 21, bid="150", ask="160"),
        received("C3", 30, bid="99", ask="100"),
    ]
    return replace(market([op(1, 20, "150")], books), marks=tuple(marks))


SHORT = plan(contracts=1, stop="150", target=None)


def test_a_line_without_late_data_books_each_event_once_when_known() -> None:
    p, m = position(direction=-1), short_market()
    one = first(p, SHORT, m, 22.5)
    assert booked(one) == ["entrada"], (
        "S24 | at 22.5 the exit has acted (t_x 22.3) but is not known (t_con 22.8)"
    )
    assert one.revision is None and not one.vivo.distinta, (
        f"S24 | nor does the free line know it: there is no difference yet: {one.revision}"
    )
    two = step(one, p, SHORT, m, 30)
    assert two.revision is None, "S24 | nothing late, no revision"
    assert booked(two) == ["entrada", "stop:1"] and two.retenido == D("-60"), (
        "S24 | the exit booked once known, at 160"
    )
    again = step(one, p, SHORT, m, 30)
    assert again == two, "S24 | a step repeated books the same, once"
    three = step(two, p, SHORT, m, 40)
    assert three.eventos == (), "S24 | nothing new: nothing booked"
    assert balances(ledger(p, one, two, three)) == balances(followed(three)), (
        "S24 | the ledger is the line followed"
    )


def test_a_late_liquidation_corrects_the_settled_exit_to_the_worst() -> None:
    mark = ValorMark(at(15), D("199.8"), at(35))  # crossed at 15, released at 35
    p, m = position(direction=-1), short_market([mark])
    one = first(p, SHORT, m, 30)
    assert one.retenido == D("-60"), "S22 | the exit is booked at its t_con"
    assert not one.vivo.bloqueada, "S22 | nothing uncertain yet"
    two = step(one, p, SHORT, m, 40)
    assert two.revision is not None and two.revision.desenlace == "corregida", (
        "S22 | closed in both lines: bounded, and the liquidation is worse"
    )
    fix = two.revision.correccion
    assert isinstance(fix, Correccion) and (fix.revision, fix.base) == (2, 1), (
        "S22 | the revision 2 applied on the original"
    )
    owed = fix.realized_pnl + fix.fees + fix.funding + fix.liquidation_loss
    assert owed == D("40"), "S22 | from -60 to -100: the correction is -40"
    assert fix in two.eventos, "S22 | the step books it"
    book = ledger(p, one, two)
    assert book.res["p"] == D("-100") == two.retenido, "S22 | the worst is what is settled now"
    assert balances(book) == balances(followed(two)), "S22 | the ledger is what is settled"
    assert two.libre.posicion.res == D("-100"), "S22 | and the result of the free line"
    assert not two.vivo.bloqueada, "S22 | a bounded revision blocks nothing"
    three = step(two, p, SHORT, m, 50)
    assert three.revision is None and three.eventos == (), "S22 | once, never again"


def test_a_mark_before_the_exit_counts_with_a_worse_one_after_it_in_its_minute() -> None:
    """The first one liquidates with the funding already paid, and the exit knew it. The worse one
    may go after the exit: alone, it would leave a branch where the exit closes first."""
    pl = plan(contracts=2, stop="250", target=None)
    pl = replace(pl, salidas=(SalidaPlan("cierre", at(200), "tiempo", D(2)),))
    m = replace(
        market([], [received("C1", 0), received("C2", 199)]),
        marks=tuple(
            ValorMark(at(tau), D(value), at(tau + 2))
            for tau, value in ((120, "100"), (185, "197"), (230, "210"))
        ),
        funding=(TasaFunding(at(120), D("-0.01"), at(150)),),
    )
    with admite("S36"):
        s = simular(position(direction=-1), pl, m, TIEMPOS, Q, at(300), 24)
    names = [[p.suceso.id for p in a.partes] for a in s.asentados[1:]]
    assert names == [["funding:20261211T120200000000Z"], ["mark:20261211T120305000000Z"]], (
        f"S36 | the first one liquidates, by itself: {names}"
    )


def test_a_late_mark_before_what_is_settled_only_goes_to_the_free_line() -> None:
    """A short of two is bought back one by one, and a mark from before the first arrives between
    the two. It liquidates everything in the free line; what is settled never takes it."""
    pl = replace(SHORT, aprobada=D(2))
    books = [
        LibroRecibido(Libro(c, (Nivel(D(99), D(50)),), (Nivel(D(ask), D(1)),)), at(came), True)
        for c, came, ask in (("C2", 21, "130"), ("C3", 80, "131"))
    ]
    m = replace(
        short_market([ValorMark(at(15), D("210"), at(35))]),
        libros=(received("C1", 0), *books, received("C4", 90)),
    )
    p = position(direction=-1)
    one = first(p, pl, m, 30)
    assert booked(one) == ["entrada", "stop:1"], f"S38 | {booked(one)}"
    try:
        two = step(one, p, pl, m, 85)
    except MotorError as error:
        raise AssertionError(f"S38 | the settled line took a late mark: {error}") from error
    assert booked(two) == ["entrada", "stop:1", "stop:2"], f"S38 | {booked(two)}"
    assert (two.linea.posicion.res, two.libre.posicion.res) == (D(-63), D(-198)), (
        "S38 | each line with its own end"
    )
    three = step(two, p, pl, m, 100)
    assert three.revision is not None and three.retenido == D(-198), (
        "S38 | and the correction takes one to the other"
    )


def test_a_late_better_line_never_improves_what_is_retained() -> None:
    target = late(op(2, 15, "111"), 160)  # the target crossed at 15, released at 160
    books = [received("C1", 0), received("C2", 141, bid="94.5"), received("C3", 145)]
    p, m = position(), market([op(1, 140, "95"), target], books)
    one = first(p, plan(), m, 150)
    assert one.retenido == D("-11"), "S22 | the stop exit at 94.5 is booked"
    two = step(one, p, plan(), m, 170)
    assert two.revision is not None and two.revision.desenlace == "conservada", (
        "S22 | closed by the target in the new line: better, so nothing changes"
    )
    assert two.revision.correccion is None and two.eventos == (), "S22 | no correction"
    assert two.retenido == D("-11") < two.libre.posicion.res, "S22 | retained, as it was"
    three = step(two, p, plan(), m, 190)
    assert three.revision is None, "S22 | and opens no revision again"
    assert balances(ledger(p, one, two, three)) == balances(followed(three)), (
        "S22 | the ledger keeps the stop exit"
    )


def test_a_late_competitor_without_a_bound_blocks_the_account_until_the_bound() -> None:
    mark = ValorMark(at(15), D("199.8"), at(25))  # liquidates at 15, released at 25
    p, m = position(direction=-1), short_market([mark])
    one = first(p, SHORT, m, 24)
    assert len(booked(one)) == 2, "S22 | the exit is booked at its t_con, 22.8"
    two = step(one, p, SHORT, m, 28)
    assert two.revision is not None and two.revision.desenlace == "sin_cota", (
        "S22 | the exit book C2 is still the last: the two lines consumed it differently"
    )
    assert two.vivo.bloqueada, "S22 | reconciled false: the account takes no risk"
    assert two.revision.correccion is None and two.eventos == (), "S22 | nothing undone"
    three = step(two, p, SHORT, m, 32)
    assert three.revision is not None and three.revision.desenlace == "corregida", (
        "S22 | C3 at 30 leaves C2 behind: the same state, the bound arrives"
    )
    assert not three.vivo.bloqueada, "S22 | and the block ends by itself"
    assert (three.revision.numero, three.vivo.base) == (3, 3), "S22 | revision 3, on 1"
    book = ledger(p, one, two, three)
    assert book.res["p"] == D("-100"), "S22 | the liquidation, worse than the exit at 160"
    assert balances(book) == balances(followed(three)), "S22 | the ledger is what is settled"


def test_late_data_that_change_nothing_open_no_revision() -> None:
    crossing = late(op(2, 19, "151"), 35)  # crosses the stop too, but released after
    p, m = position(direction=-1), short_market()
    m = replace(m, operaciones=(*m.operaciones, crossing))
    one = first(p, SHORT, m, 30)
    two = step(one, p, SHORT, m, 40)
    assert two.revision is None and two.eventos == (), (
        "S22 | the stop triggered at the first release: the late trade changes nothing"
    )


def test_a_component_booked_without_a_bound_opens_its_revision_when_it_does_something_else() -> (
    None
):
    """The target crossed at the first T_k, with δ = 20 s: what is booked without its rate says
    so from the start; the revision opens when the rate makes another branch the worst, still
    without a bound because of the second T_k, and the bound ends it."""
    marks = [ValorMark(at(t), D("100"), at(t + 3)) for t in (60, 120)]
    funding = [TasaFunding(at(60), D("0.001"), at(130)), TasaFunding(at(120), D("0"), at(250))]
    m = market([op(1, 60, "111")], [received("C1", 0)], marks=marks, funding=funding)
    c = replace(caso(position(), plan()), tiempos=replace(TIEMPOS, delta=timedelta(seconds=20)))
    try:
        with admite("S36"):
            one = iniciar(c, m, at(72))
    except TypeError as error:
        raise AssertionError(f"S36 | a branch without a result has no bound: {error}") from error
    assert booked(one) == ["entrada", "objetivo:op:1+funding:20261211T120100000000Z"], (
        "S38 | the target first: the only branch that the missing rate lets book"
    )
    assert one.vivo.bloqueada and one.revision is None, "S39 | no bound, and nothing else to say"
    two = avanzar(one.vivo, c, m, at(137))
    assert two.revision is not None and two.revision.desenlace == "sin_cota", (
        "S39 | the funding paid first is worse, and the second T_k is still missing"
    )
    assert avanzar(two.vivo, c, m, at(140)).revision is None, "S39 | once, while it lasts"
    three = avanzar(two.vivo, c, m, at(260))
    assert three.revision is not None and three.revision.desenlace == "corregida", (
        "S39 | the bound ends the block with its correction"
    )
    assert not three.vivo.bloqueada, "S39 | and the block ends by itself"


def thin(c: str, seconds: float, bid: str) -> LibroRecibido:
    """A book with one contract at its bid."""
    book = received(c, seconds, bid=bid)
    return replace(book, libro=replace(book.libro, bids=(Nivel(D(bid), D(1)),)))


@pytest.mark.parametrize("second", [119.9, 120, 120.3, 121.5])
def test_an_order_is_placed_before_it_executes_wherever_its_group_begins(second: float) -> None:
    """Three contracts out one by one: the second attempt competes with a T_k of 0, and is decided
    before it, at it or after it. Its order waits then for the rest, in both lines."""
    m = market(
        [op(1, 57, "95")],
        [received("C1", 0), thin("C2", 58, "94"), thin("C3", second, "93")],
        marks=[ValorMark(at(120), D(100), at(122))],
        funding=[TasaFunding(at(120), D(0), at(122))],
    )
    p, pl = position(), plan(3)
    two = step(first(p, pl, m, 70), p, pl, m, 125)
    assert len(booked(two)) == 3, f"S38 | the exit, and what competes with T_k: {booked(two)}"
    waits = Orden("s1", "stop", "pendiente", D(95), at(second + 0.2), 2, D(1))
    for line in (two.linea, two.libre):
        assert line.posicion.ordenes == (waits,), f"S38 | its order: {line.posicion.ordenes}"
    assert not two.vivo.distinta and not two.vivo.bloqueada, "S38 | the two lines are the same"


@pytest.mark.parametrize("what", ["another residual state", "another wait"])
def test_the_same_effects_are_not_the_same_with(what: str, monkeypatch) -> None:
    p, m = position(), market([op(1, 20, "95")])
    one = first(p, plan(), m, 60)
    assert not one.vivo.distinta and not one.vivo.bloqueada, "S38 | the same"
    if what == "another wait":
        original = vivo.mundos

        def waiting(*args):
            found = original(*args)
            world = found.mundos[0]
            line = replace(world.linea, suspenso="another")
            return replace(found, mundos=(replace(world, linea=line),))

        monkeypatch.setattr(vivo, "mundos", waiting)
    else:
        monkeypatch.setattr(vivo, "corregible", lambda *args: False)
    two = step(one, p, plan(), m, 61)
    assert two.vivo.distinta and two.vivo.bloqueada, f"S38 | {what}: it is not the same"
