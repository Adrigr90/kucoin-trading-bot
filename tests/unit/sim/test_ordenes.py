"""The decisions of the order life cycle (02 §7.2.2 and §7.2.5). Rule S23."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from kbot.sim.libros import Desconexion, LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.ordenes import (
    Operacion,
    cruce_objetivo,
    disparo_stop,
    objetivo_atravesado,
    primer_intento,
    siguiente_intento,
    stop_atravesado,
)

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
V = timedelta(seconds=5)
LAM = timedelta(milliseconds=200)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def op(seq: int, tau: float, price: str, t_lib: float | None = None) -> Operacion:
    released = at(t_lib if t_lib is not None else tau + 2)
    return Operacion(at(tau), D(price), seq, released, released)


def received(c: str, seconds: float, ok: bool = True) -> LibroRecibido:
    return LibroRecibido(
        Libro(c, (Nivel(D("99"), D("1")),), (Nivel(D("101"), D("1")),)), at(seconds), ok
    )


def test_a_stop_triggers_on_touch_on_both_sides() -> None:
    assert stop_atravesado(1, D("95"), D("95")), "S23 | a long stop is crossed at its price"
    assert not stop_atravesado(1, D("95"), D("95.01")), "S23 | above it, not crossed"
    assert stop_atravesado(-1, D("105"), D("105")), "S23 | a short stop at its price"
    assert not stop_atravesado(-1, D("105"), D("104.99")), "S23 | below it, not crossed"


def test_a_target_needs_a_strict_crossing() -> None:
    assert not objetivo_atravesado(1, D("110"), D("110")), "S23 | touching is not enough"
    assert objetivo_atravesado(1, D("110"), D("110.01")), "S23 | a long sells above its target"
    assert not objetivo_atravesado(-1, D("90"), D("90")), "S23 | touching is not enough"
    assert objetivo_atravesado(-1, D("90"), D("89.99")), "S23 | a short buys below its target"


def test_the_supervision_starts_with_the_last_released_last() -> None:
    ops = [op(1, 1, "94"), op(2, 2, "100"), op(3, 20, "95")]
    trigger = disparo_stop(ops, at(10), 1, D("95"))
    assert trigger is not None and trigger.operacion.secuencia == 3, (
        "S23 | an older crossing already recovered does not trigger"
    )
    assert trigger.instante == at(22) and trigger.cruce == at(20), (
        "S23 | it triggers at the release; stop_triggered_at is the tau of the crossing"
    )
    at_start = disparo_stop([op(1, 1, "100"), op(2, 2, "94")], at(10), 1, D("95"))
    assert at_start is not None and at_start.instante == at(10), (
        "S23 | already crossed when the supervision starts: it triggers then"
    )
    assert at_start.cruce == at(2), "S23 | with the tau of that operation"


def test_an_operation_released_after_the_start_counts_after_it_even_if_older() -> None:
    late = op(1, 5, "94", t_lib=12)  # its tau is before the start, its release after
    trigger = disparo_stop([late], at(10), 1, D("95"))
    assert trigger is not None and trigger.instante == at(12), "S23 | at its release"


def test_the_target_is_executed_by_the_first_crossing_after_it_is_active() -> None:
    ops = [op(1, 4, "111"), op(2, 6, "110"), op(3, 7, "110.5"), op(4, 8, "112")]
    crossing = cruce_objetivo(ops, at(5), 1, D("110"))
    assert crossing is not None and crossing.secuencia == 3, (
        "S23 | not before t_act, and not by touching"
    )
    assert cruce_objetivo(ops[:2], at(5), 1, D("110")) is None, "S23 | no crossing, no execution"


def test_an_exit_without_a_book_waits_for_a_new_one() -> None:
    books = [received("C1", 0), received("C2", 30)]
    proofs = [at(s) for s in (0, 4, 30, 31)]
    assert primer_intento(books, [], proofs, at(20), V) is None, (
        "S23 | no proof of life within V: no attempt"
    )
    attempt = siguiente_intento(books, [], proofs, at(20), frozenset(), V, LAM)
    assert attempt is not None and attempt.libro.book_id == "C2", "S23 | the new book"
    assert attempt.t_x == at(30) + LAM, "S23 | at its arrival plus lambda"


def test_a_used_book_is_never_used_again_but_an_unused_one_can_wait_for_its_proof() -> None:
    books = [received("C1", 0)]
    proofs = [at(0), at(20)]
    assert siguiente_intento(books, [], proofs, at(1), frozenset({"C1"}), V, LAM) is None, (
        "S23 | the consumed book does not come back"
    )
    attempt = siguiente_intento(books, [], proofs, at(10), frozenset(), V, LAM)
    assert attempt is not None and attempt.t_x == at(20) + LAM, (
        "S23 | an unused book becomes admissible again with a new proof"
    )


def test_a_book_cut_by_a_known_disconnection_is_not_an_attempt() -> None:
    books = [received("C1", 0), received("C2", 40)]
    proofs = [at(s) for s in (0, 10, 40)]
    cut = [Desconexion(at(5), at(6))]
    attempt = siguiente_intento(books, cut, proofs, at(7), frozenset(), V, LAM)
    assert attempt is not None and attempt.libro.book_id == "C2", (
        "S23 | the book before the disconnection is not admissible"
    )


def test_a_used_book_that_comes_back_does_not_advance_the_next_attempt() -> None:
    books = [received("C1", 0), received("C2", 20.1)]
    proofs = [at(0), at(20), at(20.1)]
    attempt = siguiente_intento(books, [], proofs, at(1), frozenset({"C1"}), V, LAM)
    assert attempt is not None and attempt.libro.book_id == "C2", "S23 | the new book"
    assert attempt.t_x == at(20.1) + LAM, (
        "S23 | from the arrival of the new book, not from the used one coming back"
    )
