"""The live mode (02 §7.2.6, consulta C1): the main line booked when known, and the revision a
late competitor opens. Every step books each event once, and what it books, applied to the
ledger, is always the line it follows."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

from kbot.ledger.book import Book, LedgerError
from kbot.ledger.entries import EntryError
from kbot.ledger.events import Correccion
from kbot.sim.motor import Mercado, Plan, ValorMark
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import Posicion
from kbot.sim.vivo import Paso, avanzar, iniciar
from tests.unit.sim.test_motor import TIEMPOS, Q, at, book_, market, plan, position, received


def first(p: Posicion, pl: Plan, m: Mercado, until: float) -> Paso:
    try:
        return iniciar(p, pl, m, TIEMPOS, Q, at(until), 24)
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S24 | el ledger rechaza: {error}") from error


def step(paso: Paso, p: Posicion, pl: Plan, m: Mercado, until: float) -> Paso:
    try:
        return avanzar(paso.vivo, p, pl, m, TIEMPOS, Q, at(until), 24, "r-p")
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


def followed(paso: Paso) -> Book:
    """The book of the line followed, at its last booked event."""
    vivo = paso.vivo
    last = vivo.linea.asentados[vivo.asentados - 1].posicion
    assert last is not None, "S24 | each booked event keeps its position"
    return last.book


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
    assert [a.suceso for a in one.vivo.linea.asentados[: one.vivo.asentados]] == ["entrada"], (
        "S24 | at 22.5 the exit has acted (t_x 22.3) but is not known (t_con 22.8)"
    )
    two = step(one, p, SHORT, m, 30)
    assert two.revision is None, "S24 | nothing late, no revision"
    assert two.vivo.asentados == 2 and two.vivo.linea.posicion.res == D("-60"), (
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
    assert one.vivo.linea.posicion.res == D("-60"), "S22 | the exit is booked at its t_con"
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
    assert book.res["p"] == D("-100"), "S22 | the worst is what is settled now"
    assert balances(book) == balances(followed(two)), "S22 | the ledger is the new line"
    assert not two.vivo.bloqueada, "S22 | a bounded revision blocks nothing"
    three = step(two, p, SHORT, m, 50)
    assert three.revision is None and three.eventos == (), "S22 | once, never again"


def test_a_late_better_line_never_improves_what_is_retained() -> None:
    target = late(op(2, 15, "111"), 160)  # the target crossed at 15, released at 160
    books = [received("C1", 0), received("C2", 141, bid="94.5"), received("C3", 145)]
    p, m = position(), market([op(1, 140, "95"), target], books)
    one = first(p, plan(), m, 150)
    assert one.vivo.linea.posicion.res == D("-11"), "S22 | the stop exit at 94.5 is booked"
    two = step(one, p, plan(), m, 170)
    assert two.revision is not None and two.revision.desenlace == "conservada", (
        "S22 | closed by the target in the new line: better, so nothing changes"
    )
    assert two.revision.correccion is None and two.eventos == (), "S22 | no correction"
    assert target in two.vivo.excluidos, "S22 | the late trade is left out for good"
    three = step(two, p, plan(), m, 190)
    assert three.revision is None, "S22 | and opens no revision again"
    assert balances(ledger(p, one, two, three)) == balances(followed(three)), (
        "S22 | the ledger keeps the stop exit"
    )


def test_a_late_competitor_without_a_bound_blocks_the_account_until_the_bound() -> None:
    mark = ValorMark(at(15), D("199.8"), at(25))  # liquidates at 15, released at 25
    p, m = position(direction=-1), short_market([mark])
    one = first(p, SHORT, m, 24)
    assert one.vivo.asentados == 2, "S22 | the exit is booked at its t_con, 22.8"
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
    assert balances(book) == balances(followed(three)), "S22 | the ledger is the new line"


def test_late_data_that_change_nothing_open_no_revision() -> None:
    crossing = late(op(2, 19, "151"), 35)  # crosses the stop too, but released after
    p, m = position(direction=-1), short_market()
    m = replace(m, operaciones=(*m.operaciones, crossing))
    one = first(p, SHORT, m, 30)
    two = step(one, p, SHORT, m, 40)
    assert two.revision is None and two.eventos == (), (
        "S22 | the stop triggered at the first release: the late trade changes nothing"
    )
