"""The criteria of one simulated result from its replay (02 §7.2.7): the windows of the
position, F1, F2-V, F2-M, F3 and the range."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, localcontext
from decimal import Decimal as D
from types import SimpleNamespace

from kbot.sim.clasificador import Criterio, Estado, estado
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import Mercado, MotorError, Plan, Simulacion, TasaFunding, ValorMark
from kbot.sim.resultado import (
    Evaluacion,
    Series,
    criterios_venta_polvo,
    es_operacion,
    evaluar,
    f2_micro,
    f3,
    provisional,
    rango,
)
from kbot.sim.ventanas import MinutoLast, MinutoMark, SinClasificar, Uso
from tests.unit.sim.reglas import rechaza
from tests.unit.sim.test_motor import (
    T0,
    TIEMPOS,
    at,
    market,
    op,
    plan,
    position,
    received,
    run,
)

OK_LAST = MinutoLast("cerrada_cruzada", None)
OK_MARK = MinutoMark(True, "S1", True)
VALID = {"C1": "valida", "C2": "valida"}


def minute(k: int) -> datetime:
    return T0.replace(minute=k)


def series(last=None, mark=None, minutes: int = 6) -> Series:
    base_last = {minute(k): OK_LAST for k in range(minutes)}
    base_mark = {minute(k): OK_MARK for k in range(minutes)}
    return Series({**base_last, **(last or {})}, {**base_mark, **(mark or {})})


def judge(sim: Simulacion, pl: Plan, m: Mercado, s: Series, books=None) -> Evaluacion:
    return _evaluar(sim, pl, TIEMPOS.lam, True, at(300), s, books or VALID, m)


def _evaluar(*args, **kwargs) -> Evaluacion:
    """What the code under test raises fails S11, not as a bare crash; the refusal some tests
    expect (``SinClasificar``) goes through."""
    try:
        return evaluar(*args, **kwargs)
    except (ValueError, StopIteration, ArithmeticError) as error:
        if isinstance(error, SinClasificar):
            raise
        raise AssertionError(f"S11 | the evaluation fails: {error!r}") from error


def stop_exit() -> tuple[Simulacion, Mercado]:
    books = [received("C1", 0), received("C2", 21, bid="94.5")]
    m = market([op(1, 10, "96"), op(2, 20, "95")], books)
    return run(position(), plan(), m), m


def test_a_stop_exit_with_its_minutes_fulfilled_is_final_modelo() -> None:
    sim, m = stop_exit()
    ev = judge(sim, plan(), m, series())
    assert ev.criterios.all() == (
        Criterio.CUMPLE,
        Criterio.CUMPLE,
        Criterio.NO_APLICA,
        Criterio.CUMPLE,
    ), "S11 | F1, F2-V and F3 fulfilled, F2-M not declared"
    assert estado(ev.criterios) is Estado.FINAL_MODELO and ev.rango is None, "S11 | final"
    motives = {(v.motivo, v.uso) for v in ev.ventanas}
    assert motives == {
        ("stop", Uso.DESCARTE),
        ("stop", Uso.CRUCE),
        ("objetivo", Uso.DESCARTE),
        ("liquidacion", Uso.DESCARTE),
    }, "S11 | the discard windows of the stop, the target and the liquidation, the crossing"
    assert all(v.hasta <= at(22.3) for v in ev.ventanas), "S11 | they end when it closes"


def test_a_series_outside_the_windows_does_not_count_even_if_it_fails() -> None:
    sim, m = stop_exit()
    hole = MinutoLast(None, "hueco")
    outside = judge(sim, plan(), m, series(last={minute(3): hole}))
    assert outside.criterios.f2v is Criterio.CUMPLE, "S14 | a hole at 12:03, after the close"
    inside = judge(sim, plan(), m, series(last={minute(0): hole}))
    assert inside.criterios.f2v is Criterio.FALLA, "S14 | a hole at 12:00, in the windows"
    assert estado(inside.criterios) is Estado.NO_VERIFICABLE, "S14 | not verifiable"


def test_the_mark_of_the_liquidation_window_is_required_in_futures() -> None:
    sim, m = stop_exit()
    lost = MinutoMark(False, None, True)
    ev = judge(sim, plan(), m, series(mark={minute(0): lost}))
    assert ev.criterios.f2v is Criterio.FALLA, "S14 | the mark is not recovered"
    with rechaza("S14", SinClasificar, "minute"):
        judge(sim, plan(), m, Series({minute(0): OK_LAST}, {}))


def test_a_bounded_component_is_partial_with_its_range() -> None:
    marks = [ValorMark(at(60), D("100"), at(62))]
    funding = [TasaFunding(at(60), D("0.0001"))]
    m = market([op(1, 58.5, "95")], marks=marks, funding=funding)
    sim = run(position(), plan(), m)
    ev = judge(sim, plan(), m, series(), {"C1": "valida"})
    assert ev.criterios.f1 is Criterio.PARCIAL, "S11 | the T_k and the exit compete, bounded"
    assert ev.rango == (D("-2"), D("-2.02")), "S11 | [best, worst]: the funding after or before"
    assert estado(ev.criterios) is Estado.ACOTADA, "S11 | acotada, with its range"
    funding_windows = [v for v in ev.ventanas if v.motivo == "funding"]
    assert [v.desde for v in funding_windows] == [minute(1)], "S11 | the mark of T_k"
    failed = judge(sim, plan(), m, series(), {"C1": "invalida"})
    assert failed.criterios.f1 is Criterio.PARCIAL, "S11 | still partial"
    assert failed.criterios.f3 is Criterio.FALLA, "S11 | its book is not valid"
    assert failed.rango is None, "S11 | a failure has no range: no_verificable, not acotada"
    assert estado(failed.criterios) is Estado.NO_VERIFICABLE, "S11 | no_verificable"


def test_f3_fails_with_a_book_not_valid_and_waits_for_its_terminal_state() -> None:
    sim, m = stop_exit()
    assert sim.libros == ("C1", "C2"), "S11 | the books of the entry and of the exit"
    bad = judge(sim, plan(), m, series(), {"C1": "valida", "C2": "invalida"})
    assert bad.criterios.f3 is Criterio.FALLA, "S11 | a book not valid fails F3"
    with rechaza("S11", SinClasificar, "terminal"):
        judge(sim, plan(), m, series(), {"C1": "valida", "C2": None})


def test_f3_judges_the_book_of_the_entry_not_what_was_consumed_before() -> None:
    """F5E2A-19: the consumption of the position carries what came before its entry, so the
    book of the entry is the one it executed against, with one level or several."""
    before = {("OLD", "ask", D("99")): D("1")}
    levels = Libro(
        "C1", (Nivel(D("99"), D("50")),), (Nivel(D("100"), D("3")), Nivel(D("101"), D("50")))
    )
    for books in (None, [LibroRecibido(levels, at(0), True)]):
        try:
            sim = run(
                replace(position(), consumo=before), plan(), market([op(1, 140, "111")], books)
            )
        except MotorError as error:
            raise AssertionError(f"S11 | the book of the entry: {error}") from error
        assert sim.entrada is not None and sim.entrada.taken > 0
        assert sim.libros[0] == "C1" and "OLD" not in sim.libros, "S11 | the book of the entry"
        valid = {book: "valida" for book in sim.libros} | {"OLD": "valida"}
        assert f3(sim, valid | {"C1": "invalida"}) is Criterio.FALLA, "S11 | its book fails F3"
        with rechaza("S11", SinClasificar, "terminal"):
            f3(sim, valid | {"C1": None})


def test_a_cancelled_entry_has_no_windows() -> None:
    m = market(proofs=[])
    sim = run(position(), plan(), m)
    ev = judge(sim, plan(), m, Series({}, {}))
    assert ev.ventanas == () and ev.criterios.f2v is Criterio.NO_APLICA, "S11 | nothing to see"
    assert not es_operacion(sim), "S13 | a cycle without an execution is not an operation"
    assert es_operacion(stop_exit()[0]), "S13 | an executed entry is"
    early = run(position(), plan(), m, until=1)
    assert early.entrada is None and not es_operacion(early), "S13 | nor one before its t_x"


def test_f2m_needs_the_flow_in_s1_and_a_book_in_every_minute() -> None:
    tramos = ((at(1), at(61)),)
    flow = {minute(0): "S1", minute(1): "S1"}
    assert f2_micro(False, tramos, {}, lambda _: False) is Criterio.NO_APLICA, "S11 | undeclared"
    assert f2_micro(True, tramos, flow, lambda _: True) is Criterio.CUMPLE, "S11 | both minutes"
    assert f2_micro(True, tramos, {minute(0): "S1"}, lambda _: True) is Criterio.FALLA, (
        "S11 | the second minute without its flow"
    )
    assert f2_micro(True, tramos, flow, lambda k: k == minute(0)) is Criterio.FALLA, (
        "S11 | the second minute without an admissible book"
    )


def test_a_dust_sale_is_judged_only_by_its_book() -> None:
    ok = criterios_venta_polvo("C9", {"C9": "valida"})
    assert ok.all() == (Criterio.NO_APLICA,) * 3 + (Criterio.CUMPLE,), "S11 | only F3 applies"
    assert estado(ok) is Estado.FINAL_MODELO, "S11 | final with a valid book"
    bad = criterios_venta_polvo("C9", {"C9": "invalida"})
    assert estado(bad) is Estado.NO_VERIFICABLE, "S11 | not verifiable with another state"
    with rechaza("S11", SinClasificar, "terminal"):
        criterios_venta_polvo("C9", {})


# F5E2A-15: the range in its own context ------------------------------------------------------


def test_the_range_is_exact_whatever_the_context_of_the_caller() -> None:
    worst = D("12.34567890123456789")
    gaps = (
        SimpleNamespace(mejor=D("1.000000000000000001"), peor=D("-3.333333333333333333")),
        SimpleNamespace(mejor=None, peor=None),
        SimpleNamespace(mejor=D("7"), peor=D("7")),
    )
    cases = [((), (worst, worst)), (gaps, (D("16.679012234567901224"), worst))]
    for resoluciones, expected in cases:
        for precautoria in (None, (D("0.5"), D("0.25"))):
            sim = SimpleNamespace(
                posicion=SimpleNamespace(res=worst),
                resoluciones=resoluciones,
                precautoria=precautoria,
            )
            extra = D("0.25") if precautoria else D(0)
            for precision in (3, 28, 60, 80):
                for rounding in (ROUND_DOWN, ROUND_UP, ROUND_HALF_EVEN):
                    with localcontext() as ctx:
                        ctx.prec, ctx.rounding = precision, rounding
                        best, low = rango(sim)  # type: ignore[arg-type]
                    assert (best, low) == (expected[0] + extra, expected[1]), (
                        f"S11 | [best, worst] exact at precision {precision}, {rounding}"
                    )
                    assert str(low) == "12.34567890123456789" and best >= low, (
                        "S11 | its worst end as booked, and never above the best"
                    )


# F5E2A-18: no classification while the result is provisional ---------------------------------


def test_an_open_position_is_provisional_and_never_final() -> None:
    m = market()
    sim = run(position(), plan(target=None), m, 20)
    assert provisional(sim, at(20)) == "the position is still open", "S11 | provisional"
    with rechaza("S11", SinClasificar, "provisional"):
        _evaluar(sim, plan(target=None), TIEMPOS.lam, True, at(20), series(), VALID, m)


def test_a_closing_is_classified_only_once_it_is_known() -> None:
    sim, m = stop_exit()  # the exit at t_x 22.3, known at 22.8
    assert provisional(sim, at(22.7)) == "its closing is not known yet", "S11 | not yet"
    assert provisional(sim, at(22.8)) is None, "S11 | known: it can be classified"
    with rechaza("S11", SinClasificar, "provisional"):
        _evaluar(sim, plan(), TIEMPOS.lam, True, at(22.7), series(), VALID, m)
    ev = _evaluar(sim, plan(), TIEMPOS.lam, True, at(300), series(), VALID, m)
    assert estado(ev.criterios) is Estado.FINAL_MODELO, "S11 | then final_modelo"


def test_a_cancelled_entry_is_classified_once_its_release_is_known() -> None:
    m = market(proofs=[])
    sim = run(position(), plan(), m)
    assert provisional(sim, at(1.2)) == "its closing is not known yet", "S11 | t_con 1.7"
    assert provisional(sim, at(1.7)) is None, "S11 | then it can"
    assert provisional(run(position(), plan(), m, until=1), at(1)) is not None, (
        "S11 | before its t_x, provisional"
    )


def test_a_failed_book_does_not_end_the_wait_for_another_in_either_order() -> None:
    sim, m = stop_exit()
    for books in ({"C1": "invalida", "C2": None}, {"C1": None, "C2": "invalida"}):
        with rechaza("S11", SinClasificar, "terminal"):
            f3(sim, books)
        with rechaza("S11", SinClasificar, "terminal"):
            judge(sim, plan(), m, series(), books)
    assert f3(sim, {"C1": "invalida", "C2": "valida"}) is Criterio.FALLA, (
        "S11 | with every terminal state, a failure fails"
    )
