"""The admissible book at t_x (02 §7.2.5, F5E2-01). Rule S19."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import hypothesis.strategies as st
from hypothesis import HealthCheck, given, settings

from kbot.sim.libros import (
    Desconexion,
    LibroRecibido,
    Libros,
    LibrosError,
    Pruebas,
    libro_admisible,
    libros_vigentes,
)
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import Mercado
from tests.unit.sim.reglas import rechaza

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
S = timedelta(seconds=1)
V = 5 * S


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def recibido(c: str, seconds: float, comprobado: bool = True) -> LibroRecibido:
    libro = Libro(c, (Nivel(D("100"), D("1")),), (Nivel(D("101"), D("1")),))
    return LibroRecibido(libro, at(seconds), comprobado)


PROOFS = tuple(at(s) for s in range(0, 60))


def test_the_last_book_known_at_t_x() -> None:
    books = [recibido("C1", 1), recibido("C2", 5), recibido("C3", 9)]
    chosen = libro_admisible(books, [], PROOFS, at(7), V)
    assert chosen is not None and chosen.book_id == "C2", "S19 | el último libro conocido en t_x"
    assert libro_admisible(books, [], PROOFS, at(0.5), V) is None, "S19 | sin libro, nada"


def test_a_failing_last_book_never_falls_back_to_an_older_one() -> None:
    books = [recibido("C1", 1), recibido("C2", 5, comprobado=False)]
    assert libro_admisible(books, [], PROOFS, at(7), V) is None, (
        "S19 | un libro que no pasó §3.3 no se usa, ni el anterior"
    )


def test_a_known_disconnection_after_the_book_makes_it_inadmissible() -> None:
    books = [recibido("C1", 1), recibido("C2", 5)]
    cut = Desconexion(at(6), at(6.5))
    assert libro_admisible(books, [cut], PROOFS, at(7), V) is None, (
        "S19 | una desconexión conocida desde el libro"
    )
    # Known only after t_x: two traces equal until t_x give the same execution.
    late = Desconexion(at(6), at(8))
    chosen = libro_admisible(books, [late], PROOFS, at(7), V)
    assert chosen is not None and chosen.book_id == "C2", "S19 | una desconexión conocida después"
    # Before the book: it is a new connection.
    before = Desconexion(at(4), at(4.5))
    assert libro_admisible(books, [before], PROOFS, at(7), V) is not None, (
        "S19 | una desconexión anterior al libro"
    )


def test_the_channel_needs_a_recent_proof_of_life() -> None:
    books = [recibido("C1", 1)]
    proofs = (at(0), at(2))
    assert libro_admisible(books, [], proofs, at(7), V) is not None, "S19 | prueba en t_x - V"
    assert libro_admisible(books, [], proofs, at(7.001), V) is None, "S19 | prueba demasiado vieja"
    assert libro_admisible(books, [], (), at(2), V) is None, "S19 | sin pruebas de vida"


def test_a_market_out_of_order_is_refused() -> None:
    """Every query takes its books and proofs in order: a market checks them once."""
    books = (recibido("C2", 5), recibido("C1", 1))
    with rechaza("S19", LibrosError):
        Mercado(libros=books)
    with rechaza("S19", LibrosError):
        Mercado(pruebas_libro=(at(2), at(0)))
    m = Mercado(libros=books[::-1], pruebas_libro=PROOFS)
    cut = m.conocido(at(4))
    assert type(cut.libros) is Libros and cut.libros == books[1:], "S19 | those received by then"
    assert type(cut.pruebas_libro) is Pruebas and max(cut.pruebas_libro) <= at(4), "S19 | the same"
    assert m.conocido(at(300)).libros is m.libros, "S42 | not checked again"
    assert libros_vigentes(m.libros, at(4)) == {"C1"} and libros_vigentes(m.libros, at(0)) == set()


EXAMPLES = int(os.environ.get("KBOT_SIM_EXAMPLES", "300"))
TICK = timedelta(milliseconds=500)


@settings(max_examples=EXAMPLES, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    st.lists(st.tuples(st.integers(0, 40), st.booleans()), max_size=8),
    st.lists(st.tuples(st.integers(0, 40), st.integers(0, 10)), max_size=4),
    st.lists(st.integers(0, 40), max_size=12),
    st.integers(0, 40),
)
def test_the_execution_never_depends_on_what_is_known_after_t_x(
    books: list, cuts: list, proofs: list, tx_ticks: int
) -> None:
    t_x = T0 + tx_ticks * TICK
    received = [
        recibido(f"C{i}", (k * TICK).total_seconds(), ok)
        for i, (k, ok) in enumerate(sorted(books, key=lambda b: b[0]))
    ]
    disconnections = [Desconexion(T0 + k * TICK, T0 + (k + d) * TICK) for k, d in cuts]
    proof_times = sorted(T0 + k * TICK for k in proofs)
    seen = libro_admisible(received, disconnections, proof_times, t_x, V)
    known_only = libro_admisible(
        [r for r in received if r.disponible_en <= t_x],
        [c for c in disconnections if c.disponible_en <= t_x],
        [p for p in proof_times if p <= t_x],
        t_x,
        V,
    )
    assert seen == known_only, "S19 | nada conocido después de t_x cambia el libro"
