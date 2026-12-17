"""The feed of the simulator in the recorder (02 §7.3.2 to §7.3.4; F5-E3c): the fixed cases of
rules R1 to R6. Every assertion names its rule, for ``tools/mutantes_alimento.py``.

- **R1, the seal and the mark:** a batch's ``hasta`` is a whole second that never passes a
  frontier; every row in it was received before it; a second not sealed waits.
- **R2, the selection:** every trade, mark, invalid book and disconnection; the last valid
  book of each second by instrument and depth, the last proof of each second by connection;
  any split into batches gives what one batch at the end would.
- **R3, what is covered:** only the rows of a covered instrument are written; the proofs and
  the disconnections always.
- **R4, the alta:** its one answer; abierta at the oldest row of its ring of 120 s, never
  before the start, the last reconnection of its market or where its last coverage closed,
  with those rows in the batch; imposible when the recorder was stopped or there is nothing.
- **R5, the baja:** the coverage closes at the mark of its batch once the last alta of the
  instrument is lowered; nothing written is written again.
- **R6, the batch:** the same one again until acknowledged, with the hash of its content;
  consecutive, naming the previous; the lost interval after a previous run; none when nothing
  changes.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from kbot.ingest import alimento
from kbot.ingest.alimento import (
    INT8_MAX,
    Alimento,
    AlimentoError,
    Desconexion,
    Fila,
    Libro,
    Lote,
    Mark,
    Operacion,
    Prueba,
    Respuesta,
    seleccion,
)
from tests.unit.ingest.alimento_comun import (
    BTC,
    ETH,
    OUT,
    T0,
    UNIVERSO,
    XBT,
    alta,
    at,
    bad_book,
    book,
    both,
    feed,
    mark,
    proof,
    trade,
    write,
)
from tests.unit.sim.reglas import rechaza


def written(f: Alimento, rule: str) -> Lote:
    lote = write(f)
    assert lote is not None, f"{rule} | no batch"
    return lote


# -- R1 ----------------------------------------------------------------------------------------


def test_r1_the_mark_is_the_last_sealed_second_and_never_passes_a_frontier() -> None:
    f = feed()
    f.recibir(book(BTC, 0.2))
    f.frontera("SPOT", at(3.5))
    f.frontera("FUTURES", at(1.7))
    f.interes([alta(1, BTC, 0.5)], [])
    lote = written(f, "R1")
    assert lote.hasta == at(1), f"R1 | the mark {lote.hasta}"
    f.recibir(trade(BTC, 3.6))
    f.frontera("FUTURES", at(9))
    lote = written(f, "R1")
    assert lote.hasta == at(3), f"R1 | the mark {lote.hasta}"
    assert lote.operaciones == (), "R1 | a row of a second not sealed"
    f.frontera("SPOT", at(4))
    lote = written(f, "R1")
    assert (lote.hasta, lote.operaciones) == (at(4), (trade(BTC, 3.6),)), "R1 | sealed at 4"


def test_r1_a_second_waits_for_the_frontier_of_every_market() -> None:
    f = feed()
    f.recibir(book(BTC, 0.1))
    f.frontera("SPOT", at(5))
    lote = written(f, "R1")
    assert lote.hasta == T0, f"R1 | the mark {lote.hasta} without a frontier of Futures"
    f.frontera("FUTURES", at(0.9))
    assert write(f) is None, "R1 | a batch with nothing sealed"


def test_r1_a_row_behind_its_frontier_is_a_callers_error_and_before_the_start_is_not_kept() -> None:
    f = feed()
    f.recibir(trade(BTC, -0.5))
    f.frontera("SPOT", at(2))
    with rechaza("R1", AlimentoError, "frontier"):
        f.recibir(trade(BTC, 1.9))
    f.recibir(trade(BTC, 2.0))
    f.frontera("FUTURES", at(3))
    f.frontera("SPOT", at(3))
    f.interes([alta(1, BTC, 2.5)], [])
    lote = written(f, "R1")
    assert lote.operaciones == (trade(BTC, 2.0),), "R1 | a row before the start recorded"


def test_r1_a_row_received_at_the_mark_waits_for_the_next_batch() -> None:
    f = feed()
    f.recibir(trade(BTC, 0.5))
    both(f, 1)
    f.interes([alta(1, BTC, 0.5)], [])
    written(f, "R1")
    both(f, 2)
    f.recibir(trade(BTC, 2.0, 2))
    f.recibir(proof("SPOT", 2.0))
    lote = written(f, "R1")
    assert lote.hasta == at(2), f"R1 | the mark {lote.hasta}"
    assert lote.filas() == (), f"R1 | a row received at the mark: {lote.filas()}"
    both(f, 3)
    lote = written(f, "R1")
    assert lote.operaciones == (trade(BTC, 2.0, 2),), "R1 | the row at 2 s, sealed at 3"


def test_r1_nothing_received_before_the_start_is_written() -> None:
    f = feed()
    f.recibir(proof("SPOT", -0.5))
    f.recibir(proof("FUTURES", -0.1))
    f.recibir(proof("SPOT", 0.5))
    both(f, 1)
    lote = written(f, "R1")
    assert lote.pruebas == (proof("SPOT", 0.5),), f"R1 | {lote.pruebas}"


def test_r1_a_row_the_base_would_refuse_never_enters() -> None:
    def refused(build: object) -> None:
        with rechaza("R1", AlimentoError):
            build()  # type: ignore[operator]

    refused(lambda: Operacion(*BTC, "1", "1", "-1", "1", "buy", at(0)))
    refused(lambda: Operacion(*BTC, "1", "1", "1", "1", "hold", at(0)))
    refused(lambda: Operacion(*BTC, "1.5", "1", "1", "1", "buy", at(0)))
    refused(lambda: Operacion("MARGIN", "BTC-USDT", "1", "1", "1", "1", "buy", at(0)))
    refused(lambda: Mark(XBT[1], "x", "1", at(0)))
    # one text per number (F5E3C2-15), and a trade's time a number for adelantada (14)
    refused(lambda: Operacion(*BTC, "1", "09", "1", "1", "buy", at(0)))
    refused(lambda: Operacion(*BTC, "01", "9", "1", "1", "buy", at(0)))
    refused(lambda: Mark(XBT[1], "01", "1", at(0)))
    refused(lambda: Operacion(*BTC, "1" * 31, "9", "1", "1", "buy", at(0)))
    assert Operacion(*BTC, "1" * 30, "0", "1", "1", "buy", at(0)).sequence == "0", "R1 | limits"
    refused(lambda: Libro(*BTC, 1, at(0), False, reason="secuencia"))
    refused(lambda: Libro(*BTC, 5, at(0), True, -1, at(0), (), ()))
    refused(lambda: Libro(*BTC, 5, at(0), True, 1, at(0), None, ()))
    refused(lambda: Libro(*BTC, 5, at(0), False, reason=""))
    refused(lambda: Prueba("MARGIN", at(0)))
    refused(lambda: Desconexion("SPOT", at(0), at(1), "silencio"))
    refused(lambda: Desconexion("SPOT", at(1), at(0), "sin_pong"))
    assert Libro(*BTC, 50, at(0), False, 3, at(0), reason="secuencia").sequence == 3, "R1 | x"


def test_r1_the_start_is_a_whole_second_after_the_last_mark() -> None:
    with rechaza("R1", AlimentoError, "whole second"):
        Alimento(at(0.5))
    with rechaza("R1", AlimentoError, "not after"):
        Alimento(T0, marca=at(1))


def test_r1_what_postgresql_cannot_hold_never_enters_and_its_limits_do() -> None:
    def refused(build: object) -> None:
        with rechaza("R1", AlimentoError):
            build()  # type: ignore[operator]

    def valid(**change: object) -> Libro:
        return replace(book(BTC, 0.2), **change)  # type: ignore[arg-type]

    refused(lambda: valid(sequence=INT8_MAX + 1))  # int8
    refused(lambda: Operacion(*BTC, "1", "1", "1\x00", "1", "buy", at(0)))  # NUL in text
    refused(lambda: Operacion(*BTC, "1\n", "1", "1", "1", "buy", at(0)))  # Python's $, not 0008's
    refused(lambda: Operacion(*BTC, "1", 1, "1", "1", "buy", at(0)))  # not text
    refused(lambda: Operacion("SPOT", "BTC\ud800", "1", "1", "1", "1", "buy", at(0)))  # no UTF-8
    refused(lambda: Operacion(*BTC, "1", "1", "1", "1", "buy", at(0).replace(tzinfo=None)))
    refused(lambda: Mark("XBT\x00", "1", "1", at(0)))
    refused(lambda: Mark(XBT[1], "1", "1\x00", at(0)))
    refused(lambda: Libro(*BTC, 5.0, at(0), False, reason="secuencia"))  # type: ignore[arg-type]
    refused(lambda: Libro(*BTC, 5, at(0), 1, reason="secuencia"))  # type: ignore[arg-type]
    refused(lambda: valid(sequence=True))
    refused(lambda: valid(bids=(("100", "1", "1"),)))
    refused(lambda: valid(bids=((100, "1"),)))
    refused(lambda: valid(asks=(("101", "1\x00"),)))
    refused(lambda: valid(asks="101"))
    refused(lambda: valid(published_at=at(0).replace(tzinfo=None)))
    refused(lambda: Libro(*BTC, 5, at(0), False, reason="secuencia\x00"))
    refused(lambda: Desconexion("SPOT", at(0).replace(tzinfo=None), at(1), "sin_pong"))
    refused(lambda: alta(INT8_MAX + 1, BTC, 0))
    refused(lambda: alta(1, ("SPOT", "BTC\x00"), 0))
    f = feed()
    f.recibir(valid(sequence=INT8_MAX))  # the limits do enter
    f.recibir(trade(BTC, 0.3, seq=INT8_MAX + 1))  # a trade's sequence is text in digits
    both(f, 1)
    f.interes([alta(INT8_MAX, BTC, 0.5)], [])
    lote = written(f, "R1")
    assert [r.sequence for r in lote.filas()] == [str(INT8_MAX + 1), INT8_MAX], "R1 | the limits"


# -- R2 ----------------------------------------------------------------------------------------


def test_r2_the_same_row_again_is_taken_once_and_another_with_its_key_is_refused() -> None:
    f = feed()
    rows = [trade(BTC, 0.2), mark(0.2), book(BTC, 0.2), bad_book(BTC, 0.3), proof("SPOT", 0.4)]
    for row in rows:
        f.recibir(row)
        f.recibir(row)  # the same row again
    clashes = [
        trade(BTC, 0.2, price="101"),
        mark(0.2, value="101"),
        bad_book(BTC, 0.2),  # never dropped so that the valid one passes, nor the other way
        book(BTC, 0.3),
    ]
    for row in clashes:
        with rechaza("R2", AlimentoError, "same key"):
            f.recibir(row)
    try:
        f.recibir(book(BTC, 0.2, depth=50))
    except AlimentoError as error:
        raise AssertionError(f"R2 | another depth is another key: {error}") from None
    both(f, 1)
    f.interes([alta(1, BTC, 0.5), alta(2, XBT, 0.5)], [])
    lote = written(f, "R2")
    assert lote.operaciones == (trade(BTC, 0.2),), f"R2 | {lote.operaciones}"
    assert lote.marks == (mark(0.2),), f"R2 | {lote.marks}"
    libros = (book(BTC, 0.2), bad_book(BTC, 0.3), book(BTC, 0.2, depth=50))
    assert lote.libros == libros, f"R2 | {lote.libros}"
    assert lote.pruebas == (proof("SPOT", 0.4),), f"R2 | {lote.pruebas}"


def test_r2_one_disconnection_by_its_start_across_batches_and_after_the_run_before() -> None:
    f = Alimento(T0, marca=at(-9), ultimo_lote=4)
    first = Desconexion("SPOT", at(0.1), at(0.2), "sin_pong")
    f.recibir(first)
    f.recibir(first)  # the same row again
    both(f, 1)
    assert written(f, "R2").desconexiones == (first,), "R2 | the disconnection once"
    for started in (0.1, 0.05):  # its start again, detected later: the base has it
        with rechaza("R2", AlimentoError, "after the last"):
            f.recibir(Desconexion("SPOT", at(started), at(1.2), "desconexion"))
    other = Desconexion("FUTURES", at(0.1), at(1.2), "desconexion")  # its own key
    f.recibir(other)
    both(f, 2)
    assert written(f, "R2").desconexiones == (other,), "R2 | the other market"
    # after a run before: a stopped process starts at its last proof, before the mark of that
    # run (8 < 10); only the last disconnection it wrote bounds it (residual of F5E3C-02)
    g = Alimento(T0, marca=at(-10), ultimo_lote=4)
    stopped = Desconexion("SPOT", at(-12), at(0.2), "proceso_detenido")
    g.recibir(stopped)
    both(g, 1)
    assert written(g, "R2").desconexiones == (stopped,), "R2 | the stopped process refused"
    h = Alimento(T0, marca=at(-10), ultimo_lote=5, desconexiones=[stopped])
    h.recibir(stopped)  # already written: the same row is taken once
    for cause, started in (("sin_pong", -12), ("desconexion", -13)):
        with rechaza("R2", AlimentoError, "after the last"):
            h.recibir(Desconexion("SPOT", at(started), at(0.3), cause))
    later = Desconexion("SPOT", at(-11), at(0.4), "desconexion")
    h.recibir(later)
    both(h, 1)
    assert written(h, "R2").desconexiones == (later,), "R2 | after the last one written"
    with rechaza("R2", AlimentoError, "one last disconnection"):
        Alimento(T0, desconexiones=[stopped, later])


def test_r2_the_last_valid_book_and_proof_of_a_second_and_every_other_row() -> None:
    rows: list[Fila] = [
        book(BTC, 0.1, 1),
        bad_book(BTC, 0.2),
        book(BTC, 0.3, 2),
        bad_book(BTC, 0.35),
        book(BTC, 0.4, 3, depth=50),
        book(ETH, 0.45, 9),
        proof("SPOT", 0.1),
        proof("FUTURES", 0.2),
        proof("SPOT", 0.9),
        trade(BTC, 0.5),
        trade(BTC, 0.6, 2),
        book(BTC, 1.2, 4),
    ]
    got = seleccion(rows)
    assert got == [
        bad_book(BTC, 0.2),
        book(BTC, 0.3, 2),
        bad_book(BTC, 0.35),
        book(BTC, 0.4, 3, depth=50),
        book(ETH, 0.45, 9),
        proof("FUTURES", 0.2),
        proof("SPOT", 0.9),
        trade(BTC, 0.5),
        trade(BTC, 0.6, 2),
        book(BTC, 1.2, 4),
    ], f"R2 | the selection {got}"


def test_r2_an_invalid_book_on_either_side_of_a_batch_cut_is_kept_with_the_valid_one() -> None:
    f = feed()
    f.recibir(book(BTC, 0.1, 1))
    both(f, 0.5)
    written(f, "R2")  # the cut in the middle of the second: nothing sealed
    f.recibir(bad_book(BTC, 0.6))
    f.recibir(book(BTC, 0.8, 2))
    both(f, 1.0)
    f.interes([alta(1, BTC, 0.9)], [])
    lote = written(f, "R2")
    assert set(lote.libros) == {book(BTC, 0.8, 2), bad_book(BTC, 0.6)}, f"R2 | {lote.libros}"


def test_r2_two_receptions_in_a_second_with_a_batch_between_them() -> None:
    f = feed()
    f.recibir(book(BTC, 0.2, 1))
    both(f, 1)
    f.interes([alta(1, BTC, 0.5)], [])
    written(f, "R2")
    f.recibir(book(BTC, 1.1, 2))
    f.recibir(proof("SPOT", 1.2))
    both(f, 1.5)
    assert write(f) is None, "R2 | a batch with a second not sealed"
    f.recibir(book(BTC, 1.7, 3))
    f.recibir(proof("SPOT", 1.8))
    both(f, 2)
    lote = written(f, "R2")
    assert lote.libros == (book(BTC, 1.7, 3),), f"R2 | {lote.libros}"
    assert lote.pruebas == (proof("SPOT", 1.8),), f"R2 | {lote.pruebas}"


# -- R3 ----------------------------------------------------------------------------------------


def test_r3_only_covered_instruments_and_always_the_connection() -> None:
    f = feed()
    f.recibir(book(BTC, 0.1))
    f.recibir(book(ETH, 0.1))
    f.recibir(proof("FUTURES", 0.2))
    f.recibir(Desconexion("FUTURES", at(0.2), at(0.4), "sin_pong"))
    f.recibir(mark(0.3))
    both(f, 1)
    f.interes([alta(1, BTC, 0.5)], [])
    lote = written(f, "R3")
    assert lote.libros == (book(BTC, 0.1),), f"R3 | {lote.libros}"
    assert lote.marks == (), "R3 | the mark of an instrument not covered"
    assert lote.pruebas == (proof("FUTURES", 0.2),), "R3 | the proof of the connection"
    assert len(lote.desconexiones) == 1, "R3 | the disconnection of the connection"
    f.recibir(book(ETH, 1.1))
    f.recibir(trade(BTC, 1.2))
    both(f, 2)
    lote = written(f, "R3")
    assert (lote.libros, lote.operaciones) == ((), (trade(BTC, 1.2),)), "R3 | after the alta"


# -- R4 ----------------------------------------------------------------------------------------


def test_r4_the_alta_opens_at_the_oldest_row_of_its_ring_and_brings_it() -> None:
    f = feed()
    for s in range(0, 200, 10):
        f.recibir(book(BTC, s + 0.5, s))
        both(f, s + 1)
        write(f)
    both(f, 200)
    f.interes([alta(1, BTC, 199)], [])
    lote = written(f, "R4")
    assert lote.hasta == at(200), "R4 | the mark"
    answer = Respuesta(1, *BTC, "abierta", desde=at(80.5), l50=False)  # the first at 80 s or later
    assert lote.cobertura == (answer,), f"R4 | {lote.cobertura}"
    got = [b.recibido for b in lote.libros]
    assert got == [at(s + 0.5) for s in range(80, 200, 10)], f"R4 | the ring {got}"


def test_r4_never_before_the_last_reconnection_nor_where_its_coverage_closed() -> None:
    f = feed()
    for s in range(10):
        f.recibir(book(BTC, s + 0.5, s))
    f.reconexion("SPOT", at(3))
    both(f, 10)
    f.interes([alta(1, BTC, 9)], [])
    lote = written(f, "R4")
    assert lote.cobertura[0].desde == at(3.5), f"R4 | {lote.cobertura}"
    f.interes([], [1])
    both(f, 12)
    lote = written(f, "R5")
    assert lote.cobertura == (Respuesta(1, *BTC, "cerrada", hasta=at(12)),), "R5 | the close"
    for s in range(12, 15):
        f.recibir(book(BTC, s + 0.5, s))
    both(f, 15)
    write(f)
    f.interes([alta(2, BTC, 15)], [])
    lote = written(f, "R5")
    assert lote.cobertura[0].desde == at(12.5), f"R5 | reopened at {lote.cobertura}"
    got = [b.recibido for b in lote.libros]
    assert got == [at(12.5), at(13.5), at(14.5)], f"R5 | written again {got}"


def test_r4_impossible_when_stopped_or_without_data_and_one_answer_each() -> None:
    f = feed()
    f.recibir(book(BTC, 0.5))
    both(f, 1)
    f.interes([alta(1, BTC, -5), alta(2, OUT, 0.5), alta(3, ETH, 0.5), alta(4, BTC, 0.5)], [])
    f.interes([alta(4, BTC, 0.5)], [])
    lote = written(f, "R4")
    assert lote.cobertura == (
        Respuesta(1, *BTC, "imposible", cause="grabador_parado"),
        Respuesta(2, *OUT, "imposible", cause="sin_datos_validos"),
        Respuesta(3, *ETH, "imposible", cause="sin_datos_validos"),
        Respuesta(4, *BTC, "abierta", desde=at(0.5), l50=False),
    ), f"R4 | {lote.cobertura}"
    f.interes([alta(4, BTC, 0.5)], [])
    both(f, 2)
    lote = written(f, "R4")
    assert lote.cobertura == (), "R4 | a second answer"


def test_r4_an_alta_before_anything_sealed_finds_nothing() -> None:
    f = feed()
    f.interes([alta(1, BTC, 0)], [])
    f.recibir(book(BTC, 0.1))
    both(f, 0.5)
    lote = written(f, "R4")
    answer = Respuesta(1, *BTC, "imposible", cause="sin_datos_validos")
    assert lote.cobertura == (answer,), f"R4 | {lote.cobertura}"


def test_r4_a_second_alta_of_a_covered_instrument_keeps_its_desde() -> None:
    f = feed()
    f.recibir(book(BTC, 0.5))
    both(f, 1)
    f.interes([alta(1, BTC, 0.5)], [])
    written(f, "R4")
    f.recibir(book(BTC, 1.5))
    both(f, 2)
    f.interes([alta(2, BTC, 1.5)], [])
    lote = written(f, "R4")
    answer = Respuesta(2, *BTC, "abierta", desde=at(0.5), l50=False)
    assert lote.cobertura == (answer,), f"R4 | {lote.cobertura}"
    assert lote.libros == (book(BTC, 1.5),), f"R4 | written again {lote.libros}"


def test_r4_an_abierta_promises_the_depth_50_its_instrument_has_when_it_opens() -> None:
    f = feed()
    f.universo(UNIVERSO, l50=[BTC])
    f.recibir(book(BTC, 0.5))
    both(f, 1)
    f.interes([alta(1, BTC, 0.5)], [])
    lote = written(f, "R4")
    answer = Respuesta(1, *BTC, "abierta", desde=at(0.5), l50=True)
    assert lote.cobertura == (answer,), f"R4 | {lote.cobertura}"
    assert f.prometidas == {BTC}, f"R4 | {f.prometidas}"
    f.universo(UNIVERSO)  # without depth 50 now: a second alta does not promise it
    f.recibir(book(BTC, 1.5))
    both(f, 2)
    f.interes([alta(2, BTC, 1.5)], [1])
    lote = written(f, "R4")
    answers = [(r.interest_id, r.kind, r.l50) for r in lote.cobertura]
    assert answers == [(2, "abierta", False), (1, "cerrada", None)], f"R4 | {answers}"
    assert f.prometidas == frozenset(), f"R4 | the promise of a closed alta {f.prometidas}"
    before = [alta(1, BTC, -60), alta(2, BTC, -50)]
    g = Alimento(
        T0, ultimo_lote=7, marca=at(-30), respondidas=[1, 2], abiertas=before, prometen=[1]
    )
    g.universo(UNIVERSO)
    assert g.prometidas == {BTC}, f"R4 | the promise of a run before {g.prometidas}"
    both(g, 1)
    g.interes([], [1])
    written(g, "R4")
    assert g.prometidas == frozenset(), f"R4 | the promise of a closed alta {g.prometidas}"


# -- R5 ----------------------------------------------------------------------------------------


def test_r5_the_coverage_closes_with_the_last_alta_and_an_alta_lowered_at_once() -> None:
    f = feed()
    f.recibir(book(BTC, 0.5))
    both(f, 1)
    f.interes([alta(1, BTC, 0.5), alta(2, BTC, 0.6)], [1])
    lote = written(f, "R5")
    kinds = [r.kind for r in lote.cobertura]
    assert kinds == ["abierta", "abierta", "cerrada"], f"R5 | {kinds}"
    f.recibir(book(BTC, 1.5))
    both(f, 2)
    lote = written(f, "R5")
    assert lote.libros == (book(BTC, 1.5),), "R5 | closed with an alta open"
    f.interes([], [2, 99])
    f.recibir(book(BTC, 2.5))
    both(f, 3)
    lote = written(f, "R5")
    closed = Respuesta(2, *BTC, "cerrada", hasta=at(3))
    assert lote.cobertura == (closed,), f"R5 | {lote.cobertura}"
    assert lote.libros == (book(BTC, 2.5),), "R5 | the rows before the close"
    f.recibir(book(BTC, 3.5))
    both(f, 4)
    lote = written(f, "R5")
    assert lote.libros == (), "R5 | a row after the close"


def test_r5_an_instrument_out_of_the_universe_stays_covered_while_interested() -> None:
    f = feed()
    f.recibir(book(BTC, 0.5))
    both(f, 1)
    f.interes([alta(1, BTC, 0.5)], [])
    written(f, "R5")
    f.universo([ETH, XBT])
    f.recibir(book(BTC, 1.5))
    both(f, 2)
    lote = written(f, "R5")
    assert lote.libros == (book(BTC, 1.5),), "R5 | out of the universe and still interested"
    f.interes([], [1])
    both(f, 3)
    written(f, "R5")
    assert f.tamano_anillo() == 0, "R5 | the ring of an instrument no longer needed"


# -- R6 ----------------------------------------------------------------------------------------


def test_r6_a_batch_not_acknowledged_is_given_again_the_same() -> None:
    f = feed()
    f.recibir(book(BTC, 0.5))
    both(f, 1)
    f.interes([alta(1, BTC, 0.5)], [])
    first = f.lote()
    assert first is not None, "R6 | no batch"
    f.recibir(book(BTC, 1.5))
    both(f, 2)
    assert f.lote() is first, "R6 | another batch before the first is written"
    with rechaza("R6", AlimentoError, "only the batch"):
        f.escrito(replace(first, sha256="x"))
    f.escrito(first)
    second = written(f, "R6")
    head = (second.batch_id, second.previous, second.hasta)
    assert head == (2, 1, at(2)), f"R6 | {head}"
    assert second.libros == (book(BTC, 1.5),), "R6 | the rows of the second batch"
    assert second.sha256 != first.sha256, "R6 | the same hash"


def test_r6_the_hash_is_of_the_content() -> None:
    def one(price: str, lost: bool = False) -> Lote:
        f = Alimento(T0, marca=at(-9) if lost else None)
        f.universo([BTC])
        f.recibir(trade(BTC, 0.5, price=price))
        both(f, 1)
        f.interes([alta(1, BTC, 0.5)], [])
        lote = f.lote()
        assert lote is not None, "R6 | no batch"
        return lote

    assert one("100").sha256 == one("100").sha256, "R6 | the hash of the same content"
    assert one("100").sha256 != one("100.0").sha256, "R6 | the hash ignores the text"
    assert one("100").sha256 != one("100", lost=True).sha256, "R6 | the hash ignores the head"


def test_r6_the_lost_interval_after_a_previous_run_and_its_open_altas() -> None:
    f = Alimento(T0, ultimo_lote=7, marca=at(-30), respondidas=[1, 2], abiertas=[alta(2, BTC, -60)])
    f.universo([ETH])
    f.recibir(book(BTC, 0.5))
    both(f, 1)
    lote = written(f, "R6")
    head = (lote.batch_id, lote.previous, lote.lost)
    assert head == (8, 7, (at(-30), T0)), f"R6 | {head}"
    assert lote.libros == (book(BTC, 0.5),), "R6 | an open alta of the previous run"
    f.interes([alta(1, BTC, -60)], [2])
    both(f, 2)
    lote = written(f, "R6")
    assert lote.lost is None, "R6 | the lost interval twice"
    closed = Respuesta(2, *BTC, "cerrada", hasta=at(2))
    assert lote.cobertura == (closed,), f"R6 | {lote.cobertura}"


def test_r6_no_batch_when_nothing_changes() -> None:
    f = feed()
    assert write(f) is not None, "R6 | the first batch, at the start"
    assert write(f) is None, "R6 | a batch that changes nothing"
    f.recibir(book(ETH, 0.5))  # not covered: only the ring
    both(f, 1)
    lote = written(f, "R6")
    assert lote.filas() == () and lote.hasta == at(1), "R6 | the mark moves alone"
    assert write(f) is None, "R6 | a batch that changes nothing"
    f.recibir(Operacion(*XBT, "1", "1", "1", "1", "buy", at(1.5)))
    assert write(f) is None, "R6 | a batch before the seal"


def test_r6_what_the_hash_names_never_changes_after() -> None:
    bids, asks = [["100", "1"]], [["101", "1"]]
    row = Libro(*BTC, 5, at(0.2), True, 1, at(0.2), bids, asks)  # type: ignore[arg-type]
    assert row == book(BTC, 0.2), "R6 | the levels are not copied into tuples"
    f = feed()
    f.recibir(row)
    bids[0][0] = "900"  # after it is received
    both(f, 1)
    f.interes([alta(1, BTC, 0.5)], [])
    lote = f.lote()
    assert lote is not None, "R6 | no batch"
    sha = lote.sha256
    bids.append(["1", "1"])  # with the batch given and not written, and rows after it
    asks[0] = ["5", "5"]
    f.recibir(book(BTC, 1.2))
    both(f, 2)
    assert f.lote() is lote, "R6 | another batch before the first is written"
    assert lote.libros == (book(BTC, 0.2),), f"R6 | the content changed: {lote.libros}"
    same = feed()
    same.recibir(book(BTC, 0.2))
    both(same, 1)
    same.interes([alta(1, BTC, 0.5)], [])
    again = same.lote()
    assert again is not None and again.sha256 == sha, "R6 | the hash of the same content"


def test_r6_the_head_of_a_batch_fits_its_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    for last in (-1, INT8_MAX + 1, True):
        with rechaza("R6", AlimentoError, "last batch"):
            Alimento(T0, ultimo_lote=last)  # type: ignore[arg-type]
    with rechaza("R6", AlimentoError, "whole second"):
        Alimento(T0, marca=at(-0.5))
    f = Alimento(T0, ultimo_lote=INT8_MAX - 1)
    both(f, 1)
    assert written(f, "R6").batch_id == INT8_MAX, "R6 | the last batch_id of int8"
    both(f, 2)
    with rechaza("R6", AlimentoError, "batch_id"):
        f.lote()
    monkeypatch.setattr(alimento, "INT4_MAX", 1)
    g = feed()
    g.recibir(proof("SPOT", 0.2))
    g.recibir(proof("FUTURES", 0.3))
    both(g, 1)
    with rechaza("R6", AlimentoError, "int4"):
        g.lote()
