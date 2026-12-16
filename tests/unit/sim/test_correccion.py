"""The corrective entry from the settled branch to a worse one (02 §7.2.8): its amounts, its
base, and that it never touches what the two branches share."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

from kbot.ledger import accounts as acc
from kbot.ledger.book import Book
from kbot.ledger.events import Apertura, Correccion, Reserva
from kbot.sim.correccion import CorreccionError, correccion, corregible, delta
from kbot.sim.lote import Comision, Futuros, entrada_futuros
from kbot.sim.posicion import Posicion, SalidaMercado
from tests.unit.sim.reglas import rechaza
from tests.unit.sim.test_ramas import (
    NO_FEE,
    STOP,
    T0,
    at,
    book_,
    futures,
    libro,
    simular,
)

# The exit book is no longer the last admissible: what it consumed is not residual state.
LIVE: frozenset[str] = frozenset()


def close(p: Posicion, price: str, fee: Comision = NO_FEE, qty: str = "50") -> Posicion:
    """The position after a stop exit at ``price``: into the bids of a long, the asks of a
    short."""
    side = {"bids": [(price, qty)]} if p.direccion == 1 else {"asks": [(price, qty)]}
    branch = simular(p, [SalidaMercado(f"stop@{price}", at(10), "stop1", libro("B1", **side), fee)])
    assert branch.posicion is not None, "S22 | the exit closes the branch with a result"
    return branch.posicion


def applied(settled: Posicion, event: Correccion | None) -> Posicion:
    """The settled branch with its correction booked."""
    assert event is not None, "S22 | a worse branch has its correction"
    return replace(settled, book=book_(settled.book, event))


def balances(book: Book) -> dict:
    return {a: v for a, v in book.balances.items() if v != 0}


def fix(settled: Posicion, new: Posicion, revision: int = 2, base: int = 1) -> Correccion | None:
    return correccion(settled, new, LIVE, "r-p", revision, base, at(20))


def short_on_900_free() -> Posicion:
    """A short of one contract at 100 with a margin of 100 and 900 free (§7.2.8)."""
    fut = Futuros("TESTUSDTM", D("1"))
    book = book_(Book(), Apertura(T0, "apertura", D("1000")))
    book = book_(book, Reserva(T0, "reserva", "o1", "p", D("100")))
    lote = entrada_futuros(
        "o1", "p", T0, libro("E", bids=[("100", "50")]), {}, fut, -1, 1, D("100"), NO_FEE
    )
    for event in lote.events:
        book = book_(book, event)
    return Posicion("p", fut, -1, book, ordenes=(STOP,))


def test_the_corrections_are_against_what_is_settled_not_the_original() -> None:
    p = futures(orders=(STOP,))
    original, zero, minus5 = close(p, "105"), close(p, "100"), close(p, "97.5")
    assert (original.res, zero.res, minus5.res) == (D("10"), D("0"), D("-5"))
    first = fix(original, zero)
    assert first is not None, "S22 | a worse branch has its correction"
    assert sum((first.realized_pnl, first.fees, first.funding, first.liquidation_loss)) == D(
        "10"
    ), "S22 | the first correction is -10"
    settled = applied(original, first)
    assert settled.res == D("0"), "S22 | what is settled is now 0"
    second = fix(settled, minus5, revision=3, base=2)
    assert second is not None, "S22 | a worse branch has its correction"
    assert sum((second.realized_pnl, second.fees, second.funding, second.liquidation_loss)) == D(
        "5"
    ), "S22 | the second is -5, against what is settled, not -15 against the original"
    final = applied(settled, second)
    assert final.res == D("-5"), "S22 | the result of the worst branch"
    assert balances(final.book) == balances(minus5.book), (
        "S22 | the corrected book is the worst branch's, account by account"
    )


def test_a_correction_is_the_difference_of_the_net_resources_not_of_the_cash() -> None:
    p = short_on_900_free()
    at_1200, at_1300 = close(p, "1200"), close(p, "1300")
    for branch, deficit in ((at_1200, "100"), (at_1300, "200")):
        assert branch.book.balance(acc.CASH_FREE) == 0, "S22 | nothing free"
        assert -branch.book.balance(acc.DEFICIT) == D(deficit), "S22 | the deficit"
    assert delta(at_1200, at_1300) == D("-100"), "S22 | the difference of the net resources"
    event = fix(at_1200, at_1300)
    assert event is not None, "S22 | a worse branch has its correction"
    owed = event.realized_pnl + event.fees + event.funding + event.liquidation_loss
    assert owed == D("100"), "S22 | the correction is -100 although the cash is the same"
    corrected = applied(at_1200, event)
    assert balances(corrected.book) == balances(at_1300.book), (
        "S22 | 100 more of deficit, the cash untouched"
    )


def test_a_correction_with_a_zero_delta_redistributes_the_result_accounts() -> None:
    p = futures(orders=(STOP,))
    settled = close(p, "104.5")
    new = close(p, "110", Comision(D("0.05"), "conjunto:prueba"))
    assert settled.res == new.res == D("9"), "S22 | the same result: 20 - 11 and 9 - 0"
    event = fix(settled, new)
    assert event is not None, "S22 | the accounts differ: there is a correction"
    assert event.realized_pnl + event.fees == 0 and event.realized_pnl != 0, (
        "S22 | the profit and the fee move, their sum is 0"
    )
    corrected = applied(settled, event)
    assert balances(corrected.book) == balances(new.book), "S22 | nothing else changes"


def test_a_correction_never_touches_an_account_of_the_position() -> None:
    p = futures(orders=(STOP,))
    settled, new = close(p, "105"), close(p, "98")
    corrected = applied(settled, fix(settled, new))
    assert corregible(corrected, new, LIVE), "S22 | the residual state is the same"
    touched = {a.kind for a in balances(corrected.book).keys() ^ balances(settled.book).keys()}
    changed = {
        a.kind
        for a in balances(corrected.book).keys() & balances(settled.book).keys()
        if corrected.book.balance(a) != settled.book.balance(a)
    }
    assert (touched | changed) <= acc.RESULT | {acc.Kind.CASH_FREE, acc.Kind.DEFICIT_SIMULADO}, (
        "S22 | only the result accounts, cash_free and the deficit"
    )


def test_the_same_branch_has_no_correction() -> None:
    p = futures(orders=(STOP,))
    settled = close(p, "100")
    assert fix(settled, settled) is None, "S22 | no difference, no correction"


def test_a_better_branch_or_another_residual_state_has_no_correction() -> None:
    p = futures(orders=(STOP,))
    settled = close(p, "98")
    with rechaza("S22", CorreccionError, "never improves"):
        fix(settled, close(p, "105"))
    partial = close(p, "90", qty="1")  # -10: worse, but one contract still open
    assert not corregible(settled, partial, LIVE), "S22 | open in one branch, closed in the other"
    with rechaza("S22", CorreccionError, "unbounded"):
        fix(settled, partial)
    with rechaza("S22", CorreccionError, "different positions"):
        fix(settled, replace(close(p, "97"), id="q"))
    with rechaza("S22", CorreccionError, "after its base"):
        fix(settled, close(p, "97"), revision=1, base=1)


def test_a_book_still_live_and_consumed_otherwise_is_another_residual_state() -> None:
    p = futures(orders=(STOP,))
    settled, new = close(p, "100"), close(p, "98")
    assert corregible(settled, new, LIVE), "S22 | the exit book is gone: the same state"
    assert not corregible(settled, new, frozenset({"B1"})), (
        "S22 | B1 still the last admissible, consumed at another level: no correction"
    )
