"""The criteria of one simulated result from its replay (02 §7.2.7): the windows of the
position, F1, F2-V, F2-M, F3 and the range."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal as D

from kbot.sim.clasificador import Criterio, Estado, estado
from kbot.sim.motor import Mercado, Plan, Simulacion, TasaFunding, ValorMark
from kbot.sim.resultado import (
    Evaluacion,
    Series,
    criterios_venta_polvo,
    es_operacion,
    evaluar,
    f2_micro,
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
    return evaluar(sim, pl, TIEMPOS.lam, True, at(300), s, books or VALID, m)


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


def test_f3_fails_with_a_book_not_valid_and_waits_for_its_terminal_state() -> None:
    sim, m = stop_exit()
    assert sim.libros == ("C1", "C2"), "S11 | the books of the entry and of the exit"
    bad = judge(sim, plan(), m, series(), {"C1": "valida", "C2": "invalida"})
    assert bad.criterios.f3 is Criterio.FALLA, "S11 | a book not valid fails F3"
    with rechaza("S11", SinClasificar, "terminal"):
        judge(sim, plan(), m, series(), {"C1": "valida", "C2": None})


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
